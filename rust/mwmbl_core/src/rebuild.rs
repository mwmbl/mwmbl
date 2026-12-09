//! Rebuilding a few pages of the index as a full reindex would leave them, for evaluating
//! how documents are filed without reindexing everything. Evaluation only: the server
//! never calls it.
//!
//! A page's contents depend only on the documents offered to it and the order they come
//! in, so the pages a set of queries reads can be rebuilt alone, from every document that
//! files under a term hashing to one of them.

use crate::index::{compress, pack_page};
use crate::indexer::{Document, PageItem, combine_documents};
use crate::rank::HeuristicRanker;

/// The page `key` is filed on in an index of `num_pages` pages, as
/// `TinyIndex::get_key_page_index` finds it.
#[must_use]
pub fn key_page_index(key: &str, num_pages: usize) -> usize {
    murmurhash32::murmurhash3_with_seed::<0>(key.as_bytes()) as usize % num_pages
}

/// Merges `incoming` into a page holding `existing`, as the server's page owner does: the
/// documents the page keeps, best first, and its bytes.
///
/// # Errors
///
/// Fails if the page can't be packed.
pub fn merge_page(
    page_size: usize,
    existing: &[Document],
    incoming: &[Document],
) -> anyhow::Result<(Vec<Document>, Vec<u8>)> {
    let ranker = HeuristicRanker::new(f32::NEG_INFINITY);
    let mut stored = combine_documents(existing, incoming, None, &ranker);
    let items: Vec<PageItem> = stored.iter().map(PageItem).collect();
    let (bytes, num_stored) = pack_page(page_size, &items)?;
    stored.truncate(num_stored);
    Ok((stored, bytes))
}

/// Each document as a page stores it, for [`fits_page`].
///
/// # Errors
///
/// Fails if a document won't serialise.
pub fn serialise_page(documents: &[Document]) -> anyhow::Result<Vec<String>> {
    Ok(documents
        .iter()
        .map(|document| serde_json::to_string(&PageItem(document)))
        .collect::<Result<_, _>>()?)
}

/// Whether a page holding the documents `serialised` (from [`serialise_page`]) and then
/// `extra` fits in `page_size` bytes.
///
/// # Errors
///
/// Fails if `extra` won't serialise or zstd fails.
pub fn fits_page(page_size: usize, serialised: &[String], extra: &Document) -> anyhow::Result<bool> {
    let mut json = String::from("[");
    for document in serialised {
        json.push_str(document);
        json.push(',');
    }
    json.push_str(&serde_json::to_string(&PageItem(extra))?);
    json.push(']');
    Ok(compress(json.as_bytes())?.len() <= page_size)
}

/// The bytes of a page holding nothing.
///
/// # Errors
///
/// Fails if zstd fails.
pub fn empty_page(page_size: usize) -> anyhow::Result<Vec<u8>> {
    let items: Vec<PageItem> = Vec::new();
    Ok(pack_page(page_size, &items)?.0)
}
