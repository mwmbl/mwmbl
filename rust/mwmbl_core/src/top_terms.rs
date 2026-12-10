//! The terms the index server files a document under: the ten with the best IDF times the
//! weight of the field they appear in, among those a learned filter doesn't drop as junk, and
//! the best term of its URL.
//!
//! Each term a document is filed under costs a page read and write, and crowds other
//! documents off that page, so a document goes under a few terms that tell it apart rather
//! than every early token.

use std::collections::HashMap;
use std::fs::{self, File};
use std::io::{BufReader, Read};
use std::path::Path;
use std::sync::LazyLock;

use anyhow::{Context, bail};
use phf::phf_set;
use serde::Deserialize;

use crate::index::prepare_url_for_tokenizing;
use crate::tokenizer::{get_bigrams, tokenize};

/// How many terms a document is filed under.
const NUM_TERMS: usize = 10;

/// Bounds the work on huge URLs; titles and extracts are capped at 65 and 155 chars upstream.
const MAX_TOKENS_PER_FIELD: usize = 100;

/// The probability the term model must give a term for a document to be filed under it.
const MIN_TERM_PROBABILITY: f32 = 0.2;

/// The default IDF that starts a table file.
const DEFAULT_IDF_SIZE: usize = size_of::<f32>();
/// A hash and its IDF.
const RECORD_SIZE: usize = size_of::<u64>() + size_of::<f32>();

/// Words that join a URL's host and path parts into terms nobody searches for, such as
/// "www libhunt" or "com johnvh".
const URL_WORDS: [&str; 18] = [
    "www", "com", "org", "net", "http", "https", "html", "htm", "php", "aspx", "asp", "io", "co",
    "uk", "de", "index", "en", "amp",
];

/// Words never chosen alone as a term, and a feature of the term model, which was trained with
/// this list. The same as `STOPWORDS` in `mwmbl/indexer/index.py`, lowercased.
static STOPWORDS: phf::Set<&'static str> = phf_set! {
    "0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "a", "about", "above", "across", "after",
    "again", "against", "all", "almost", "alone", "along", "already", "also", "although",
    "always", "am", "among", "an", "and", "another", "any", "anyone", "anything", "anywhere",
    "are", "aren't", "around", "as", "at", "b", "back", "be", "became", "because", "become",
    "becomes", "been", "before", "behind", "being", "below", "between", "both", "but", "by",
    "c", "can", "can't", "cannot", "could", "couldn't", "d", "did", "didn't", "do", "does",
    "doesn't", "doing", "don't", "done", "down", "during", "e", "each", "either", "enough",
    "even", "ever", "every", "everyone", "everything", "everywhere", "f", "few", "find",
    "first", "for", "four", "from", "full", "further", "g", "get", "give", "go", "h", "had",
    "hadn't", "has", "hasn't", "have", "haven't", "having", "he", "he'd", "he'll", "he's",
    "her", "here", "here's", "hers", "herself", "him", "himself", "his", "how", "how's",
    "however", "i", "i'd", "i'll", "i'm", "i've", "if", "in", "interest", "into", "is",
    "isn't", "it", "it's", "its", "itself", "j", "k", "keep", "l", "last", "least", "less",
    "let's", "m", "made", "many", "may", "me", "might", "more", "most", "mostly", "much",
    "must", "mustn't", "my", "myself", "n", "never", "next", "no", "nobody", "noone", "nor",
    "not", "nothing", "now", "nowhere", "o", "of", "off", "often", "on", "once", "one", "only",
    "or", "other", "others", "ought", "our", "ours", "ourselves", "out", "over", "own", "p",
    "part", "per", "perhaps", "put", "q", "r", "rather", "s", "same", "see", "seem", "seemed",
    "seeming", "seems", "several", "shan't", "she", "she'd", "she'll", "she's", "should",
    "shouldn't", "show", "side", "since", "so", "some", "someone", "something", "somewhere",
    "still", "such", "t", "take", "than", "that", "that's", "the", "their", "theirs", "them",
    "themselves", "then", "there", "there's", "therefore", "these", "they", "they'd",
    "they'll", "they're", "they've", "this", "those", "though", "three", "through", "thus",
    "to", "together", "too", "toward", "two", "u", "under", "until", "up", "upon", "us", "v",
    "very", "w", "was", "wasn't", "we", "we'd", "we'll", "we're", "we've", "well", "were",
    "weren't", "what", "what's", "when", "when's", "where", "where's", "whether", "which",
    "while", "who", "who's", "whole", "whom", "whose", "why", "why's", "will", "with",
    "within", "without", "won't", "would", "wouldn't", "x", "y", "yet", "you", "you'd",
    "you'll", "you're", "you've", "your", "yours", "yourself", "yourselves", "z",
};

