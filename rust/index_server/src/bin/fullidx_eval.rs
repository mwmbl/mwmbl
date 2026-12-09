//! Evaluates ways of choosing the terms a document is filed under on the full index,
//! without reindexing it. Evaluation only, not part of the server.
//!
//! The evaluation queries read a few thousand of the index's pages, listed in a pages.json
//! (`old_index_pages keys`). `scan` reads every page of an index once and keeps each
//! document that could be filed on one of them under any selection: one with a unigram or
//! adjacent bigram of its title, URL or extract hashing there. `build` then files those
//! documents under one selection's terms, merging each page as the server does, and writes
//! the pages as `old_index_pages candidates` reads them.
//!
//! ```sh
//! fullidx-eval scan base.tinysearch pages.json docs.jsonl
//! fullidx-eval build docs.jsonl pages.json base.tinysearch out/first10 --arm first:10
//! ```

use std::cmp::Reverse;
use std::collections::{BTreeMap, BinaryHeap, HashMap, HashSet};
use std::fs::{self, File};
use std::io::{BufRead, BufReader, BufWriter, Write};
use std::os::unix::fs::FileExt;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Instant;

use anyhow::{Context, bail};
use clap::{Parser, Subcommand};
use mwmbl_core::constants::METADATA_BYTES;
use mwmbl_core::index::{
    PageIoError, decode_index_page, prepare_url_for_tokenizing, tokenize_document,
};
use mwmbl_core::indexer::{Document, DocumentSource, PageItem, TinyIndexMetadata};
use mwmbl_core::rank::{QueryMatchers, heuristic_score, heuristic_score_bound};
use mwmbl_core::rebuild::{empty_page, fits_page, key_page_index, merge_page, serialise_page};
use mwmbl_core::tokenizer::{clean_unicode, strip_punctuation};
use mwmbl_core::top_terms::{Field, STOPWORDS, TermIdf, candidate_terms, term_hash};
use ordered_float::OrderedFloat;
use serde::{Deserialize, Serialize};

/// Pages a scan worker reads at once.
const CHUNK_PAGES: usize = 1024;

#[derive(Parser)]
#[command(name = "fullidx-eval")]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    /// Keep every document that could be filed on one of the pages
    Scan {
        index: PathBuf,
        pages: PathBuf,
        /// The IDF table, which says which terms are head terms
        idf: PathBuf,
        output_dir: PathBuf,
        #[arg(long, default_value_t = 8)]
        threads: usize,
        /// Read only this many pages from the start, to time a scan
        #[arg(long)]
        limit_pages: Option<usize>,
        /// Set the head terms' thresholds from one chunk of pages in this many
        #[arg(long, default_value_t = 20)]
        sample_one_in: usize,
        #[arg(long, default_value_t = 50_000.0)]
        head_offers: f64,
        #[arg(long, default_value_t = 795_000_000.0)]
        num_documents: f64,
        #[arg(long, default_value_t = 10_000)]
        keep_per_head_term: usize,
    },
    /// Time the scan's steps on the first pages of an index, on one thread
    Bench { index: PathBuf, pages: usize },
    /// Check that the scan's term enumeration matches `candidate_terms` on a docs file
    CheckTerms { docs: PathBuf },
    /// Print the term model's features for each term on standard input, tab separated, for
    /// `fullidx_term_model.py` to train on
    TermFeatures,
    /// Write the documents of evenly spread pages with the terms an IDF arm files them
    /// under, to see what kind of terms it picks
    SampleTerms {
        index: PathBuf,
        idf: PathBuf,
        #[arg(long, default_value_t = 2000)]
        pages: usize,
        #[arg(long, default_value_t = 10)]
        num_terms: usize,
    },
    /// As `sample-terms`, for the documents of a scan's docs file whose URLs are on
    /// standard input
    DocumentTerms {
        docs: PathBuf,
        idf: PathBuf,
        #[arg(long, default_value_t = 10)]
        num_terms: usize,
    },
    /// File the scanned documents under an arm's terms and write the pages they reach
    Build {
        /// The scan's output directory
        scan_dir: PathBuf,
        pages: PathBuf,
        /// The index the pages came from, whose metadata the output starts with
        index: PathBuf,
        output_dir: PathBuf,
        /// today, first:N, mindf:MIN_DF, idf:N[:MIN_DF], idf-unigrams:N[:MIN_DF] or
        /// qlm:N:POWER (with --idf), query-vocab (with --query-model) or model:N:THRESHOLD
        /// (with --idf and --term-model)
        #[arg(long)]
        arm: String,
        #[arg(long)]
        idf: Option<PathBuf>,
        /// Term counts in the autocomplete data, from `fullidx_eval.py query-model`
        #[arg(long)]
        query_model: Option<PathBuf>,
        /// The term model's weights, from `fullidx_term_model.py train`
        #[arg(long)]
        term_model: Option<PathBuf>,
        /// Orders the documents: each seed is another arrival order
        #[arg(long, default_value_t = 0)]
        seed: u64,
        /// Documents per batch, as the crawler submits them. 0 offers all at once.
        #[arg(long, default_value_t = 500)]
        batch: usize,
        #[arg(long, default_value_t = 8)]
        threads: usize,
        /// A head term's page is verified exact if at least this many of the arm's offers
        /// to it reach the scan's threshold
        #[arg(long, default_value_t = 100)]
        verify_depth: usize,
    },
}

#[derive(Deserialize)]
struct PagesFile {
    pages: Vec<usize>,
}

/// A logistic regression over the shape of a term (its tokens' kinds and lengths), trained
/// to tell the terms people search for from those an IDF arm picks. See
/// `fullidx_term_model.py`, which trains it on `term_features`.
#[derive(Deserialize)]
struct TermModel {
    bias: f32,
    weights: HashMap<String, f32>,
}

/// Words that join a URL's host and path parts into terms nobody searches for, such as
/// "www libhunt" or "com johnvh".
const URL_WORDS: [&str; 18] = [
    "www", "com", "org", "net", "http", "https", "html", "htm", "php", "aspx", "asp", "io", "co",
    "uk", "de", "index", "en", "amp",
];

impl TermModel {
    fn load(path: &Path) -> anyhow::Result<TermModel> {
        let text =
            fs::read_to_string(path).with_context(|| format!("Reading {}", path.display()))?;
        Ok(serde_json::from_str(&text)?)
    }

