//! Builds the [`TermIdf`] table the server picks a document's terms with, from a dump of
//! the index.
//!
//! Each URL is counted once, however many copies of it the index holds, and only a sample
//! of URLs is counted: common terms are still measured precisely, and the rare ones fall
//! below the cutoff anyway.

use std::collections::{HashMap, HashSet};
use std::io::BufRead;

use anyhow::{Context, bail};
use mwmbl_core::constants::METADATA_BYTES;
use mwmbl_core::index::{PageIoError, decode_index_page};
use mwmbl_core::indexer::{Document, TinyIndexMetadata};
use mwmbl_core::top_terms::{TermIdf, candidate_terms, term_hash};

/// How many documents of a sample each term appears in.
pub struct TermCounts {
    sample_one_in: u64,
    seen_urls: HashSet<u64>,
    counts: HashMap<u64, u32>,
    pages: u64,
    unreadable_pages: u64,
}

impl TermCounts {
    /// Counts that will sample one URL in `sample_one_in`.
    ///
    /// # Errors
    ///
    /// Fails if `sample_one_in` is zero.
    pub fn new(sample_one_in: u64) -> anyhow::Result<TermCounts> {
        if sample_one_in == 0 {
            bail!("Sample at least one URL in one");
        }
        Ok(TermCounts {
            sample_one_in,
            seen_urls: HashSet::new(),
            counts: HashMap::new(),
            pages: 0,
            unreadable_pages: 0,
        })
    }

    /// Counts the candidate terms of `document` once, if its URL is in the sample and
    /// hasn't been counted already.
    pub fn add(&mut self, document: &Document) {
        let url_hash = term_hash(document.url());
        if !url_hash.is_multiple_of(self.sample_one_in) || !self.seen_urls.insert(url_hash) {
            return;
        }
        let candidates = candidate_terms(document.url(), document.title(), document.extract());
        for term in candidates.keys() {
            *self.counts.entry(term_hash(term)).or_default() += 1;
        }
    }

    /// Counts the documents of every page of the uncompressed index `reader` holds. A page
    /// that won't decode is skipped and counted, rather than losing hours of work.
    ///
    /// # Errors
    ///
    /// Fails if the index's metadata is wrong, the read fails, or the index stops short of
    /// its last page.
    pub fn add_index(&mut self, mut reader: impl BufRead) -> anyhow::Result<()> {
        let mut metadata = [0; METADATA_BYTES];
        reader
            .read_exact(&mut metadata)
            .context("Could not read the index's metadata")?;
        let metadata = TinyIndexMetadata::from_bytes(&metadata)?;
        let mut page = vec![0; metadata.page_size()];
        for _ in 0..metadata.num_pages() {
            reader
                .read_exact(&mut page)
                .context("The index stops before its last page")?;
            self.pages += 1;
            match decode_index_page::<Document>(&page) {
                Ok(documents) => documents.iter().for_each(|document| self.add(document)),
                Err(PageIoError::Unreadable(_)) => self.unreadable_pages += 1,
                Err(error) => return Err(error.into()),
            }
        }
        let rest = reader
            .fill_buf()
            .context("Could not read the end of the index")?;
        if !rest.is_empty() {
            bail!("The index goes on past its last page");
        }
        Ok(())
    }

    /// How many documents were counted.
    #[must_use]
    pub fn num_documents(&self) -> usize {
        self.seen_urls.len()
    }

    /// How many distinct terms the documents counted hold.
    #[must_use]
    pub fn num_terms(&self) -> usize {
        self.counts.len()
    }

    /// How many pages were read, and how many of those wouldn't decode.
    #[must_use]
    pub fn pages(&self) -> (u64, u64) {
        (self.pages, self.unreadable_pages)
    }

    /// The table of the terms in at least `min_count` of the documents counted, each with
    /// IDF ln(documents / count). Every other term gets ln(documents / `min_count`).
    ///
    /// # Errors
    ///
    /// Fails if `min_count` is zero or more than the documents counted.
    pub fn into_table(self, min_count: u32) -> anyhow::Result<TermIdf> {
        let num_documents = self.num_documents();
        if min_count == 0 || usize::try_from(min_count)? > num_documents {
            bail!("The minimum count must be between 1 and the {num_documents} documents counted");
        }
        let entries = self
            .counts
            .into_iter()
            .filter(|(_, count)| *count >= min_count)
            .map(|(hash, count)| (hash, idf(num_documents, count)))
            .collect();
        TermIdf::new(entries, idf(num_documents, min_count))
    }
}

#[allow(
    clippy::cast_precision_loss,
    clippy::cast_possible_truncation,
    reason = "an IDF needs nothing like the precision of the counts"
)]
fn idf(num_documents: usize, count: u32) -> f32 {
    (num_documents as f64 / f64::from(count)).ln() as f32
}