/// A logistic regression over the shape of a term (its tokens' kinds and lengths), trained
/// to tell the terms people search for from the junk that IDF alone picks. It was trained
/// by `fullidx_term_model.py` in pull request #794.
#[derive(Deserialize)]
struct TermModel {
    bias: f32,
    weights: HashMap<String, f32>,
}

#[allow(
    clippy::expect_used,
    reason = "the model is embedded in the binary, and the tests parse it"
)]
static TERM_MODEL: LazyLock<TermModel> = LazyLock::new(|| {
    serde_json::from_str(include_str!("term_model.json")).expect("term_model.json is a model")
});

/// The field of a document a term appears in. A term in several takes the best, which is
/// the greatest.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum Field {
    Extract,
    Url,
    Title,
}

impl Field {
    /// What a term's IDF is multiplied by when it appears in this field.
    fn weight(self) -> f32 {
        match self {
            Field::Extract => 1.0,
            Field::Url => 2.0,
            Field::Title => 3.0,
        }
    }
}

/// A 64-bit hash of a term, by which [`TermIdf`] stores it: FNV-1a, finished with
/// `MurmurHash3`'s mixer so every bit depends on every byte. It is written out rather than
/// taken from `std`, whose hashers may change between toolchains, because a table built by
/// one binary is read by another.
#[must_use]
pub fn term_hash(term: &str) -> u64 {
    let fnv = term.bytes().fold(0xcbf2_9ce4_8422_2325_u64, |hash, byte| {
        (hash ^ u64::from(byte)).wrapping_mul(0x0000_0100_0000_01b3)
    });
    let mut hash = fnv ^ (fnv >> 33);
    hash = hash.wrapping_mul(0xff51_afd7_ed55_8ccd);
    hash ^= hash >> 33;
    hash = hash.wrapping_mul(0xc4ce_b9fe_1a85_ec53);
    hash ^ (hash >> 33)
}

/// The IDFs of common terms by [`term_hash`], and one IDF for every other term.
#[derive(Debug, PartialEq)]
pub struct TermIdf {
    hashes: Vec<u64>,
    idfs: Vec<f32>,
    default_idf: f32,
}

impl TermIdf {
    /// A table of the `(term hash, IDF)` pairs given, in any order, with `default_idf` for
    /// every other term. The hashes must be distinct.
    #[must_use]
    pub fn new(mut entries: Vec<(u64, f32)>, default_idf: f32) -> TermIdf {
        entries.sort_unstable_by_key(|(hash, _)| *hash);
        let (hashes, idfs) = entries.into_iter().unzip();
        TermIdf {
            hashes,
            idfs,
            default_idf,
        }
    }

    /// The IDF of `term`, or the table's default if the table doesn't have it.
    #[must_use]
    pub fn idf(&self, term: &str) -> f32 {
        self.hashes
            .binary_search(&term_hash(term))
            .ok()
            .and_then(|position| self.idfs.get(position))
            .copied()
            .unwrap_or(self.default_idf)
    }

    /// Writes the table to `path`: the default IDF, then each hash and its IDF in ascending
    /// order of hash, all little-endian.
    ///
    /// # Errors
    ///
    /// Fails if the file can't be written.
    pub fn save(&self, path: &Path) -> anyhow::Result<()> {
        let mut bytes = Vec::with_capacity(DEFAULT_IDF_SIZE + RECORD_SIZE * self.hashes.len());
        bytes.extend_from_slice(&self.default_idf.to_le_bytes());
        for (hash, idf) in self.hashes.iter().zip(&self.idfs) {
            bytes.extend_from_slice(&hash.to_le_bytes());
            bytes.extend_from_slice(&idf.to_le_bytes());
        }
        fs::write(path, bytes)
            .with_context(|| format!("Could not save the IDF table {}", path.display()))
    }

    /// The table [`TermIdf::save`] wrote to `path`.
    ///
    /// # Errors
    ///
    /// Fails if the file can't be read, its length isn't that of a table, or its hashes
    /// aren't strictly ascending.
    pub fn load(path: &Path) -> anyhow::Result<TermIdf> {
        read_table(path).with_context(|| format!("Could not load the IDF table {}", path.display()))
    }
}

/// Reads the table record by record, so it is never held twice.
fn read_table(path: &Path) -> anyhow::Result<TermIdf> {
    let file = File::open(path)?;
    let size = usize::try_from(file.metadata()?.len())?;
    let num_terms = size.saturating_sub(DEFAULT_IDF_SIZE) / RECORD_SIZE;
    if size != DEFAULT_IDF_SIZE + RECORD_SIZE * num_terms {
        bail!("The file has {size} bytes, not {DEFAULT_IDF_SIZE} + {RECORD_SIZE}n");
    }
    let mut reader = BufReader::new(file);
    let default_idf = f32::from_le_bytes(read_array(&mut reader)?);
    let mut hashes = Vec::with_capacity(num_terms);
    let mut idfs = Vec::with_capacity(num_terms);
    for _ in 0..num_terms {
        hashes.push(u64::from_le_bytes(read_array(&mut reader)?));
        idfs.push(f32::from_le_bytes(read_array(&mut reader)?));
    }
    if !hashes.is_sorted_by(|hash, next| hash < next) {
        bail!("The hashes aren't strictly ascending");
    }
    Ok(TermIdf {
        hashes,
        idfs,
        default_idf,
    })
}

