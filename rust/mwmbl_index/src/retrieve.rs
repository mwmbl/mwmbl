//! Finding a query's documents: BM25 over the title, URL tokens and extract, combined with
//! OR, with optional per-field weights and phrase matches for tuning retrieval.

use std::io::{BufRead, Write};
use std::time::Instant;

use anyhow::{Context, bail};
use rayon::iter::{IntoParallelRefIterator, ParallelIterator};
use serde::{Deserialize, Serialize};
use tantivy::collector::TopDocs;
use tantivy::query::{BooleanQuery, BoostQuery, Occur, PhraseQuery, Query, TermQuery};
use tantivy::schema::{Field, IndexRecordOption, Schema, Value};
use tantivy::tokenizer::TokenStream;
use tantivy::{DocAddress, Index, IndexReader, ReloadPolicy, Searcher, TantivyDocument, Term};

use crate::tokenizer::mwmbl_analyzer;

/// The most documents one retrieval returns.
pub const MAX_RETRIEVED: usize = 1000;

/// How documents are scored. The defaults are plain BM25 summed over the three fields.
#[derive(Deserialize, Clone, Copy, Debug, PartialEq, clap::Args)]
#[serde(default)]
pub struct RetrievalParams {
    /// The weight of a match in the title; 0 leaves the title out.
    #[arg(long, default_value_t = 1.0)]
    pub title_boost: f32,
    /// The weight of a match in the URL's tokens; 0 leaves the URL out.
    #[arg(long, default_value_t = 1.0)]
    pub url_boost: f32,
    /// The weight of a match in the extract; 0 leaves the extract out.
    #[arg(long, default_value_t = 1.0)]
    pub extract_boost: f32,
    /// The weight of each pair of adjacent query tokens found together in a field, on top
    /// of that field's own weight; 0 for no phrase matching.
    #[arg(long, default_value_t = 0.0)]
    pub phrase_boost: f32,
}

impl Default for RetrievalParams {
    fn default() -> Self {
        RetrievalParams {
            title_boost: 1.0,
            url_boost: 1.0,
            extract_boost: 1.0,
            phrase_boost: 0.0,
        }
    }
}

/// One document a retrieval found.
#[derive(Serialize, Debug)]
pub struct RetrievedDocument {
    pub url: String,
    pub title: String,
    pub extract: String,
    pub score: f32,
    pub last_crawled: Option<i64>,
    pub source: Option<i64>,
}

/// Searches the committed documents of an index.
pub struct Retriever {
    fields: RetrievalFields,
    pub(crate) reader: IndexReader,
}

/// The fields a retrieval reads. It searches whichever of the title, URL tokens, extract and
/// the experimental combined `text` the schema indexes, so it also reads the layouts in
/// [`crate::layout`].
struct RetrievalFields {
    url: Field,
    title: Field,
    extract: Field,
    last_crawled: Field,
    source: Field,
    searched: Vec<(Field, SearchedField)>,
}

#[derive(Clone, Copy)]
enum SearchedField {
    Title,
    UrlTokens,
    Extract,
    /// The title, URL tokens and extract in one field, which can't be weighed apart.
    Combined,
}

impl RetrievalFields {
    fn from_schema(schema: &Schema) -> anyhow::Result<Self> {
        let candidates = [
            ("title", SearchedField::Title),
            ("url_tokens", SearchedField::UrlTokens),
            ("extract", SearchedField::Extract),
            ("text", SearchedField::Combined),
        ];
        let searched: Vec<(Field, SearchedField)> = candidates
            .into_iter()
            .filter_map(|(name, kind)| {
                let field = schema.get_field(name).ok()?;
                schema
                    .get_field_entry(field)
                    .is_indexed()
                    .then_some((field, kind))
            })
            .collect();
        if searched.is_empty() {
            bail!("The schema has no searched text field");
        }
        Ok(RetrievalFields {
            url: schema.get_field("url")?,
            title: schema.get_field("title")?,
            extract: schema.get_field("extract")?,
            last_crawled: schema.get_field("last_crawled")?,
            source: schema.get_field("source")?,
            searched,
        })
    }
}

impl SearchedField {
    fn boost(self, params: &RetrievalParams) -> f32 {
        match self {
            SearchedField::Title => params.title_boost,
            SearchedField::UrlTokens => params.url_boost,
            SearchedField::Extract => params.extract_boost,
            SearchedField::Combined => 1.0,
        }
    }
}

