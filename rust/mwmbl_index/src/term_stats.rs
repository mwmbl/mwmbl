//! How an index's terms are spread by document frequency, field by field, and the document
//! frequencies of a set of query terms: to size an in-memory table of the commoner terms.
//!
//! A term's document frequency is its total over every segment, found by merging the
//! segments' term dictionaries in one pass, so this needs no merged index.

use std::collections::BTreeMap;
use std::io::BufRead;

use anyhow::Context;
use serde::Serialize;
use tantivy::Index;
use tantivy::schema::Field;
use tantivy::termdict::TermMerger;
use tantivy::tokenizer::TokenStream;

use crate::retrieve::QueryLine;
use crate::tokenizer::mwmbl_analyzer;

/// The upper bounds of the document frequency bands; the last band has none.
pub const BAND_UPPER_BOUNDS: [u64; 7] = [1, 2, 5, 20, 100, 1_000, 10_000];

/// The terms of one field in one band of document frequency.
#[derive(Serialize, Default, Debug, Clone, PartialEq, Eq)]
pub struct Band {
    /// Distinct terms across the index.
    pub terms: u64,
    /// The bytes of those terms' keys, once each.
    pub key_bytes: u64,
    /// The terms' entries in the segments' dictionaries: a term in five segments is five.
    pub segment_entries: u64,
    /// The bytes of the terms' posting lists, over every segment.
    pub postings_bytes: u64,
}

/// One field's terms.
#[derive(Serialize, Debug)]
pub struct FieldStats {
    pub field: String,
    /// The term dictionary's bytes, over every segment.
    pub dictionary_bytes: u64,
    /// One per band, the last for frequencies above the highest bound.
    pub bands: Vec<Band>,
    /// The document frequency in this field of each query term.
    pub query_terms: BTreeMap<String, u64>,
}

/// The band a document frequency falls in.
#[must_use]
pub fn band_of(doc_freq: u64) -> usize {
    BAND_UPPER_BOUNDS
        .iter()
        .position(|&bound| doc_freq <= bound)
        .unwrap_or(BAND_UPPER_BOUNDS.len())
}

/// The statistics of each of `fields` in `index`, with the document frequency of each token
/// of the queries' terms.
///
/// # Errors
///
/// Fails if a field isn't in the schema, if a query line doesn't parse, or if tantivy can't
/// read the index.
pub fn term_stats(
    index: &Index,
    fields: &[&str],
    queries: impl BufRead,
) -> anyhow::Result<Vec<FieldStats>> {
    let query_tokens = query_tokens(queries)?;
    let schema = index.schema();
    let searcher = index.reader()?.searcher();
    let space_usage = searcher.space_usage()?;
    let mut stats = Vec::new();
    for &name in fields {
        let field = schema.get_field(name)?;
        let dictionary_bytes = space_usage
            .segments()
            .iter()
            .flat_map(|segment| segment.termdict().fields())
            .filter(|usage| usage.field_name() == name)
            .map(|usage| usage.total().get_bytes())
            .sum();
        let mut query_terms = BTreeMap::new();
        for token in &query_tokens {
            let term = tantivy::Term::from_field_text(field, token);
            query_terms.insert(token.clone(), searcher.doc_freq(&term)?);
        }
        stats.push(FieldStats {
            field: name.to_owned(),
            dictionary_bytes,
            bands: field_bands(&searcher, field)?,
            query_terms,
        });
    }
    Ok(stats)
}

fn field_bands(searcher: &tantivy::Searcher, field: Field) -> anyhow::Result<Vec<Band>> {
    let inverted_indexes = searcher
        .segment_readers()
        .iter()
        .map(|segment| segment.inverted_index(field))
        .collect::<tantivy::Result<Vec<_>>>()?;
    let streams = inverted_indexes
        .iter()
        .map(|inverted_index| inverted_index.terms().stream())
        .collect::<std::io::Result<Vec<_>>>()?;
    let mut bands = vec![Band::default(); BAND_UPPER_BOUNDS.len() + 1];
    let mut merger = TermMerger::new(streams);
    while merger.advance() {
        let key_bytes = merger.key().len() as u64;
        let mut doc_freq = 0;
        let mut segment_entries = 0;
        let mut postings_bytes = 0;
        for (_, term_info) in merger.current_segment_ords_and_term_infos() {
            doc_freq += u64::from(term_info.doc_freq);
            segment_entries += 1;
            postings_bytes += term_info.postings_range.len() as u64;
        }
        let band = bands
            .get_mut(band_of(doc_freq))
            .context("Every frequency has a band")?;
        band.terms += 1;
        band.key_bytes += key_bytes;
        band.segment_entries += segment_entries;
        band.postings_bytes += postings_bytes;
    }
    Ok(bands)
}

fn query_tokens(queries: impl BufRead) -> anyhow::Result<Vec<String>> {
    let mut analyzer = mwmbl_analyzer();
    let mut tokens = Vec::new();
    for line in queries.lines() {
        let query: QueryLine = serde_json::from_str(&line?)?;
        for term in &query.terms {
            let mut stream = analyzer.token_stream(term);
            while stream.advance() {
                tokens.push(stream.token().text.clone());
            }
        }
    }
    tokens.sort_unstable();
    tokens.dedup();
    Ok(tokens)
}