    fn probability(&self, term: &str) -> f32 {
        let logit = self.bias
            + term_features(term)
                .iter()
                .filter_map(|feature| self.weights.get(feature))
                .sum::<f32>();
        1.0 / (1.0 + (-logit).exp())
    }
}

/// The kinds and lengths of a unigram's token or a bigram's two, and the bigram's pair of
/// kinds.
fn term_features(term: &str) -> Vec<String> {
    let mut features = Vec::new();
    match term.split_once(' ') {
        None => {
            features.push("unigram".to_owned());
            token_features(term, "u.", &mut features);
        }
        Some((first, second)) => {
            features.push("bigram".to_owned());
            let first_kind = token_features(first, "b0.", &mut features);
            let second_kind = token_features(second, "b1.", &mut features);
            features.push(format!("pair={first_kind}|{second_kind}"));
        }
    }
    features
}

fn length_bucket(length: usize) -> &'static str {
    match length {
        0..=1 => "1",
        2 => "2",
        3 => "3",
        4..=6 => "6",
        7..=10 => "10",
        11..=15 => "15",
        16..=25 => "25",
        _ => "long",
    }
}

fn token_kind(token: &str) -> String {
    if !token.chars().any(char::is_alphanumeric) {
        return "symbol".to_owned();
    }
    if token.chars().all(|c| c.is_ascii_digit()) {
        let size = if token.chars().count() <= 4 {
            "<=4"
        } else {
            ">4"
        };
        return format!("digits{size}");
    }
    if token.chars().all(char::is_alphabetic) {
        return "alpha".to_owned();
    }
    if token.chars().all(char::is_alphanumeric) {
        return "alnum".to_owned();
    }
    let has_digit = token.chars().any(|c| c.is_ascii_digit());
    for (mark, name) in [
        ('\'', "apostrophe"),
        ('/', "slash"),
        ('.', "dot"),
        ('_', "underscore"),
        ('-', "hyphen"),
    ] {
        if token.contains(mark) {
            let digit = if has_digit { "+digit" } else { "" };
            return format!("{name}{digit}");
        }
    }
    "punct".to_owned()
}

/// Adds the token's features under `prefix`, and returns what stands for it in a pair.
fn token_features(token: &str, prefix: &str, features: &mut Vec<String>) -> String {
    let kind = token_kind(token);
    features.push(format!("{prefix}kind={kind}"));
    features.push(format!(
        "{prefix}len={}",
        length_bucket(token.chars().count())
    ));
    if STOPWORDS.contains(token) {
        features.push(format!("{prefix}stop"));
        return "stop".to_owned();
    }
    kind
}

/// About how many documents the index holds, for turning an IDF into a document count.
const DOCUMENTS_IN_INDEX: f64 = 795e6;

/// How many distinct autocomplete queries and suggestions hold each term, from
/// `fullidx_eval.py query-model`.
struct QueryModel(HashMap<String, u32>);

impl QueryModel {
    fn load(path: &Path) -> anyhow::Result<QueryModel> {
        let mut counts = HashMap::new();
        for line in fs::read_to_string(path)?.lines() {
            let (term, count) = line
                .rsplit_once('\t')
                .with_context(|| format!("Bad query model line {line:?}"))?;
            counts.insert(term.to_owned(), count.parse()?);
        }
        Ok(QueryModel(counts))
    }

    fn count(&self, term: &str) -> u32 {
        self.0.get(term).copied().unwrap_or(0)
    }
}

/// About how many documents in the index hold `term`.
fn document_frequency(idf: &TermIdf, term: &str) -> f64 {
    DOCUMENTS_IN_INDEX * f64::from(-idf.idf(term)).exp()
}

enum Arm {
    Today,
    First(usize),
    /// Today's terms, without those fewer than `min_df` documents hold: like the old
    /// crawler, which only sent the terms a batch had many new documents for
    MinDf {
        idf: TermIdf,
        min_df: f64,
    },
    /// The candidate terms with the best IDF times field weight, among those at least
    /// `min_df` documents hold
    Idf {
        idf: TermIdf,
        num_terms: usize,
        unigrams_only: bool,
        min_df: f64,
    },
    /// As `Idf`, with each term's score multiplied by (its query count + 1)^power, to
    /// favour terms people search for
    Query {
        idf: TermIdf,
        model: QueryModel,
        num_terms: usize,
        power: f32,
    },
    /// Today's terms that appear in the autocomplete data
    QueryVocabulary(QueryModel),
    /// As `Idf`, among the terms the term model gives at least `threshold`, without URL
    /// terms that hold a URL word
    Model {
        idf: TermIdf,
        model: TermModel,
        num_terms: usize,
        threshold: f32,
    },
}

impl Arm {
    fn parse(
        spec: &str,
        idf: Option<&Path>,
        query_model: Option<&Path>,
        term_model: Option<&Path>,
    ) -> anyhow::Result<Arm> {
        let mut parts = spec.split(':');
        let name = parts.next().unwrap_or_default();
        let numbers: Vec<&str> = parts.collect();
        let number = |position: usize| -> anyhow::Result<f64> {
            numbers
                .get(position)
                .with_context(|| format!("Arm {spec} needs a number in place {}", position + 1))?
                .parse()
                .with_context(|| format!("Arm {spec}"))
        };
        let load_idf =
            || -> anyhow::Result<TermIdf> { TermIdf::load(idf.context("This arm needs --idf")?) };
        let load_model = || -> anyhow::Result<QueryModel> {
            QueryModel::load(query_model.context("This arm needs --query-model")?)
        };
        #[allow(clippy::cast_possible_truncation, clippy::cast_sign_loss)]
        let count = |position: usize| -> anyhow::Result<usize> { Ok(number(position)? as usize) };
        Ok(match name {
            "today" => Arm::Today,
            "first" => Arm::First(count(0)?),
            "mindf" => Arm::MinDf {
                idf: load_idf()?,
                min_df: number(0)?,
            },
            "idf" | "idf-unigrams" => Arm::Idf {
                idf: load_idf()?,
                num_terms: count(0)?,
                unigrams_only: name == "idf-unigrams",
                min_df: if numbers.len() > 1 { number(1)? } else { 0.0 },
            },
            #[allow(clippy::cast_possible_truncation)]
            "qlm" => Arm::Query {
                idf: load_idf()?,
                model: load_model()?,
                num_terms: count(0)?,
                power: number(1)? as f32,
            },
            "query-vocab" => Arm::QueryVocabulary(load_model()?),
            #[allow(clippy::cast_possible_truncation)]
            "model" => Arm::Model {
                idf: load_idf()?,
                model: TermModel::load(term_model.context("This arm needs --term-model")?)?,
                num_terms: count(0)?,
                threshold: number(1)? as f32,
            },
            _ => bail!("Unknown arm {spec}"),
        })
    }