impl Retriever {
    /// A retriever of what `index` had committed when it was made, until [`Self::reload`].
    ///
    /// # Errors
    ///
    /// Fails if the index can't be read, or its schema lacks a field or has nothing to search.
    pub fn new(index: &Index) -> anyhow::Result<Self> {
        let fields = RetrievalFields::from_schema(&index.schema())?;
        let reader = index
            .reader_builder()
            .reload_policy(ReloadPolicy::Manual)
            .try_into()?;
        Ok(Retriever { fields, reader })
    }

    /// Moves on to what has been committed since.
    ///
    /// # Errors
    ///
    /// Fails if the index's metadata can't be read.
    pub fn reload(&self) -> anyhow::Result<()> {
        Ok(self.reader.reload()?)
    }

    pub(crate) fn searcher(&self) -> Searcher {
        self.reader.searcher()
    }

    /// The `limit` documents with the highest score for any of the tokens of `terms`.
    ///
    /// # Errors
    ///
    /// Fails if `limit` is 0 or over [`MAX_RETRIEVED`], if a weight is negative or not a
    /// number, if tantivy can't search, or if a document can't be read.
    pub fn retrieve(
        &self,
        terms: &[String],
        limit: usize,
        params: &RetrievalParams,
    ) -> anyhow::Result<Vec<RetrievedDocument>> {
        let searcher = self.searcher();
        let top = self.top_scores(&searcher, terms, limit, params)?;
        top.into_iter()
            .map(|(score, address)| {
                let document: TantivyDocument = searcher.doc(address)?;
                Ok(RetrievedDocument {
                    url: text(&document, self.fields.url)?,
                    title: text(&document, self.fields.title)?,
                    extract: text(&document, self.fields.extract)?,
                    score,
                    last_crawled: int(&document, self.fields.last_crawled),
                    source: int(&document, self.fields.source),
                })
            })
            .collect()
    }

    /// The scores of the top documents, without reading the documents: the postings alone.
    ///
    /// # Errors
    ///
    /// Fails as [`Self::retrieve`] does, except that no document is read.
    pub fn scores(
        &self,
        terms: &[String],
        limit: usize,
        params: &RetrievalParams,
    ) -> anyhow::Result<Vec<f32>> {
        let top = self.top_scores(&self.searcher(), terms, limit, params)?;
        Ok(top.into_iter().map(|(score, _)| score).collect())
    }

    fn top_scores(
        &self,
        searcher: &Searcher,
        terms: &[String],
        limit: usize,
        params: &RetrievalParams,
    ) -> anyhow::Result<Vec<(f32, DocAddress)>> {
        if !(1..=MAX_RETRIEVED).contains(&limit) {
            bail!("The limit must be from 1 to {MAX_RETRIEVED}, not {limit}");
        }
        let weights = [
            params.title_boost,
            params.url_boost,
            params.extract_boost,
            params.phrase_boost,
        ];
        if !weights.iter().all(|weight| *weight >= 0.0) {
            bail!("The weights must be at least 0: {params:?}");
        }
        let query = self.query(&tokenize(terms), params);
        Ok(searcher.search(&query, &TopDocs::with_limit(limit).order_by_score())?)
    }

    /// Each token in each weighted field, and each adjacent pair of tokens as a phrase, all
    /// optional, so a document's score is the sum of the weighted BM25 of what it matches.
    fn query(&self, tokens: &[String], params: &RetrievalParams) -> BooleanQuery {
        let mut clauses: Vec<(Occur, Box<dyn Query>)> = Vec::new();
        for &(field, kind) in &self.fields.searched {
            let boost = kind.boost(params);
            if boost <= 0.0 {
                continue;
            }
            for token in tokens {
                let term = Term::from_field_text(field, token);
                let query = TermQuery::new(term, IndexRecordOption::WithFreqs);
                clauses.push((Occur::Should, boosted(query, boost)));
            }
            if params.phrase_boost <= 0.0 {
                continue;
            }
            for pair in tokens.windows(2) {
                let terms = pair
                    .iter()
                    .map(|token| Term::from_field_text(field, token))
                    .collect();
                let query = PhraseQuery::new(terms);
                clauses.push((Occur::Should, boosted(query, boost * params.phrase_boost)));
            }
        }
        BooleanQuery::new(clauses)
    }
}

