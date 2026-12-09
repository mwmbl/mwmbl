//! The terms the index server files a document under: the few that best tell it apart, by
//! IDF times the weight of the field they appear in.
//!
//! Each term a document is filed under costs a page read and write, and crowds other
//! documents off that page, so a document goes under its top ten or so terms rather than
//! every early token. The IDFs come from a [`TermIdf`] table built offline from a dump.

use std::collections::HashMap;
use std::collections::hash_map::Entry;
use std::fs::File;
use std::io::{BufReader, Read};
use std::path::Path;

use anyhow::{Context, bail};
use phf::phf_set;

use crate::index::prepare_url_for_tokenizing;
use crate::tokenizer::{get_bigrams, tokenize};

/// How many terms a document is filed under unless the server is told otherwise.
pub const DEFAULT_NUM_TERMS: usize = 10;

/// Words never chosen on their own, though they can be part of a bigram. The same as
/// `STOPWORDS` in `mwmbl/indexer/index.py`, less the capitals no token has.
pub static STOPWORDS: phf::Set<&'static str> = phf_set! {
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

/// IDFs are stored in steps of 1/1024, so a `u16` reaches 64. Even over all 790M documents
/// the largest IDF, ln(790M), is about 20.5.
const IDF_STEPS_PER_UNIT: f32 = 1024.0;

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
    #[must_use]
    pub fn weight(self) -> f32 {
        match self {
            Field::Extract => 1.0,
            Field::Url => 2.0,
            Field::Title => 3.0,
        }
    }
}

/// A 64-bit hash of a term, by which [`TermIdf`] stores it: FNV-1a, finished with
/// `MurmurHash3`'s mixer so every bit depends on every byte.
///
/// It is written out rather than taken from `std`, whose hashers may change between
/// toolchains, because a table built by one binary is read by a server built later.
/// Among the 2M terms a table holds at the default cutoff, the chance that any two share a
/// hash is about n²/2⁶⁵, or 1 in 10 million.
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

/// The inverse document frequencies of common unigrams and bigrams, by [`term_hash`], and
/// one IDF for every term the table leaves out.
///
/// The table keeps only the terms in at least some minimum number of the documents it was
/// built from. Every other term gets the IDF of that cutoff, as the rarest kind, which is
/// right for selection: the rare terms are the ones to pick.
#[derive(Debug, PartialEq)]
pub struct TermIdf {
    hashes: Vec<u64>,
    idfs: Vec<u16>,
    default_idf: u16,
}

impl TermIdf {
    /// A table of the `(term hash, IDF)` pairs given, in any order, with `default_idf` for
    /// every other term. IDFs are rounded to the nearest 1/1024.
    ///
    /// Two terms that share a hash keep the lower IDF, that of the more common one: filing
    /// the rarer under it costs a little selection quality, while the other way round would
    /// pick a common term as if it were rare.
    ///
    /// # Errors
    ///
    /// Fails if an IDF is negative, not finite, or 64 or more.
    pub fn new(mut entries: Vec<(u64, f32)>, default_idf: f32) -> anyhow::Result<TermIdf> {
        entries.sort_unstable_by(|(hash, idf), (other_hash, other_idf)| {
            hash.cmp(other_hash).then(idf.total_cmp(other_idf))
        });
        entries.dedup_by_key(|(hash, _)| *hash);
        let idfs = entries
            .iter()
            .map(|(_, idf)| quantise(*idf))
            .collect::<anyhow::Result<_>>()?;
        Ok(TermIdf {
            hashes: entries.into_iter().map(|(hash, _)| hash).collect(),
            idfs,
            default_idf: quantise(default_idf)?,
        })
    }

    /// The IDF of `term`, or the table's default if the table doesn't have it.
    #[must_use]
    pub fn idf(&self, term: &str) -> f32 {
        let quantised = self
            .hashes
            .binary_search(&term_hash(term))
            .ok()
            .and_then(|position| self.idfs.get(position))
            .unwrap_or(&self.default_idf);
        f32::from(*quantised) / IDF_STEPS_PER_UNIT
    }

