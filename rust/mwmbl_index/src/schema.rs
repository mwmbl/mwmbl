//! The tantivy schema: one document per URL.

use std::path::Path;

use anyhow::{Context, bail};
use mwmbl_core::blacklist::domain_and_parents;
use tantivy::directory::{Advice, MmapDirectory};
use tantivy::merge_policy::{LogMergePolicy, MergeCandidate, MergePolicy};
use tantivy::schema::{
    FAST, Field, INDEXED, IndexRecordOption, JsonObjectOptions, STORED, STRING, Schema,
    TextFieldIndexing, TextOptions,
};
use tantivy::{Index, IndexWriter, SegmentMeta, TantivyDocument};
use url::Url;

use crate::copies::StoredCopy;
use crate::tokenizer::{TOKENIZER_NAME, URL_TOKENIZER_NAME, mwmbl_analyzer, mwmbl_url_analyzer};

/// The most documents a merge may produce. At ~4,300 documents per MB that is ~5 GB, so a
/// merge needs that much free disk at most.
const MAX_MERGED_DOCS: u32 = 20_000_000;

/// The fields of the schema, looked up once.
#[derive(Clone, Copy)]
pub struct IndexFields {
    /// The URL as crawled, for deleting and replacing a document.
    pub url: Field,
    /// The URL's host and each of its parent domains, so that purging a domain and its
    /// subdomains is one delete.
    pub domains: Field,
    pub title: Field,
    /// The URL, split by the URL tokenizer so that queries match its words.
    pub url_tokens: Field,
    pub extract: Field,
    pub last_crawled: Field,
    pub source: Field,
    /// The ids of the crawlers that submitted the page, its author last.
    pub user_ids: Field,
    /// Attributes added after the index was built: a new top-level field means rebuilding it,
    /// but a new key here does not.
    pub attrs: Field,
}

impl IndexFields {
    /// The fields of `schema`.
    ///
    /// # Errors
    ///
    /// Fails if `schema` is missing one of them, as an index built by another version would be.
    pub fn from_schema(schema: &Schema) -> anyhow::Result<IndexFields> {
        Ok(IndexFields {
            url: schema.get_field("url")?,
            domains: schema.get_field("domains")?,
            title: schema.get_field("title")?,
            url_tokens: schema.get_field("url_tokens")?,
            extract: schema.get_field("extract")?,
            last_crawled: schema.get_field("last_crawled")?,
            source: schema.get_field("source")?,
            user_ids: schema.get_field("user_ids")?,
            attrs: schema.get_field("attrs")?,
        })
    }
}

/// The schema of the index: one document per URL.
#[must_use]
pub fn build_schema() -> Schema {
    let indexing = TextFieldIndexing::default()
        .set_tokenizer(TOKENIZER_NAME)
        .set_index_option(IndexRecordOption::WithFreqsAndPositions);
    let url_indexing = indexing.clone().set_tokenizer(URL_TOKENIZER_NAME);
    let searched = TextOptions::default().set_indexing_options(indexing);
    let attrs = JsonObjectOptions::default()
        .set_stored()
        .set_fast("raw")
        .set_indexing_options(TextFieldIndexing::default().set_tokenizer("raw"));

    let mut builder = Schema::builder();
    builder.add_text_field("url", STRING | STORED);
    builder.add_text_field("domains", STRING | FAST);
    builder.add_text_field("title", searched.clone().set_stored());
    builder.add_text_field(
        "url_tokens",
        TextOptions::default().set_indexing_options(url_indexing),
    );
    builder.add_text_field("extract", searched.set_stored());
    // FAST is a column per document, for scoring, sorting and range filters. INDEXED is a
    // term index, for finding the documents with one value cheaply. A crawl time is only
    // ever scored or compared. Nearly every document has no source, so it is no use as a
    // ranking feature, but deleting or searching within one source needs its term.
    builder.add_i64_field("last_crawled", FAST | STORED);
    builder.add_i64_field("source", INDEXED | STORED);
    builder.add_i64_field("user_ids", STORED);
    builder.add_json_field("attrs", attrs);
    builder.build()
}

/// A new, empty index in `directory`, which must exist and be empty.
///
/// # Errors
///
/// Fails if the directory doesn't exist or already holds an index.
pub fn create_index(directory: &Path) -> anyhow::Result<Index> {
    let index = Index::create_in_dir(directory, build_schema())
        .with_context(|| format!("Could not create an index in {}", directory.display()))?;
    register_tokenizer(&index);
    Ok(index)
}

/// The index in `directory`.
///
/// # Errors
///
/// Fails if there is no index there.
pub fn open_index(directory: &Path) -> anyhow::Result<Index> {
    let index = Index::open_in_dir(directory)
        .with_context(|| format!("Could not open the index in {}", directory.display()))?;
    register_tokenizer(&index);
    Ok(index)
}