    /// The terms the document is filed under, best first.
    fn terms(&self, url: &str, title: &str, extract: &str) -> Vec<String> {
        match self {
            Arm::Today => tokenize_document(url, title, extract),
            Arm::First(n) => tokenize_document(url, title, extract)
                .into_iter()
                .take(*n)
                .collect(),
            Arm::MinDf { idf, min_df } => tokenize_document(url, title, extract)
                .into_iter()
                .filter(|term| document_frequency(idf, term) >= *min_df)
                .collect(),
            Arm::Idf {
                idf,
                num_terms,
                unigrams_only,
                min_df,
            } => best_terms(url, title, extract, *num_terms, |term, _| {
                let eligible = !(*unigrams_only && term.contains(' '))
                    && document_frequency(idf, term) >= *min_df;
                eligible.then(|| idf.idf(term))
            }),
            Arm::Query {
                idf,
                model,
                num_terms,
                power,
            } => best_terms(url, title, extract, *num_terms, |term, _| {
                #[allow(clippy::cast_precision_loss)]
                let prior = (model.count(term) as f32 + 1.0).powf(*power);
                Some(idf.idf(term) * prior)
            }),
            Arm::QueryVocabulary(model) => tokenize_document(url, title, extract)
                .into_iter()
                .filter(|term| model.count(term) > 0)
                .collect(),
            Arm::Model {
                idf,
                model,
                num_terms,
                threshold,
            } => best_terms(url, title, extract, *num_terms, |term, field| {
                let url_join =
                    field == Field::Url && term.split(' ').any(|token| URL_WORDS.contains(&token));
                let eligible = !url_join && model.probability(term) >= *threshold;
                eligible.then(|| idf.idf(term))
            }),
        }
    }
}

/// The `n` candidate terms with the best score times field weight, skipping stop words and
/// the terms `score` gives none, with `top_terms`'s tie-breaking.
fn best_terms(
    url: &str,
    title: &str,
    extract: &str,
    n: usize,
    score: impl Fn(&str, Field) -> Option<f32>,
) -> Vec<String> {
    let mut scored: Vec<(f32, String)> = candidate_terms(url, title, extract)
        .into_iter()
        .filter(|(term, _)| !STOPWORDS.contains(term.as_str()))
        .filter_map(|(term, field)| Some((score(&term, field)? * field.weight(), term)))
        .collect();
    scored.sort_unstable_by(|(score, term), (other_score, other_term)| {
        other_score
            .total_cmp(score)
            .then_with(|| other_term.cmp(term))
    });
    scored.into_iter().take(n).map(|(_, term)| term).collect()
}

fn read_metadata(file: &File) -> anyhow::Result<(Vec<u8>, TinyIndexMetadata)> {
    let mut header = vec![0; METADATA_BYTES];
    file.read_exact_at(&mut header, 0)
        .context("Could not read the index's metadata")?;
    let metadata = TinyIndexMetadata::from_bytes(&header)?;
    Ok((header, metadata))
}

fn read_pages(path: &Path) -> anyhow::Result<Vec<usize>> {
    let text = fs::read_to_string(path).with_context(|| format!("Reading {}", path.display()))?;
    let mut pages = serde_json::from_str::<PagesFile>(&text)?.pages;
    pages.sort_unstable();
    pages.dedup();
    Ok(pages)
}

struct Bitset(Vec<u64>);

impl Bitset {
    fn new(size: usize, members: &[usize]) -> Bitset {
        let mut words = vec![0; size.div_ceil(64)];
        for &member in members {
            words[member / 64] |= 1 << (member % 64);
        }
        Bitset(words)
    }

    fn contains(&self, member: usize) -> bool {
        self.0[member / 64] & (1 << (member % 64)) != 0
    }
}

/// Calls `f` with each unigram and adjacent bigram of the title, URL and extract, as
/// `candidate_terms` finds them, without building a map: the scan runs it on every copy
/// in the index. Terms may repeat.
fn for_each_term(url: &str, title: &str, extract: &str, mut f: impl FnMut(&str)) {
    let prepared_url = prepare_url_for_tokenizing(url);
    let mut bigram = String::new();
    for text in [title, prepared_url.as_str(), extract] {
        let lowered = text.to_lowercase();
        let mut tokens: Vec<&str> = lowered
            .split(|c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c))
            .filter(|token| !token.is_empty())
            .map(strip_punctuation)
            .collect();
        if text.ends_with('…') {
            tokens.truncate(tokens.len().saturating_sub(2));
        }
        for token in &tokens {
            f(token);
        }
        for pair in tokens.windows(2) {
            bigram.clear();
            bigram.push_str(pair[0]);
            bigram.push(' ');
            bigram.push_str(pair[1]);
            f(&bigram);
        }
    }
}

/// `heuristic_score_bound` tightened for one term. A field's match score is
/// 2^(matched length - term length) / where the last match ends, and a match can't end
/// before the shortest of the term's words does.
fn term_bound(document_bound: f32, term: &str) -> f32 {
    let shortest = term
        .split_whitespace()
        .map(|word| word.chars().count())
        .min()
        .unwrap_or(1)
        .max(1);
    document_bound / shortest as f32
}

/// The settings a scan and the build that checks its pages share.
#[derive(Serialize, Deserialize)]
struct ScanSettings {
    /// A term is a head term if about this many documents hold it, by the IDF table
    head_offers: f64,
    /// Documents in the index, for turning an IDF into a document count
    num_documents: f64,
    /// About how many of a head term's documents to keep: those scoring at least its threshold
    keep_per_head_term: usize,
}

impl ScanSettings {
    fn is_head(&self, idf: &TermIdf, term: &str) -> bool {
        self.num_documents * f64::from(-idf.idf(term)).exp() > self.head_offers
    }
}

/// The heuristic score of documents for one term, with its matchers built once.
#[derive(Default)]
struct Scorer {
    matchers: HashMap<String, QueryMatchers>,
}