fn boosted(query: impl Query, boost: f32) -> Box<dyn Query> {
    Box::new(BoostQuery::new(Box::new(query), boost))
}

/// The tokens of `terms`, split as the index splits text.
fn tokenize(terms: &[String]) -> Vec<String> {
    let mut analyzer = mwmbl_analyzer();
    let mut tokens = Vec::new();
    for term in terms {
        let mut stream = analyzer.token_stream(term);
        while stream.advance() {
            tokens.push(stream.token().text.clone());
        }
    }
    tokens
}

/// A query to retrieve for, as a line of the input to [`retrieve_queries`].
#[derive(Deserialize)]
pub struct QueryLine {
    pub query: String,
    pub terms: Vec<String>,
}

#[derive(Serialize)]
struct UrlScore {
    url: String,
    score: f32,
}

/// What `retrieve_queries` writes for each result.
#[derive(Clone, Copy, Debug, PartialEq, Eq, clap::ValueEnum)]
pub enum Output {
    /// The whole document.
    Documents,
    /// Its URL and score.
    Urls,
    /// Its score alone, which reads no documents, to measure what the postings cost.
    Scores,
}

#[derive(Serialize)]
#[serde(untagged)]
enum Results {
    Documents(Vec<RetrievedDocument>),
    Urls(Vec<UrlScore>),
    Scores(Vec<f32>),
}

#[derive(Serialize)]
struct ResultsLine<'a> {
    query: &'a str,
    /// How long the retrieval took, for measuring latency.
    elapsed_ms: f64,
    results: Results,
}

/// Retrieves for each `{"query", "terms"}` line of `input`, and writes a `{"query",
/// "elapsed_ms", "results"}` line for each to `output`, in the same order, each result as `output_mode`
/// says.
///
/// # Errors
///
/// Fails if a line isn't a query, if a retrieval fails, or if writing fails.
pub fn retrieve_queries(
    retriever: &Retriever,
    input: impl BufRead,
    mut output: impl Write,
    limit: usize,
    params: &RetrievalParams,
    output_mode: Output,
) -> anyhow::Result<()> {
    let queries = input
        .lines()
        .enumerate()
        .map(|(number, line)| {
            let query = serde_json::from_str(&line?)
                .with_context(|| format!("Line {} isn't a query", number + 1))?;
            Ok(query)
        })
        .collect::<anyhow::Result<Vec<QueryLine>>>()?;
    let query_results = queries
        .par_iter()
        .map(|query| {
            let started = Instant::now();
            let results = results(retriever, &query.terms, limit, params, output_mode)?;
            Ok((started.elapsed().as_secs_f64() * 1000.0, results))
        })
        .collect::<anyhow::Result<Vec<_>>>()?;
    for (query, (elapsed_ms, results)) in queries.iter().zip(query_results) {
        let line = ResultsLine {
            query: &query.query,
            elapsed_ms,
            results,
        };
        serde_json::to_writer(&mut output, &line)?;
        output.write_all(b"\n")?;
    }
    output.flush()?;
    Ok(())
}

fn results(
    retriever: &Retriever,
    terms: &[String],
    limit: usize,
    params: &RetrievalParams,
    output_mode: Output,
) -> anyhow::Result<Results> {
    if output_mode == Output::Scores {
        return Ok(Results::Scores(retriever.scores(terms, limit, params)?));
    }
    let documents = retriever.retrieve(terms, limit, params)?;
    if output_mode == Output::Documents {
        return Ok(Results::Documents(documents));
    }
    let urls = documents
        .into_iter()
        .map(|document| UrlScore {
            url: document.url,
            score: document.score,
        })
        .collect();
    Ok(Results::Urls(urls))
}

pub(crate) fn text(document: &TantivyDocument, field: Field) -> anyhow::Result<String> {
    let Some(text) = document.get_first(field).and_then(|value| value.as_str()) else {
        bail!("A stored document has no text in a field every document has");
    };
    Ok(text.to_owned())
}

pub(crate) fn int(document: &TantivyDocument, field: Field) -> Option<i64> {
    document.get_first(field).and_then(|value| value.as_i64())
}