    /// How many terms the table holds.
    #[must_use]
    pub fn len(&self) -> usize {
        self.hashes.len()
    }

    /// Whether the table holds no terms, so every term gets the default IDF.
    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.hashes.is_empty()
    }
}

fn quantise(idf: f32) -> anyhow::Result<u16> {
    if idf.is_nan() || idf < 0.0 {
        bail!("The IDF {idf} is negative or not a number");
    }
    let steps = (idf * IDF_STEPS_PER_UNIT).round();
    if steps > f32::from(u16::MAX) {
        bail!("The IDF {idf} is too large for the table");
    }
    #[allow(
        clippy::cast_possible_truncation,
        clippy::cast_sign_loss,
        reason = "the range was checked just above"
    )]
    Ok(steps as u16)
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
    for (field, tokens) in fields {
        let bigrams = get_bigrams(tokens.len(), &tokens);
        for term in tokens.into_iter().chain(bigrams) {
            match best_fields.entry(term) {
                Entry::Occupied(mut best) => {
                    if field > *best.get() {
                        best.insert(field);
                    }
                }
                Entry::Vacant(best) => {
                    best.insert(field);
                }
            }
        }
    }
    best_fields
}

/// The `num_terms` candidate terms with the highest IDF times field weight, best first.
/// A stop word is never chosen on its own. Ties go to the term that sorts last, as in
/// `terms_tfidf` in the simulator the selection was evaluated with.
#[must_use]
pub fn top_terms(
    url: &str,
    title: &str,
    extract: &str,
    idf: &TermIdf,
    num_terms: usize,
) -> Vec<String> {
    let mut scored: Vec<(f32, String)> = candidate_terms(url, title, extract)
        .into_iter()
        .filter(|(term, _)| !STOPWORDS.contains(term.as_str()))
        .map(|(term, field)| (idf.idf(&term) * field.weight(), term))
        .collect();
    scored.sort_unstable_by(|(score, term), (other_score, other_term)| {
        other_score
            .total_cmp(score)
            .then_with(|| other_term.cmp(term))
    });
    scored
        .into_iter()
        .take(num_terms)
        .map(|(_, term)| term)
        .collect()
}

const MAGIC: &[u8; 8] = b"mwmblidf";
const FORMAT_VERSION: u32 = 1;
/// The magic, the version, the default IDF, two bytes of padding and the number of terms.
const HEADER_SIZE: usize = 24;
/// A hash and its IDF.
const ENTRY_SIZE: usize = 10;

/// What a table's header says.
struct Header {
    default_idf: u16,
    num_terms: usize,
    body_size: usize,
}

impl TermIdf {
    /// The table in the file at `path`, as [`TermIdf::to_bytes`] wrote it. The header is
    /// checked against the file's length before the rest is read, so a path to some other
    /// large file fails at once.
    ///
    /// # Errors
    ///
    /// Fails if the file can't be read or doesn't hold a table.
    pub fn load(path: &Path) -> anyhow::Result<TermIdf> {
        let context = || format!("Could not load the IDF table {}", path.display());
        let mut file = File::open(path).with_context(context)?;
        let mut header = [0; HEADER_SIZE];
        file.read_exact(&mut header).with_context(context)?;
        let file_size = file.metadata().with_context(context)?.len();
        let header = parse_header(&header).with_context(context)?;
        let body_size = header.body_size;
        if usize::try_from(file_size).ok() != HEADER_SIZE.checked_add(body_size) {
            bail!(
                "{} has {file_size} bytes, not the {HEADER_SIZE} + {body_size} its header says",
                path.display()
            );
        }
        read_body(BufReader::new(file), &header).with_context(context)
    }