impl Scorer {
    fn score(&mut self, term: &str, document: &Document) -> f32 {
        let matchers = self.matchers.entry(term.to_owned()).or_insert_with(|| {
            let terms: Vec<&str> = term.split_whitespace().collect();
            QueryMatchers::new(&terms, true)
        });
        heuristic_score(matchers, document)
    }
}

/// The best `capacity` scores seen.
struct TopScores {
    capacity: usize,
    heap: BinaryHeap<Reverse<OrderedFloat<f32>>>,
}

impl TopScores {
    fn new(capacity: usize) -> TopScores {
        TopScores {
            capacity,
            heap: BinaryHeap::with_capacity(capacity + 1),
        }
    }

    /// The least score that would still get in: 0 until it is full.
    fn floor(&self) -> f32 {
        if self.heap.len() < self.capacity {
            0.0
        } else {
            self.heap.peek().map_or(0.0, |Reverse(score)| score.0)
        }
    }

    fn push(&mut self, score: f32) {
        self.heap.push(Reverse(OrderedFloat(score)));
        if self.heap.len() > self.capacity {
            self.heap.pop();
        }
    }
}

struct ScanContext<'a> {
    file: &'a File,
    page_size: usize,
    num_pages: usize,
    pages_to_read: usize,
    wanted: &'a Bitset,
    idf: &'a TermIdf,
    settings: &'a ScanSettings,
}

impl ScanContext<'_> {
    /// Calls `f` with each readable page's number and documents, over the chunks
    /// `include` picks, split between `threads` workers each with its own `state`.
    fn for_each_page<S: Send>(
        &self,
        threads: usize,
        include: impl Fn(usize) -> bool + Sync,
        make_state: impl Fn(usize) -> anyhow::Result<S> + Sync,
        f: impl Fn(&mut S, usize, Vec<Document>) -> anyhow::Result<()> + Sync,
    ) -> anyhow::Result<Vec<S>> {
        let next_chunk = AtomicUsize::new(0);
        let start = Instant::now();
        let states = Mutex::new(Vec::new());
        std::thread::scope(|scope| -> anyhow::Result<()> {
            let workers: Vec<_> = (0..threads)
                .map(|worker| {
                    let (next_chunk, states, include, make_state, f) =
                        (&next_chunk, &states, &include, &make_state, &f);
                    scope.spawn(move || -> anyhow::Result<()> {
                        let mut state = make_state(worker)?;
                        let mut buffer = vec![0; CHUNK_PAGES * self.page_size];
                        loop {
                            let chunk = next_chunk.fetch_add(1, Ordering::Relaxed);
                            let first = chunk * CHUNK_PAGES;
                            if first >= self.pages_to_read {
                                break;
                            }
                            if !include(chunk) {
                                continue;
                            }
                            let count = CHUNK_PAGES.min(self.pages_to_read - first);
                            let bytes = &mut buffer[..count * self.page_size];
                            let offset = METADATA_BYTES + first * self.page_size;
                            self.file.read_exact_at(bytes, offset as u64)?;
                            for (i, page) in bytes.chunks_exact(self.page_size).enumerate() {
                                match decode_index_page::<Document>(page) {
                                    Ok(documents) => f(&mut state, first + i, documents)?,
                                    Err(PageIoError::Unreadable(_)) => {}
                                    Err(error) => return Err(error.into()),
                                }
                            }
                            if chunk.is_multiple_of(5000) {
                                let elapsed = start.elapsed().as_secs_f64();
                                eprintln!(
                                    "  page {first} of {}, {elapsed:.0}s",
                                    self.pages_to_read
                                );
                            }
                        }
                        states.lock().expect("A scan worker panicked").push(state);
                        Ok(())
                    })
                })
                .collect();
            for worker in workers {
                worker.join().expect("A scan worker panicked")?;
            }
            Ok(())
        })?;
        Ok(states.into_inner().expect("A scan worker panicked"))
    }

    /// The head terms on the wanted pages that `document` files under, as any selection
    /// could choose them, and whether it has a tail term on one.
    fn wanted_terms(&self, document: &Document, head: &mut Vec<String>) -> bool {
        head.clear();
        let mut has_tail = false;
        for_each_term(
            document.url(),
            document.title(),
            document.extract(),
            |term| {
                if self.wanted.contains(key_page_index(term, self.num_pages)) {
                    if self.settings.is_head(self.idf, term) {
                        if !head.iter().any(|seen| seen == term) {
                            head.push(term.to_owned());
                        }
                    } else {
                        has_tail = true;
                    }
                }
            },
        );
        has_tail
    }
}

#[derive(Default)]
struct SampleState {
    top: HashMap<String, TopScores>,
    scorer: Scorer,
    bound_violations: usize,
}

struct KeepState {
    writer: BufWriter<File>,
    scorer: Scorer,
    copies: usize,
    kept: usize,
    scored: usize,
    bound_violations: usize,
}

