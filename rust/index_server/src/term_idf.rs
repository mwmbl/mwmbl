//! Builds the [`TermIdf`] table the index server picks a document's terms with, from a dump
//! of the index.

use std::collections::{HashMap, HashSet};
use std::io::Read;

use anyhow::{Context, bail};
use mwmbl_core::constants::METADATA_BYTES;
use mwmbl_core::index::{PageIoError, decode_page};
use mwmbl_core::indexer::{Document, TinyIndexMetadata};
use mwmbl_core::top_terms::{TermIdf, candidate_terms, term_hash};

/// One URL in this many is counted, chosen by its hash so that all its copies are in or out
/// together. Common terms are still measured precisely, and rare ones fall below
/// [`MIN_COUNT`] anyway.
pub const SAMPLE_ONE_IN: u64 = 50;
/// How many of the URLs counted a term must be in for the table to keep its IDF. Every other
/// term gets the IDF of this count.
pub const MIN_COUNT: u32 = 10;

/// The IDF table of the uncompressed index that `reader` holds. Each sampled URL counts
/// once, with the terms of its first copy read. A page that won't decode is skipped.
///
/// # Errors
///
/// Fails if the input doesn't start with an index's metadata, a read fails, the input stops
/// before the index's last page, a page fails to decode for another reason than being
/// unreadable (the error names the page), or fewer than [`MIN_COUNT`] URLs were counted.
pub fn build_table(reader: impl Read) -> anyhow::Result<TermIdf> {
    let (num_urls, counts) = count_terms(reader)?;
    if num_urls < usize::try_from(MIN_COUNT)? {
        bail!("Only {num_urls} URLs were counted, fewer than {MIN_COUNT}");
    }
    let entries = counts
        .into_iter()
        .filter(|(_, count)| *count >= MIN_COUNT)
        .map(|(hash, count)| (hash, idf(num_urls, count)))
        .collect();
    Ok(TermIdf::new(entries, idf(num_urls, MIN_COUNT)))
}

/// How many sampled URLs the index `reader` holds, and how many of them each term hash is in.
fn count_terms(mut reader: impl Read) -> anyhow::Result<(usize, HashMap<u64, u32>)> {
    let mut metadata = [0; METADATA_BYTES];
    reader
        .read_exact(&mut metadata)
        .context("Could not read the index's metadata")?;
    let metadata = TinyIndexMetadata::from_bytes(&metadata)?;
    let mut page = vec![0; metadata.page_size()];
    let mut urls = HashSet::new();
    let mut counts: HashMap<u64, u32> = HashMap::new();
    for page_index in 0..metadata.num_pages() {
        reader
            .read_exact(&mut page)
            .with_context(|| format!("Could not read page {page_index}"))?;
        let documents: Vec<Document> = match decode_page(&page, None) {
            Ok(documents) => documents,
            Err(PageIoError::Unreadable(error)) => {
                eprintln!("Skipping page {page_index}, which won't decode: {error}");
                continue;
            }
            Err(error) => {
                return Err(error).with_context(|| format!("Could not decode page {page_index}"));
            }
        };
        for document in &documents {
            count_document(document, &mut urls, &mut counts);
        }
    }
    Ok((urls.len(), counts))
}

/// Counts the terms of `document` if its URL is sampled and not counted yet.
fn count_document(document: &Document, urls: &mut HashSet<u64>, counts: &mut HashMap<u64, u32>) {
    let url_hash = term_hash(document.url());
    if !url_hash.is_multiple_of(SAMPLE_ONE_IN) || !urls.insert(url_hash) {
        return;
    }
    let terms = candidate_terms(document.url(), document.title(), document.extract());
    for term in terms.keys() {
        *counts.entry(term_hash(term)).or_default() += 1;
    }
}

#[allow(
    clippy::cast_precision_loss,
    clippy::cast_possible_truncation,
    reason = "an IDF needs nothing like the precision of the counts"
)]
fn idf(num_urls: usize, count: u32) -> f32 {
    (num_urls as f64 / f64::from(count)).ln() as f32
}
