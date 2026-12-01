//! Building a new index from copies sorted by URL, as `index-tool cat | sort` gives them.
//!
//! Sorted, every copy of a URL arrives together, so each URL is merged in memory and added
//! once: no deletes and no lookups, which makes this many times faster than upserting.

use std::io::BufRead;
use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

use anyhow::{Context, bail};
use tantivy::{Index, IndexWriter};

use crate::copies::{StoredCopy, merge_copies};
use crate::layout::{DocumentBuilder, Layout};
use crate::schema::set_merge_policy;

/// How many threads tantivy indexes with, the memory they share, and the index's layout.
pub struct LoadOptions {
    pub num_threads: usize,
    pub heap_bytes: usize,
    /// Production's unless measuring another.
    pub layout: Layout,
}

/// What `load` read and added.
#[derive(Debug, Default)]
pub struct LoadSummary {
    pub copies: u64,
    pub urls: u64,
    /// URLs that don't parse, which are skipped.
    pub skipped_urls: u64,
    /// Copies crawled after the load started, whose crawl time is dropped.
    pub future_crawls: u64,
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
    let index = options.layout.create_index(directory)?;
    let builder = options.layout.document_builder(&index.schema())?;
    let mut writer: IndexWriter =
        index.writer_with_num_threads(options.num_threads, options.heap_bytes)?;
    set_merge_policy(&writer);

    let loaded_at = i64::try_from(SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs())?;
    let mut summary = LoadSummary::default();
    let mut current: Option<(String, Vec<StoredCopy>)> = None;
    for line in input.lines() {
        let line = line.context("Could not read input")?;
        let (url, mut copy) = parse_line(&line)?;
        summary.copies += 1;
        // The latest crawl's text wins, so a copy claiming to be from the future would win
        // over every real crawl.
        if copy.last_crawled.is_some_and(|crawled| crawled > loaded_at) {
            copy.last_crawled = None;
            summary.future_crawls += 1;
        }
        match &mut current {
            Some((current_url, copies)) if url == current_url.as_str() => copies.push(copy),
            Some((current_url, _)) if url < current_url.as_str() => {
                bail!("The input isn't sorted: {url:?} comes after {current_url:?}");
            }
            _ => {
                if let Some((previous_url, copies)) = current.replace((url.to_owned(), vec![copy]))
                {
                    add_url(&writer, &builder, &previous_url, copies, &mut summary)?;
                }
            }
        }
    }
    if let Some((url, copies)) = current {
        add_url(&writer, &builder, &url, copies, &mut summary)?;
    }
    verify(&summary)?;
    writer.commit()?;
    writer.wait_merging_threads()?;
    Ok(summary)
}

fn parse_line(line: &str) -> anyhow::Result<(&str, StoredCopy)> {
    let Some((url, json)) = line.split_once('\t') else {
        bail!("A line has no tab: {line:?}");
    };
    let copy = serde_json::from_str(json).with_context(|| format!("Could not parse {line:?}"))?;
    Ok((url, copy))
}

fn add_url(
    writer: &IndexWriter,
    builder: &DocumentBuilder,
    url: &str,
    copies: Vec<StoredCopy>,
    summary: &mut LoadSummary,
) -> anyhow::Result<()> {
    let Some(copy) = merge_copies(copies) else {
        return Ok(());
    };
    let document = match builder.document(url, &copy) {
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

/// Merges all of `index`'s segments into one, and deletes the files they leave behind.
///
/// # Errors
///
/// Fails if another writer holds the index, or if tantivy can't merge.
pub fn merge_segments(index: &Index, num_threads: usize) -> anyhow::Result<()> {
    // The merge's memory is its own; the writer's heap only buffers new documents.
    let mut writer: IndexWriter = index.writer_with_num_threads(num_threads, 50_000_000)?;
    let segments = index.searchable_segment_ids()?;
    if segments.len() > 1 {
        writer.merge(&segments).wait()?;
    }
    writer.wait_merging_threads()?;
    let writer: IndexWriter = index.writer_with_num_threads(1, 15_000_000)?;
    writer.garbage_collect_files().wait()?;
    Ok(())
}