#[allow(clippy::too_many_arguments)]
fn scan(
    index: &Path,
    pages: &Path,
    idf: &Path,
    output_dir: &Path,
    threads: usize,
    limit_pages: Option<usize>,
    sample_one_in: usize,
    settings: ScanSettings,
) -> anyhow::Result<()> {
    let start = Instant::now();
    let file = File::open(index).with_context(|| format!("Opening {}", index.display()))?;
    let (_, metadata) = read_metadata(&file)?;
    let idf = TermIdf::load(idf)?;
    let num_pages = metadata.num_pages();
    let wanted = Bitset::new(num_pages, &read_pages(pages)?);
    let context = ScanContext {
        file: &file,
        page_size: metadata.page_size(),
        num_pages,
        pages_to_read: limit_pages.unwrap_or(num_pages).min(num_pages),
        wanted: &wanted,
        idf: &idf,
        settings: &settings,
    };
    fs::create_dir_all(output_dir)?;

    // Phase 1: each head term's threshold, the score of about its keep_per_head_term-th
    // best document, from a sample of the chunks.
    let sample_capacity = settings.keep_per_head_term.div_ceil(sample_one_in);
    eprintln!("Sampling one chunk in {sample_one_in} for the head terms' thresholds");
    let samples = context.for_each_page(
        threads,
        |chunk| chunk.is_multiple_of(sample_one_in),
        |_| Ok(SampleState::default()),
        |state, _, documents| {
            let mut head = Vec::new();
            for document in &documents {
                context.wanted_terms(document, &mut head);
                if head.is_empty() {
                    continue;
                }
                let document_bound = heuristic_score_bound(document);
                for term in &head {
                    let bound = term_bound(document_bound, term);
                    let top = state
                        .top
                        .entry(term.clone())
                        .or_insert_with(|| TopScores::new(sample_capacity));
                    if bound > top.floor() {
                        let score = state.scorer.score(term, document);
                        if score > bound {
                            state.bound_violations += 1;
                        }
                        top.push(score);
                    }
                }
            }
            Ok(())
        },
    )?;
    let mut merged: HashMap<String, TopScores> = HashMap::new();
    let mut bound_violations = 0;
    for sample in samples {
        bound_violations += sample.bound_violations;
        for (term, top) in sample.top {
            let into = merged
                .entry(term)
                .or_insert_with(|| TopScores::new(sample_capacity));
            for Reverse(score) in top.heap {
                into.push(score.0);
            }
        }
    }
    let thresholds: BTreeMap<String, f32> = merged
        .into_iter()
        .map(|(term, top)| (term, top.floor()))
        .collect();
    let num_thresholds = thresholds.values().filter(|&&floor| floor > 0.0).count();
    eprintln!(
        "{} head terms on the wanted pages, {num_thresholds} with a threshold, after {:.0}s",
        thresholds.len(),
        start.elapsed().as_secs_f64()
    );

    // Phase 2: keep each copy with a tail term on a wanted page, or a head term it scores
    // at least the threshold for.
    let states = context.for_each_page(
        threads,
        |_| true,
        |worker| {
            Ok(KeepState {
                writer: BufWriter::new(File::create(
                    output_dir.join(format!("kept-{worker}.jsonl")),
                )?),
                scorer: Scorer::default(),
                copies: 0,
                kept: 0,
                scored: 0,
                bound_violations: 0,
            })
        },
        |state, page, documents| {
            let mut head = Vec::new();
            for document in &documents {
                state.copies += 1;
                let has_tail = context.wanted_terms(document, &mut head);
                let keep = has_tail || {
                    let document_bound = heuristic_score_bound(document);
                    head.iter().any(|term| {
                        let bound = term_bound(document_bound, term);
                        let threshold = thresholds.get(term).copied().unwrap_or(0.0);
                        if bound < threshold {
                            return false;
                        }
                        state.scored += 1;
                        let score = state.scorer.score(term, document);
                        if score > bound {
                            state.bound_violations += 1;
                        }
                        score >= threshold
                    })
                };
                if keep {
                    state.kept += 1;
                    write!(state.writer, "{page}\t")?;
                    serde_json::to_writer(&mut state.writer, &PageItem(document))?;
                    state.writer.write_all(b"\n")?;
                }
            }
            Ok(())
        },
    )?;
    let (mut copies, mut kept, mut scored) = (0, 0, 0);
    for mut state in states {
        state.writer.flush()?;
        copies += state.copies;
        kept += state.kept;
        scored += state.scored;
        bound_violations += state.bound_violations;
    }
    eprintln!(
        "Read {copies} copies and kept {kept}, scoring {scored}, in {:.0}s. The bound was exceeded {bound_violations} times.",
        start.elapsed().as_secs_f64()
    );

    let documents = newest_copy_per_url(output_dir, threads)?;
    eprintln!("{documents} URLs in {:.0}s", start.elapsed().as_secs_f64());
    let summary = serde_json::json!({
        "settings": settings,
        "copies": copies,
        "kept_copies": kept,
        "documents": documents,
        "bound_violations": bound_violations,
        "thresholds": thresholds,
    });
    fs::write(output_dir.join("scan.json"), summary.to_string())?;
    Ok(())
}

/// Writes docs.jsonl from the workers' kept copies: one copy of each URL, the latest
/// crawled, or of those the first in the index. Returns how many.
fn newest_copy_per_url(output_dir: &Path, threads: usize) -> anyhow::Result<usize> {
    let kept_files: Vec<PathBuf> = (0..threads)
        .map(|worker| output_dir.join(format!("kept-{worker}.jsonl")))
        .collect();
    // By URL hash: the newest copy's (last crawled, earliest page) and where it is.
    let mut best: HashMap<u64, (Option<i64>, Reverse<usize>, usize, usize)> = HashMap::new();
    for (file_number, path) in kept_files.iter().enumerate() {
        for (line_number, line) in BufReader::new(File::open(path)?).lines().enumerate() {
            let line = line?;
            let (page, json) = line.split_once('\t').context("A kept line has no page")?;
            let document: Document = serde_json::from_str(json)?;
            let candidate = (
                document.last_crawled(),
                Reverse(page.parse()?),
                file_number,
                line_number,
            );
            let entry = best.entry(term_hash(document.url())).or_insert(candidate);
            if (candidate.0, candidate.1) > (entry.0, entry.1) {
                *entry = candidate;
            }
        }
    }
    let mut chosen: HashSet<(usize, usize)> = best
        .values()
        .map(|&(_, _, file_number, line_number)| (file_number, line_number))
        .collect();
    let mut writer = BufWriter::new(File::create(output_dir.join("docs.jsonl"))?);
    for (file_number, path) in kept_files.iter().enumerate() {
        for (line_number, line) in BufReader::new(File::open(path)?).lines().enumerate() {
            if chosen.remove(&(file_number, line_number)) {
                let line = line?;
                let (_, json) = line.split_once('\t').context("A kept line has no page")?;
                writer.write_all(json.as_bytes())?;
                writer.write_all(b"\n")?;
            }
        }
        fs::remove_file(path)?;
    }
    writer.flush()?;
    Ok(best.len())
}

/// The document as crawled, with its title and extract cleaned as the indexer cleans them:
/// the terms and states of the copy it came from belong to the old filing.
fn as_crawled(document: &Document) -> Document {
    Document::new(
        clean_unicode(document.title()),
        document.url().to_owned(),
        clean_unicode(document.extract()),
        document.score(),
        None,
        None,
        document.user_ids().cloned(),
        document.last_crawled(),
        document.source().cloned(),
    )
}