    /// The table in `bytes`, as [`TermIdf::to_bytes`] wrote it.
    ///
    /// # Errors
    ///
    /// Fails if the magic, version, padding or length is wrong, or the hashes aren't
    /// strictly ascending.
    pub fn from_bytes(bytes: &[u8]) -> anyhow::Result<TermIdf> {
        let Some((header, body)) = bytes.split_at_checked(HEADER_SIZE) else {
            bail!("The table is shorter than its header");
        };
        let header = parse_header(header)?;
        if body.len() != header.body_size {
            bail!(
                "The table has {} bytes for {} terms",
                body.len(),
                header.num_terms
            );
        }
        read_body(body, &header)
    }

    /// The table as a file holds it: a header, the hashes in ascending order, and then the
    /// quantised IDF of each, all little-endian.
    ///
    /// # Errors
    ///
    /// Fails only if the number of terms doesn't fit in a `u64`.
    pub fn to_bytes(&self) -> anyhow::Result<Vec<u8>> {
        let num_terms = u64::try_from(self.hashes.len())
            .context("The table has more terms than a u64 can count")?;
        let mut bytes = Vec::with_capacity(HEADER_SIZE + self.hashes.len() * ENTRY_SIZE);
        bytes.extend_from_slice(MAGIC);
        bytes.extend_from_slice(&FORMAT_VERSION.to_le_bytes());
        bytes.extend_from_slice(&self.default_idf.to_le_bytes());
        bytes.extend_from_slice(&[0, 0]);
        bytes.extend_from_slice(&num_terms.to_le_bytes());
        for hash in &self.hashes {
            bytes.extend_from_slice(&hash.to_le_bytes());
        }
        for idf in &self.idfs {
            bytes.extend_from_slice(&idf.to_le_bytes());
        }
        Ok(bytes)
    }
}

/// The hashes and IDFs that follow `header`, read straight into the table so a loaded table
/// is never held twice.
fn read_body(mut body: impl Read, header: &Header) -> anyhow::Result<TermIdf> {
    let mut hashes = Vec::with_capacity(header.num_terms);
    let mut hash = [0; 8];
    for _ in 0..header.num_terms {
        body.read_exact(&mut hash)
            .context("The table is shorter than its hashes")?;
        hashes.push(u64::from_le_bytes(hash));
    }
    if hashes.windows(2).any(|pair| pair.first() >= pair.last()) {
        bail!("The table's hashes are not strictly ascending");
    }
    let mut idfs = Vec::with_capacity(header.num_terms);
    let mut idf = [0; 2];
    for _ in 0..header.num_terms {
        body.read_exact(&mut idf)
            .context("The table is shorter than its IDFs")?;
        idfs.push(u16::from_le_bytes(idf));
    }
    Ok(TermIdf {
        hashes,
        idfs,
        default_idf: header.default_idf,
    })
}

fn parse_header(header: &[u8]) -> anyhow::Result<Header> {
    let (magic, header) = split_array::<8>(header)?;
    let (version, header) = split_array::<4>(header)?;
    let (default_idf, header) = split_array::<2>(header)?;
    let (padding, header) = split_array::<2>(header)?;
    let (num_terms, _) = split_array::<8>(header)?;
    if magic != *MAGIC {
        bail!("The table doesn't start with {MAGIC:?}");
    }
    let version = u32::from_le_bytes(version);
    if version != FORMAT_VERSION {
        bail!("The table is version {version}, not {FORMAT_VERSION}");
    }
    if padding != [0, 0] {
        bail!("The table's header padding is {padding:?}, not zeros");
    }
    let num_terms = u64::from_le_bytes(num_terms);
    let num_terms = usize::try_from(num_terms)
        .with_context(|| format!("The table claims {num_terms} terms"))?;
    let Some(body_size) = num_terms.checked_mul(ENTRY_SIZE) else {
        bail!("The table claims {num_terms} terms, too many to hold");
    };
    Ok(Header {
        default_idf: u16::from_le_bytes(default_idf),
        num_terms,
        body_size,
    })
}

fn split_array<const N: usize>(bytes: &[u8]) -> anyhow::Result<([u8; N], &[u8])> {
    let Some((array, rest)) = bytes.split_first_chunk::<N>() else {
        bail!("The table's header is too short");
    };
    Ok((*array, rest))
}
