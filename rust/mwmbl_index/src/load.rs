//! Building a new index from copies sorted by URL, as `index-tool cat | sort` gives them.
//!
//! Sorted, every copy of a URL arrives together, so each URL is merged in memory and added
//! once: no deletes and no lookups, which makes this many times faster than upserting.

use std::io::BufRead;
use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

use anyhow::{Context, bail};
use tantivy::IndexWriter;

use crate::copies::{StoredCopy, merge_copies};
use crate::schema::{IndexFields, create_index, set_merge_policy, to_document};

/// How many threads tantivy indexes with, and the memory they share.
pub struct LoadOptions {
    pub num_threads: usize,
    pub heap_bytes: usize,
}

/// What `load` read and added.
#[derive(Debug, Default)]
pub struct LoadSummary {
    pub copies: u64,
    pub urls: u64,
    /// URLs that don't parse, which are skipped.
    pub skipped_urls: u64,
}

/// Builds an index in the empty `directory` from the `url<TAB>json` lines of `input`, which
/// must be sorted by URL. `verify` checks what was read before anything is committed.
///
/// # Errors
///
/// Fails if `verify` does, if a line doesn't parse, if the URLs aren't in order, or if
/// tantivy does.
pub fn load(
    input: impl BufRead,
    directory: &Path,
    options: &LoadOptions,
    verify: impl FnOnce(&LoadSummary) -> anyhow::Result<()>,
) -> anyhow::Result<LoadSummary> {
    let index = create_index(directory)?;
    let fields = IndexFields::from_schema(&index.schema())?;
    let mut writer: IndexWriter =
        index.writer_with_num_threads(options.num_threads, options.heap_bytes)?;
    set_merge_policy(&writer);

    let loaded_at = i64::try_from(SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs())?;
    let mut summary = LoadSummary::default();
    let mut current_url = String::new();
    let mut copies: Vec<StoredCopy> = Vec::new();
    for line in input.lines() {
        let line = line.context("Could not read input")?;
        let Some((url, json)) = line.split_once('\t') else {
            bail!("A line has no tab: {line:?}");
        };
        let mut copy: StoredCopy =
            serde_json::from_str(json).with_context(|| format!("Could not parse {line:?}"))?;
        // The latest crawl's text wins, so a copy claiming to be from the future would win
        // over every real crawl.
        if copy.last_crawled.is_some_and(|crawled| crawled > loaded_at) {
            copy.last_crawled = None;
        }
        summary.copies += 1;
        if url == current_url {
            copies.push(copy);
            continue;
        }
        if url < current_url.as_str() {
            bail!("The input isn't sorted: {url:?} comes after {current_url:?}");
        }
        add_url(
            &writer,
            fields,
            &current_url,
            std::mem::take(&mut copies),
            &mut summary,
        )?;
        url.clone_into(&mut current_url);
        copies.push(copy);
    }
    add_url(&writer, fields, &current_url, copies, &mut summary)?;
    verify(&summary)?;
    writer.commit()?;
    writer.wait_merging_threads()?;
    Ok(summary)
}

fn add_url(
    writer: &IndexWriter,
    fields: IndexFields,
    url: &str,
    copies: Vec<StoredCopy>,
    summary: &mut LoadSummary,
) -> anyhow::Result<()> {
    let Some(copy) = merge_copies(copies) else {
        return Ok(());
    };
    let document = match to_document(fields, url, &copy) {
        Ok(document) => document,
        Err(error) => {
            eprintln!("Skipping {url:?}: {error}");
            summary.skipped_urls += 1;
            return Ok(());
        }
    };
    writer.add_document(document)?;
    summary.urls += 1;
    Ok(())
}