/// The crawled document filed under `term`.
fn with_term(document: &Document, term: &str) -> Document {
    Document::new(
        document.title().to_owned(),
        document.url().to_owned(),
        document.extract().to_owned(),
        document.score(),
        Some(term.to_owned()),
        None,
        document.user_ids().cloned(),
        document.last_crawled(),
        document.source().cloned(),
    )
}

fn document_term(document: &Document) -> &str {
    document.term().expect("Every offer is filed under a term")
}

/// Whether merging `incoming` into a page holding `stored`, whose scores for their own
/// terms are `stored_scores`, would leave the page as it is, without the cost of a merge.
///
/// The page takes its terms' documents in turn, best first, and keeps the longest prefix
/// that fits. A document that ranks below the deepest turn any term reached comes after
/// everything stored. If it repeats a stored URL or title it is dropped; otherwise, if the
/// page can't hold it as well, the page keeps just what it had. The one difference from
/// merging is the order of documents tied at a turn, which production leaves to a hash
/// map, so merging again may reorder them anyway.
fn leaves_page(
    page_size: usize,
    stored: &[Document],
    stored_scores: &[f32],
    stored_serialised: &[String],
    incoming: &[Document],
    scorer: &mut Scorer,
) -> anyhow::Result<bool> {
    let mut stored_per_term: HashMap<&str, usize> = HashMap::new();
    for document in stored {
        *stored_per_term.entry(document_term(document)).or_default() += 1;
    }
    let deepest_turn = stored_per_term.values().copied().max().unwrap_or(0);
    let urls: HashSet<&str> = stored.iter().map(Document::url).collect();
    let titles: HashSet<&str> = stored.iter().map(Document::title).collect();
    for document in incoming {
        if matches!(document.source(), Some(DocumentSource::Widget)) {
            return Ok(false);
        }
        let term = document_term(document);
        let score = scorer.score(term, document);
        let turn = stored
            .iter()
            .zip(stored_scores)
            .filter(|(other, other_score)| document_term(other) == term && **other_score > score)
            .count();
        if turn < deepest_turn {
            return Ok(false);
        }
        let repeats = urls.contains(document.url()) || titles.contains(document.title());
        if !repeats && fits_page(page_size, stored_serialised, document)? {
            return Ok(false);
        }
    }
    Ok(true)
}

#[derive(Deserialize)]
struct ScanSummary {
    thresholds: BTreeMap<String, f32>,
}

/// What one page came to.
struct BuiltPage {
    bytes: Vec<u8>,
    stored: usize,
    /// Head terms whose offers the scan may have cut short: too few of the arm's reach
    /// the threshold to be sure the page keeps none from below it
    unverified: Vec<String>,
}