/// The index in `directory`, its files mapped for random access: a page fault reads that
/// page alone, rather than the readahead around it that suits sequential reads.
///
/// # Errors
///
/// Fails if there is no index there.
pub fn open_index_for_random_reads(directory: &Path) -> anyhow::Result<Index> {
    let mapped = MmapDirectory::open_with_madvice(directory, Advice::Random)
        .with_context(|| format!("Could not open {}", directory.display()))?;
    let index = Index::open(mapped)
        .with_context(|| format!("Could not open the index in {}", directory.display()))?;
    register_tokenizer(&index);
    Ok(index)
}

/// Tantivy stores only a tokenizer's name, so the tokenizers have to be registered each time
/// the index is opened.
pub(crate) fn register_tokenizer(index: &Index) {
    index
        .tokenizers()
        .register(TOKENIZER_NAME, mwmbl_analyzer());
    index
        .tokenizers()
        .register(URL_TOKENIZER_NAME, mwmbl_url_analyzer());
}

/// Caps the segment size, so that merges need bounded free space.
pub fn set_merge_policy(writer: &IndexWriter) {
    let mut log_policy = LogMergePolicy::default();
    // Any two segments still small enough to merge fit in one merge.
    log_policy.set_max_docs_before_merge(MAX_MERGED_DOCS as usize / 2);
    writer.set_merge_policy(Box::new(CappedMergePolicy(log_policy)));
}

/// `LogMergePolicy`, with each merge it proposes split so that none produces more than
/// [`MAX_MERGED_DOCS`]. On its own it merges a whole level, however many segments that is.
#[derive(Debug)]
struct CappedMergePolicy(LogMergePolicy);

impl MergePolicy for CappedMergePolicy {
    fn compute_merge_candidates(&self, segments: &[SegmentMeta]) -> Vec<MergeCandidate> {
        let mut capped = Vec::new();
        for MergeCandidate(ids) in self.0.compute_merge_candidates(segments) {
            let mut group = Vec::new();
            let mut group_docs = 0;
            for meta in segments.iter().filter(|meta| ids.contains(&meta.id())) {
                if group_docs + meta.num_docs() > MAX_MERGED_DOCS && group.len() > 1 {
                    capped.push(MergeCandidate(std::mem::take(&mut group)));
                    group_docs = 0;
                }
                group.push(meta.id());
                group_docs += meta.num_docs();
            }
            if group.len() > 1 {
                capped.push(MergeCandidate(group));
            }
        }
        capped
    }
}

/// The document for `url`.
///
/// # Errors
///
/// Fails if `url` doesn't parse, or its host is an IP address or a single label such as
/// "localhost": neither belongs in a web search engine.
pub fn to_document(
    fields: IndexFields,
    url: &str,
    copy: &StoredCopy,
) -> anyhow::Result<TantivyDocument> {
    let mut document = TantivyDocument::new();
    document.add_text(fields.url, url);
    for domain in url_domains(url)? {
        document.add_text(fields.domains, domain);
    }
    document.add_text(fields.title, &copy.title);
    document.add_text(fields.url_tokens, url);
    document.add_text(fields.extract, &copy.extract);
    if let Some(last_crawled) = copy.last_crawled {
        document.add_i64(fields.last_crawled, last_crawled);
    }
    if let Some(source) = copy.source {
        document.add_i64(fields.source, source);
    }
    for &user_id in &copy.user_ids {
        document.add_i64(fields.user_ids, i64::from(user_id));
    }
    Ok(document)
}

/// What the `domains` field holds for `url`: its host, and each domain the host is under,
/// short of the top-level domain, whose term would match most of the index.
///
/// # Errors
///
/// Fails if `url` doesn't parse, or its host is an IP address or a single label such as
/// "localhost": neither belongs in a web search engine.
pub(crate) fn url_domains(url: &str) -> anyhow::Result<Vec<String>> {
    let parsed = Url::parse(url)?;
    let Some(host) = parsed.domain() else {
        bail!("The URL's host is not a domain");
    };
    let domains = domain_and_parents(host);
    if domains.is_empty() {
        bail!("The URL's host is a single label");
    }
    Ok(domains)
}

#[cfg(test)]
mod tests {
    use tantivy::index::SegmentId;

    use super::*;

    #[test]
    fn no_merge_exceeds_the_cap() -> anyhow::Result<()> {
        let index = Index::create_in_ram(build_schema());
        let segments: Vec<SegmentMeta> = (0..12)
            .map(|_| index.new_segment_meta(SegmentId::generate_random(), 4_000_000))
            .collect();
        let uncapped = LogMergePolicy::default().compute_merge_candidates(&segments);
        assert_eq!(uncapped.len(), 1, "one merge of the whole level");

        let candidates =
            CappedMergePolicy(LogMergePolicy::default()).compute_merge_candidates(&segments);

        let sizes: Vec<usize> = candidates
            .iter()
            .map(|candidate| candidate.0.len())
            .collect();
        assert_eq!(sizes, [5, 5, 2]);
        Ok(())
    }
}