fn read_array<const N: usize>(reader: &mut impl Read) -> std::io::Result<[u8; N]> {
    let mut bytes = [0; N];
    reader.read_exact(&mut bytes)?;
    Ok(bytes)
}

/// Each unigram and adjacent bigram of the title, URL and extract, with the best field it
/// appears in.
#[must_use]
pub fn candidate_terms(url: &str, title: &str, extract: &str) -> HashMap<String, Field> {
    let fields = [
        (Field::Title, tokenize(title)),
        (Field::Url, tokenize(&prepare_url_for_tokenizing(url))),
        (Field::Extract, tokenize(extract)),
    ];
    let mut best_fields = HashMap::new();
    for (field, mut tokens) in fields {
        tokens.truncate(MAX_TOKENS_PER_FIELD);
        let bigrams = get_bigrams(tokens.len(), &tokens);
        for term in tokens.into_iter().chain(bigrams) {
            let best = best_fields.entry(term).or_insert(field);
            *best = (*best).max(field);
        }
    }
    best_fields
}

/// The `NUM_TERMS` best candidates by IDF times field weight, then the URL's best term if
/// missing: the eligible term of the URL alone with the highest IDF. Stop words alone and
/// terms the term filter drops are never chosen. Ties go to the term that sorts last.
#[must_use]
pub fn top_terms(url: &str, title: &str, extract: &str, idf: &TermIdf) -> Vec<String> {
    let mut terms: Vec<String> = ranked_terms(candidate_terms(url, title, extract), idf)
        .take(NUM_TERMS)
        .collect();
    // Every copy of a URL shares this term, so crawler agreement can compare copies on one page.
    let url_term = ranked_terms(candidate_terms(url, "", ""), idf).next();
    terms.extend(url_term.filter(|term| !terms.contains(term)));
    terms
}

/// The terms `top_terms` may choose, best IDF times field weight first.
fn ranked_terms(candidates: HashMap<String, Field>, idf: &TermIdf) -> impl Iterator<Item = String> {
    let mut scored: Vec<(f32, String, Field)> = candidates
        .into_iter()
        .filter(|(term, _)| !STOPWORDS.contains(term.as_str()))
        .map(|(term, field)| (idf.idf(&term) * field.weight(), term, field))
        .collect();
    scored.sort_unstable_by(|(score, term, _), (other_score, other_term, _)| {
        other_score
            .total_cmp(score)
            .then_with(|| other_term.cmp(term))
    });
    // Filtering after sorting runs the model only on the terms the caller takes.
    scored
        .into_iter()
        .filter(|(_, term, field)| is_eligible(term, *field))
        .map(|(_, term, _)| term)
}

/// Whether the term filter keeps `term`, found best in `field`: it drops URL terms that hold
/// a URL word, and terms the model gives too low a probability.
fn is_eligible(term: &str, field: Field) -> bool {
    let url_join = field == Field::Url && term.split(' ').any(|token| URL_WORDS.contains(&token));
    !url_join && term_probability(term) >= MIN_TERM_PROBABILITY
}

/// The probability the term model gives that `term` is one people search for.
fn term_probability(term: &str) -> f32 {
    let logit = TERM_MODEL.bias
        + term_features(term)
            .iter()
            .filter_map(|feature| TERM_MODEL.weights.get(feature))
            .sum::<f32>();
    1.0 / (1.0 + (-logit).exp())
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
        let size = if token.len() <= 4 { "<=4" } else { ">4" };
        return format!("digits{size}");
    }
    if token.chars().all(char::is_alphabetic) {
        return "alpha".to_owned();
    }
    if token.chars().all(char::is_alphanumeric) {
        return "alnum".to_owned();
    }
    let has_digit = token.chars().any(|c| c.is_ascii_digit());
    let marks = [
        ('\'', "apostrophe"),
        ('/', "slash"),
        ('.', "dot"),
        ('_', "underscore"),
        ('-', "hyphen"),
    ];
    let Some((_, name)) = marks.into_iter().find(|(mark, _)| token.contains(*mark)) else {
        return "punct".to_owned();
    };
    let digit = if has_digit { "+digit" } else { "" };
    format!("{name}{digit}")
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

#[cfg(test)]
mod tests {
    use super::*;

    /// The expected values are computed in Python straight from `term_model.json`.
    #[test]
    fn the_model_gives_the_trained_probabilities() {
        assert!((term_probability("rust") - 0.584_500_5).abs() < 1e-6);
        assert!((term_probability("basanta |") - 0.012_639_28).abs() < 1e-6);
    }
}