#[allow(clippy::too_many_arguments)]
fn build(
    scan_dir: &Path,
    pages: &Path,
    index: &Path,
    output_dir: &Path,
    arm: &Arm,
    seed: u64,
    batch: usize,
    threads: usize,
    verify_depth: usize,
) -> anyhow::Result<()> {
    let start = Instant::now();
    let (header, metadata) = read_metadata(&File::open(index)?)?;
    let num_pages = metadata.num_pages();
    let page_size = metadata.page_size();
    let pages = read_pages(pages)?;
    let wanted: HashSet<usize> = pages.iter().copied().collect();
    let summary: ScanSummary =
        serde_json::from_str(&fs::read_to_string(scan_dir.join("scan.json"))?)?;
    let mut thresholds_by_page: HashMap<usize, Vec<(&str, f32)>> = HashMap::new();
    for (term, &threshold) in &summary.thresholds {
        if threshold > 0.0 {
            thresholds_by_page
                .entry(key_page_index(term, num_pages))
                .or_default()
                .push((term, threshold));
        }
    }

    let head_thresholds: HashMap<&str, f32> = thresholds_by_page
        .values()
        .flatten()
        .map(|&(term, threshold)| (term, threshold))
        .collect();

    let mut documents = Vec::new();
    for line in BufReader::new(File::open(scan_dir.join("docs.jsonl"))?).lines() {
        let document = serde_json::from_str::<Document>(&line?)?;
        documents.push(as_crawled(&document));
    }
    documents.sort_by_cached_key(|document| {
        (
            term_hash(&format!("{seed}:{}", document.url())),
            document.url().to_owned(),
        )
    });
    eprintln!(
        "Loaded {} documents in {:.1}s",
        documents.len(),
        start.elapsed().as_secs_f64()
    );

    // Every offer to a wanted page, as (page, arrival position, term). A head term's offers
    // scoring below its threshold are dropped, as the scan dropped them: only those from
    // documents kept for another term would be left, an arbitrary few.
    let chunk_size = documents.len().div_ceil(threads).max(1);
    let (mut offers, num_terms) = std::thread::scope(|scope| -> anyhow::Result<_> {
        let workers: Vec<_> = documents
            .chunks(chunk_size)
            .enumerate()
            .map(|(chunk_number, chunk)| {
                let wanted = &wanted;
                let head_thresholds = &head_thresholds;
                scope.spawn(move || {
                    let mut scorer = Scorer::default();
                    let mut offers: Vec<(usize, u32, String)> = Vec::new();
                    let mut num_terms = 0;
                    for (offset, document) in chunk.iter().enumerate() {
                        let position = u32::try_from(chunk_number * chunk_size + offset)
                            .expect("Too many documents for a u32 position");
                        let terms = arm.terms(document.url(), document.title(), document.extract());
                        num_terms += terms.len();
                        let document_bound = heuristic_score_bound(document);
                        for term in terms {
                            let page = key_page_index(&term, num_pages);
                            if !wanted.contains(&page) {
                                continue;
                            }
                            if let Some(&threshold) = head_thresholds.get(term.as_str())
                                && (term_bound(document_bound, &term) < threshold
                                    || scorer.score(&term, document) < threshold)
                            {
                                continue;
                            }
                            offers.push((page, position, term));
                        }
                    }
                    (offers, num_terms)
                })
            })
            .collect();
        let mut offers = Vec::new();
        let mut num_terms = 0;
        for worker in workers {
            let (worker_offers, worker_terms) = worker.join().expect("An offer worker panicked");
            offers.extend(worker_offers);
            num_terms += worker_terms;
        }
        Ok((offers, num_terms))
    })?;
    offers.sort_unstable_by_key(|&(page, position, _)| (page, position));
    let num_offers = offers.len();
    let mut offers_by_page: HashMap<usize, &[(usize, u32, String)]> = HashMap::new();
    for page_offers in offers.chunk_by(|a, b| a.0 == b.0) {
        offers_by_page.insert(page_offers[0].0, page_offers);
    }
    eprintln!(
        "{} documents, {:.1} terms each, {num_offers} offers to {} of {} pages, in {:.1}s",
        documents.len(),
        num_terms as f64 / documents.len() as f64,
        offers_by_page.len(),
        pages.len(),
        start.elapsed().as_secs_f64()
    );

    let next = AtomicUsize::new(0);
    let (merged, skipped) = (AtomicUsize::new(0), AtomicUsize::new(0));
    let built: Mutex<BTreeMap<usize, BuiltPage>> = Mutex::new(BTreeMap::new());
    std::thread::scope(|scope| -> anyhow::Result<()> {
        let workers: Vec<_> = (0..threads)
            .map(|_| {
                scope.spawn(|| -> anyhow::Result<()> {
                    let mut scorer = Scorer::default();
                    loop {
                        let slot = next.fetch_add(1, Ordering::Relaxed);
                        let Some(&page) = pages.get(slot) else {
                            break;
                        };
                        let page_offers = offers_by_page.get(&page).copied().unwrap_or(&[]);
                        // Every head-term offer left reaches the threshold.
                        let unverified = thresholds_by_page
                            .get(&page)
                            .map_or(&[][..], Vec::as_slice)
                            .iter()
                            .filter(|(term, _)| {
                                let reaching = page_offers
                                    .iter()
                                    .filter(|(_, _, offered)| offered == term)
                                    .count();
                                reaching < verify_depth
                            })
                            .map(|(term, _)| (*term).to_owned())
                            .collect();
                        let mut stored = Vec::new();
                        let mut bytes = empty_page(page_size)?;
                        let batch_of = |position: u32| {
                            if batch == 0 {
                                0
                            } else {
                                position as usize / batch
                            }
                        };
                        let mut stored_scores: Vec<f32> = Vec::new();
                        let mut stored_serialised: Vec<String> = Vec::new();
                        for chunk in page_offers.chunk_by(|a, b| batch_of(a.1) == batch_of(b.1)) {
                            let incoming: Vec<Document> = chunk
                                .iter()
                                .map(|(_, position, term)| {
                                    with_term(&documents[*position as usize], term)
                                })
                                .collect();
                            if leaves_page(
                                page_size,
                                &stored,
                                &stored_scores,
                                &stored_serialised,
                                &incoming,
                                &mut scorer,
                            )? {
                                skipped.fetch_add(1, Ordering::Relaxed);
                                continue;
                            }
                            merged.fetch_add(1, Ordering::Relaxed);
                            (stored, bytes) = merge_page(page_size, &stored, &incoming)?;
                            stored_scores = stored
                                .iter()
                                .map(|document| scorer.score(document_term(document), document))
                                .collect();
                            stored_serialised = serialise_page(&stored)?;
                        }
                        built.lock().expect("A build worker panicked").insert(
                            page,
                            BuiltPage {
                                bytes,
                                stored: stored.len(),
                                unverified,
                            },
                        );
                    }
                    Ok(())
                })
            })
            .collect();
        for worker in workers {
            worker.join().expect("A build worker panicked")?;
        }
        Ok(())
    })?;
    let built = built.into_inner().expect("A build worker panicked");

    fs::create_dir_all(output_dir)?;
    let mut writer = BufWriter::new(File::create(output_dir.join("pages.tinysearch"))?);
    writer.write_all(&header)?;
    for page in built.values() {
        writer.write_all(&page.bytes)?;
    }
    writer.flush()?;
    let stored: usize = built.values().map(|page| page.stored).sum();
    let unverified: BTreeMap<usize, &Vec<String>> = built
        .iter()
        .filter(|(_, page)| !page.unverified.is_empty())
        .map(|(number, page)| (*number, &page.unverified))
        .collect();
    let manifest = serde_json::json!({
        "pages": pages,
        "missing": [],
        "unverified": unverified,
        "documents": documents.len(),
        "offers": num_offers,
        "stored": stored,
    });
    fs::write(output_dir.join("pages.json"), manifest.to_string())?;
    eprintln!(
        "Merged {} batches and skipped {} that could not change their page",
        merged.into_inner(),
        skipped.into_inner()
    );
    eprintln!(
        "Built {} pages holding {stored} documents ({:.1} each, of {:.1} offered), {} unverified, in {:.1}s",
        pages.len(),
        stored as f64 / pages.len() as f64,
        num_offers as f64 / pages.len() as f64,
        unverified.len(),
        start.elapsed().as_secs_f64()
    );
    Ok(())
}

fn bench(index: &Path, num_pages: usize) -> anyhow::Result<()> {
    let file = File::open(index)?;
    let (_, metadata) = read_metadata(&file)?;
    let page_size = metadata.page_size();
    let mut bytes = vec![0; num_pages * page_size];
    file.read_exact_at(&mut bytes, METADATA_BYTES as u64)?;
    let pages: Vec<&[u8]> = bytes.chunks_exact(page_size).collect();

    let start = Instant::now();
    let mut raw = Vec::new();
    for page in &pages {
        let mut decoder = zstd::stream::Decoder::new(*page)?;
        let mut out = Vec::new();
        let _ = std::io::Read::read_to_end(&mut decoder, &mut out);
        raw.push(out);
    }
    let decompress = start.elapsed();
    let start = Instant::now();
    let mut documents = Vec::new();
    for page in &pages {
        documents.extend(decode_index_page::<Document>(page).unwrap_or_default());
    }
    let decode = start.elapsed();
    let start = Instant::now();
    let mut lowered = 0;
    for document in &documents {
        lowered += prepare_url_for_tokenizing(document.url()).len()
            + document.title().to_lowercase().len()
            + document.extract().to_lowercase().len();
    }
    let lowercase = start.elapsed();
    let start = Instant::now();
    let mut count = 0usize;
    for document in &documents {
        for_each_term(
            document.url(),
            document.title(),
            document.extract(),
            |term| {
                count += key_page_index(term, 102_400_000) & 1;
            },
        );
    }
    let terms = start.elapsed();
    let start = Instant::now();
    let mut bound = 0.0;
    for document in &documents {
        bound += heuristic_score_bound(document);
    }
    let bounds = start.elapsed();
    let per_page = |d: std::time::Duration| d.as_secs_f64() * 1e6 / num_pages as f64;
    eprintln!(
        "{} documents. Per page: decompress {:.0} us, decompress+decode {:.0} us, lowercase {:.0} us, terms+hash {:.0} us, bound {:.0} us ({lowered} {count} {bound})",
        documents.len(),
        per_page(decompress),
        per_page(decode),
        per_page(lowercase),
        per_page(terms),
        per_page(bounds)
    );
    Ok(())
}

