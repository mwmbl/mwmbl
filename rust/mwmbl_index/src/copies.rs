//! The copies of a URL that the `TinyIndex` stores, one per page it was filed under, and how
//! they become the one document the tantivy index holds for that URL.

use mwmbl_core::indexer::Document;
use serde::{Deserialize, Serialize};

/// The same as `MAX_USER_IDS` in `mwmbl/indexer/index_batches.py`.
const MAX_USER_IDS: usize = 2;

/// What the index keeps of one copy of a URL. The URL itself travels beside it, as the key the
/// copies are sorted and grouped by.
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
pub struct StoredCopy {
    pub title: String,
    pub extract: String,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub user_ids: Vec<i32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_crawled: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source: Option<i64>,
}

impl From<&Document> for StoredCopy {
    fn from(document: &Document) -> StoredCopy {
        StoredCopy {
            title: document.title().to_owned(),
            extract: document.extract().to_owned(),
            user_ids: document.user_ids().cloned().unwrap_or_default(),
            last_crawled: document.last_crawled(),
            source: document.source().cloned().map(i64::from),
        }
    }
}

/// One copy made of all the copies of a URL, as `combine_documents` in
/// `mwmbl/indexer/index_batches.py` merges them: the text of the latest crawl, the latest
/// crawl time, and the user ids of every copy with the kept copy's last, so that its last id
/// is still its author.
///
/// Returns `None` for no copies.
#[must_use]
pub fn merge_copies(mut copies: Vec<StoredCopy>) -> Option<StoredCopy> {
    // Stable, and None sorts first, so the kept copy is the last of the latest crawls.
    copies.sort_by_key(|copy| copy.last_crawled);
    let mut user_ids: Vec<i32> = Vec::new();
    for copy in &copies {
        for &user_id in &copy.user_ids {
            user_ids.retain(|&existing| existing != user_id);
            user_ids.push(user_id);
        }
    }
    let mut kept = copies.pop()?;
    kept.user_ids = user_ids
        .iter()
        .rev()
        .take(MAX_USER_IDS)
        .rev()
        .copied()
        .collect();
    Some(kept)
}