#[derive(Serialize)]
struct SampledDocument<'a> {
    url: &'a str,
    title: &'a str,
    extract: &'a str,
    /// The chosen terms, best first, with their IDF and field weight
    terms: Vec<(String, f32, f32)>,
    /// How many candidate terms the document has, stop words left out
    candidates: usize,
}

fn sample_terms(
    index: &Path,
    idf: &Path,
    num_pages: usize,
    num_terms: usize,
) -> anyhow::Result<()> {
    let idf = TermIdf::load(idf)?;
    let file = File::open(index)?;
    let (_, metadata) = read_metadata(&file)?;
    let page_size = metadata.page_size();
    let stride = metadata.num_pages() / num_pages;
    let mut seen = HashSet::new();
    let mut out = BufWriter::new(std::io::stdout().lock());
    let mut page = vec![0; page_size];
    for sample in 0..num_pages {
        // Offset within the stride, so the sample doesn't fall on pages of one residue
        let page_index = sample * stride + (sample * 7919) % stride;
        file.read_exact_at(&mut page, (METADATA_BYTES + page_index * page_size) as u64)?;
        for document in decode_index_page::<Document>(&page).unwrap_or_default() {
            if seen.insert(document.url().to_owned()) {
                write_document_terms(&mut out, &as_crawled(&document), &idf, num_terms)?;
            }
        }
    }
    Ok(())
}

fn document_terms(docs: &Path, idf: &Path, num_terms: usize) -> anyhow::Result<()> {
    let idf = TermIdf::load(idf)?;
    let urls: HashSet<String> = std::io::stdin().lines().collect::<Result<_, _>>()?;
    let mut out = BufWriter::new(std::io::stdout().lock());
    let mut seen = HashSet::new();
    for line in BufReader::new(File::open(docs)?).lines() {
        let document: Document = serde_json::from_str(&line?)?;
        if urls.contains(document.url()) && seen.insert(document.url().to_owned()) {
            write_document_terms(&mut out, &as_crawled(&document), &idf, num_terms)?;
        }
    }
    Ok(())
}

fn write_document_terms(
    out: &mut impl Write,
    document: &Document,
    idf: &TermIdf,
    num_terms: usize,
) -> anyhow::Result<()> {
    let (url, title, extract) = (document.url(), document.title(), document.extract());
    let mut scored: Vec<(String, f32, f32)> = candidate_terms(url, title, extract)
        .into_iter()
        .filter(|(term, _)| !STOPWORDS.contains(term.as_str()))
        .map(|(term, field)| {
            let term_idf = idf.idf(&term);
            (term, term_idf, field.weight())
        })
        .collect();
    let candidates = scored.len();
    scored.sort_unstable_by(
        |(term, idf, weight), (other_term, other_idf, other_weight)| {
            (other_idf * other_weight)
                .total_cmp(&(idf * weight))
                .then_with(|| other_term.cmp(term))
        },
    );
    scored.truncate(num_terms);
    let sampled = SampledDocument {
        url,
        title,
        extract,
        terms: scored,
        candidates,
    };
    serde_json::to_writer(&mut *out, &sampled)?;
    writeln!(out)?;
    Ok(())
}

/// Counts the documents whose terms `for_each_term` gets wrong, against `candidate_terms`.
fn check_terms(docs: &Path) -> anyhow::Result<()> {
    let (mut checked, mut wrong) = (0, 0);
    for line in BufReader::new(File::open(docs)?).lines() {
        let line = line?;
        let json = line
            .split_once('\t')
            .map_or(line.as_str(), |(_, json)| json);
        let document: Document = serde_json::from_str(json)?;
        let expected: HashSet<String> =
            candidate_terms(document.url(), document.title(), document.extract())
                .into_keys()
                .collect();
        let mut found = HashSet::new();
        for_each_term(
            document.url(),
            document.title(),
            document.extract(),
            |term| {
                found.insert(term.to_owned());
            },
        );
        checked += 1;
        if found != expected {
            wrong += 1;
            if wrong <= 5 {
                eprintln!(
                    "{}: {:?}",
                    document.url(),
                    found.symmetric_difference(&expected)
                );
            }
        }
    }
    eprintln!("{wrong} of {checked} documents differ");
    Ok(())
}

fn main() -> anyhow::Result<()> {
    match Cli::parse().command {
        Command::Scan {
            index,
            pages,
            idf,
            output_dir,
            threads,
            limit_pages,
            sample_one_in,
            head_offers,
            num_documents,
            keep_per_head_term,
        } => scan(
            &index,
            &pages,
            &idf,
            &output_dir,
            threads,
            limit_pages,
            sample_one_in,
            ScanSettings {
                head_offers,
                num_documents,
                keep_per_head_term,
            },
        ),
        Command::CheckTerms { docs } => check_terms(&docs),
        Command::TermFeatures => {
            let mut out = BufWriter::new(std::io::stdout().lock());
            for line in std::io::stdin().lines() {
                writeln!(out, "{}", term_features(&line?).join("\t"))?;
            }
            Ok(())
        }
        Command::SampleTerms {
            index,
            idf,
            pages,
            num_terms,
        } => sample_terms(&index, &idf, pages, num_terms),
        Command::DocumentTerms {
            docs,
            idf,
            num_terms,
        } => document_terms(&docs, &idf, num_terms),
        Command::Bench { index, pages } => bench(&index, pages),
        Command::Build {
            scan_dir,
            pages,
            index,
            output_dir,
            arm,
            idf,
            query_model,
            term_model,
            seed,
            batch,
            threads,
            verify_depth,
        } => {
            let arm = Arm::parse(
                &arm,
                idf.as_deref(),
                query_model.as_deref(),
                term_model.as_deref(),
            )?;
            build(
                &scan_dir,
                &pages,
                &index,
                &output_dir,
                &arm,
                seed,
                batch,
                threads,
                verify_depth,
            )
        }
    }
}
