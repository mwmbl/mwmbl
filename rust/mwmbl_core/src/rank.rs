use std::{
    cmp::{Reverse, max},
    collections::{HashMap, HashSet},
    convert::Infallible,
};

use anyhow::bail;
use regex::{Regex, RegexBuilder};
use reqwest::Url;

use crate::{
    constants::{
        DOMAIN_SCORE_SMOOTHING, MATCH_EXPONENT, MATCH_SCORE_THRESHOLD, SCORE_LENGTH_PENALTY,
    },
    hn_top_domains_filtered::{DOMAIN_MAX_SCORE, DOMAIN_MIN_SCORE, DOMAINS},
    indexer::{Document, DocumentState},
    term_matcher::TermMatcher,
    wiki::get_wiki_score,
};

pub trait Ranker {
    fn order_results<'a>(
        &self,
        terms: &[&str],
        results: &[&'a Document],
        is_complete: bool,
    ) -> Vec<&'a Document>;
}

pub struct HeuristicRanker {
    score_threshold: f32,
}

impl HeuristicRanker {
    #[must_use]
    pub fn new(score_threshold: f32) -> Self {
        Self { score_threshold }
    }
}

impl Ranker for HeuristicRanker {
    fn order_results<'a>(
        &self,
        terms: &[&str],
        results: &[&'a Document],
        is_complete: bool,
    ) -> Vec<&'a Document> {
        if results.is_empty() {
            return Vec::new();
        }
        let matchers = QueryMatchers::new(terms, is_complete);
        let mut results_and_scores: Vec<(f32, &Document)> = results
            .iter()
            .map(|&doc| (score_result(&matchers, doc), doc))
            .collect();
        results_and_scores.sort_by_key(|v| Reverse(ordered_float::OrderedFloat(v.0)));
        results_and_scores
            .into_iter()
            .filter_map(|(score, doc)| (score > self.score_threshold).then_some(doc))
            .collect()
    }
}

#[allow(clippy::cast_precision_loss)]
fn score_result(matchers: &QueryMatchers, result: &Document) -> f32 {
    let Ok(features) = features_in(matchers, result, Scorer::Heuristic) else {
        eprintln!("Cannot score result");
        return 0.0;
    };

    let length_penalty = (-SCORE_LENGTH_PENALTY * result.url().chars().count() as f32).exp();
    let match_score = 4.0 * features.title.match_score
        + features.extract.match_score
        + 2.0 * features.domain.match_score
        + 2.0 * features.domain_tokenized.match_score
        + features.path.match_score;

    // Documents a person or an external source deliberately attached to a query are exempt
    // from the majority-terms rule: they are here because someone said they belong here, not
    // because they matched. That exemption was written as "state is not None" when every
    // state meant exactly that (FROM_USER, FROM_GOOGLE, FROM_WIKI). The negative states are
    // later bookkeeping - SYNCED_WITH_MAIN_INDEX marks a crawler's local mirror of the main
    // index - and nobody curated those, so they get the rule like anything else.
    let is_curated = result.state().is_some_and(|s| {
        !matches!(
            s,
            DocumentState::DELETED | DocumentState::SyncedWithMainIndex
        )
    });
    // Not `features.match_terms`, which counts the query and the whole text too: Python's
    // heuristic counts only these fields.
    let match_terms = [
        &features.title,
        &features.extract,
        &features.domain,
        &features.domain_tokenized,
        &features.path,
    ]
    .iter()
    .map(|field| field.match_terms)
    .fold(0.0, f32::max);
    if match_terms <= (features.num_terms / 2.0) && !is_curated {
        return 0.0;
    }

    if match_score > MATCH_SCORE_THRESHOLD {
        return match_score * length_penalty * (features.domain_score + DOMAIN_SCORE_SMOOTHING)
            / 10.0;
    }

    0.0
}

#[derive(Debug, Default, Clone, Copy, PartialEq)]
pub struct MatchFeatures {
    last_match_char: f32,
    match_length: f32,
    total_possible_match_length: f32,
    match_score: f32,
    match_terms: f32,
    match_term_proportion: f32,
}

#[derive(Debug, Default, Clone, Copy, PartialEq)]
pub struct Features {
    title: MatchFeatures,
    extract: MatchFeatures,
    domain: MatchFeatures,
    domain_tokenized: MatchFeatures,
    path: MatchFeatures,
    query: MatchFeatures,
    whole: MatchFeatures,
    num_terms: f32,
    num_chars: f32,
    domain_score: f32,
    path_length: f32,
    domain_length: f32,
    wiki_score: f32,
    item_score: f32,
    match_terms: f32,
}

/// The term matchers for one query: built once, then used to score every document.
pub struct QueryMatchers {
    text: TermMatcher,
    url: TermMatcher,
}

impl QueryMatchers {
    #[must_use]
    pub fn new(terms: &[&str], is_complete: bool) -> Self {
        Self {
            text: TermMatcher::new(terms, is_complete, false),
            url: TermMatcher::new(terms, is_complete, true),
        }
    }
}

pub fn get_features(terms: &[&str], doc: &Document, is_complete: bool) -> anyhow::Result<Features> {
    get_features_with(&QueryMatchers::new(terms, is_complete), doc)
}

/// The same features as [`get_features_regex`], without compiling a regex per document.
pub fn get_features_with(matchers: &QueryMatchers, doc: &Document) -> anyhow::Result<Features> {
    features_in(matchers, doc, Scorer::Ltr)
}

/// Whose features: the LTR features split a URL with the `url` crate and count bytes, as
/// `mwmbl_rank`'s pipeline does, and the heuristic splits it as Python's `urlparse` does and
/// counts characters, as Python's heuristic does.
#[derive(Clone, Copy)]
enum Scorer {
    Ltr,
    Heuristic,
}

fn features_in(
    matchers: &QueryMatchers,
    doc: &Document,
    scorer: Scorer,
) -> anyhow::Result<Features> {
    let terms = matchers.text.terms();
    let (url_path, domain, url_query) = parse_url(terms, doc, scorer)?;
    let features = assemble_features(
        terms,
        doc,
        &url_path,
        &domain,
        &url_query,
        |text| match_features_in(&matchers.text, text, scorer),
        |text| match_features_in(&matchers.url, text, scorer),
    )?;
    Ok(features)
}

/// The path, domain and query of a document's URL, or an error if it can't be scored.
fn parse_url(
    terms: &[impl AsRef<str>],
    doc: &Document,
    scorer: Scorer,
) -> anyhow::Result<(String, String, String)> {
    if terms.is_empty() {
        bail!("terms must containt at least 1 element");
    }
    if matches!(scorer, Scorer::Heuristic) {
        return Ok(split_url(doc.url()));
    }
    let parsed_url = Url::parse(doc.url())?;
    let Some(domain) = parsed_url.domain() else {
        bail!("Url must have a domain");
    };
    Ok((
        parsed_url.path().to_owned(),
        domain.to_owned(),
        parsed_url.query().unwrap_or("").to_owned(),
    ))
}

/// The schemes whose URLs Python's `urlparse` splits params off the path of.
const USES_PARAMS: [&str; 16] = [
    "", "ftp", "hdl", "prospero", "http", "imap", "https", "shttp", "rtsp", "rtsps", "rtspu",
    "sip", "sips", "mms", "sftp", "tel",
];

/// The path, netloc and query of `url` as Python's `urlparse` splits it, which the heuristic
/// scores were written against: the host as written, with any port and user info, and the
/// path as written, without its params. A URL that doesn't parse is all path.
fn split_url(url: &str) -> (String, String, String) {
    let cleaned: String = url
        .trim_start_matches(|c: char| c <= ' ')
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect();
    let mut rest = cleaned.as_str();
    let mut scheme = String::new();
    if let Some((prefix, after)) = rest.split_once(':')
        && prefix.starts_with(|c: char| c.is_ascii_alphabetic())
        && prefix
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.'))
    {
        scheme = prefix.to_ascii_lowercase();
        rest = after;
    }
    let mut netloc = "";
    if let Some(after) = rest.strip_prefix("//") {
        let end = after.find(['/', '?', '#']).unwrap_or(after.len());
        // `end` is the position of an ASCII character or the end, so the split always holds.
        (netloc, rest) = after.split_at_checked(end).unwrap_or((after, ""));
    }
    let rest = rest.split_once('#').map_or(rest, |(before, _)| before);
    let (path, query) = rest.split_once('?').unwrap_or((rest, ""));
    let path = if USES_PARAMS.contains(&scheme.as_str()) {
        without_params(path)
    } else {
        path
    };
    (path.to_owned(), netloc.to_owned(), query.to_owned())
}

/// `path` without the params of its last segment, from its first `;`.
fn without_params(path: &str) -> &str {
    let segment_start = path.rfind('/').unwrap_or(0);
    let params_start = path
        .get(segment_start..)
        .and_then(|segment| segment.find(';'))
        .map(|offset| segment_start + offset);
    params_start.and_then(|end| path.get(..end)).unwrap_or(path)
}

#[allow(clippy::cast_precision_loss, clippy::cast_possible_truncation)]
pub fn get_features_regex(
    terms: &[&str],
    doc: &Document,
    re_text: &Regex,
    re_url: &Regex,
) -> anyhow::Result<Features> {
    let (url_path, domain, url_query) = parse_url(terms, doc, Scorer::Ltr)?;
    Ok(get_features_regex_unchecked(
        terms, doc, &url_path, &domain, &url_query, re_text, re_url,
    ))
}

#[allow(clippy::cast_precision_loss, clippy::cast_possible_truncation)]
#[must_use]
pub fn get_features_regex_unchecked(
    terms: &[&str],
    doc: &Document,
    url_path: &str,
    url_domain: &str,
    url_query: &str,
    re_text: &Regex,
    re_url: &Regex,
) -> Features {
    let Ok::<_, Infallible>(features) = assemble_features(
        terms,
        doc,
        url_path,
        url_domain,
        url_query,
        |text| Ok(get_match_features_regex(terms, text, re_text)),
        |text| Ok(get_match_features_regex(terms, text, re_url)),
    );
    features
}

/// Builds the features from match features for the text (no word boundaries) and URL parts.
#[allow(clippy::cast_precision_loss, clippy::cast_possible_truncation)]
fn assemble_features<E>(
    terms: &[impl AsRef<str>],
    doc: &Document,
    url_path: &str,
    url_domain: &str,
    url_query: &str,
    text_features: impl Fn(&str) -> Result<MatchFeatures, E>,
    url_features: impl Fn(&str) -> Result<MatchFeatures, E>,
) -> Result<Features, E> {
    let whole = doc.title().to_owned()
        + " "
        + doc.extract()
        + " "
        + url_domain
        + " "
        + url_path
        + " "
        + url_query;

    let title = text_features(doc.title())?;
    let extract = text_features(doc.extract())?;
    let domain = url_features(url_domain)?;
    let domain_tokenized = text_features(url_domain)?;
    let path = url_features(url_path)?;
    let query = text_features(url_query)?;
    let whole = text_features(&whole)?;

    let match_terms = max(
        ordered_float::OrderedFloat(title.match_terms),
        ordered_float::OrderedFloat(extract.match_terms),
    );
    let match_terms = max(match_terms, ordered_float::OrderedFloat(domain.match_terms));
    let match_terms = max(
        match_terms,
        ordered_float::OrderedFloat(domain_tokenized.match_terms),
    );
    let match_terms = max(match_terms, ordered_float::OrderedFloat(path.match_terms));
    let match_terms = max(match_terms, ordered_float::OrderedFloat(query.match_terms));
    let match_terms = max(match_terms, ordered_float::OrderedFloat(whole.match_terms));

    Ok(Features {
        title,
        extract,
        domain,
        domain_tokenized,
        path,
        query,
        whole,
        num_terms: terms.len() as f32,
        num_chars: terms.iter().map(|v| v.as_ref().len() as f32).sum::<f32>() + terms.len() as f32
            - 1.0,
        domain_score: get_domain_score(url_domain),
        path_length: url_path.len() as f32,
        domain_length: url_domain.len() as f32,
        wiki_score: get_wiki_score(doc.url()) as f32,
        item_score: doc.score().unwrap_or(0.0),
        match_terms: *match_terms,
    })
}

#[allow(clippy::cast_precision_loss, clippy::cast_possible_truncation)]
pub fn get_domain_score(domain: &str) -> f32 {
    let Some(score) = DOMAINS.get(domain) else {
        return 0.0;
    };
    (*score as f32 - *DOMAIN_MIN_SCORE as f32)
        / (*DOMAIN_MAX_SCORE as f32 - *DOMAIN_MIN_SCORE as f32)
}

#[allow(clippy::cast_precision_loss, clippy::cast_possible_truncation)]
pub fn get_match_features(
    terms: &[&str],
    result_string: &str,
    is_complete: bool,
    is_url: bool,
) -> anyhow::Result<MatchFeatures> {
    let Ok(query_regex) = get_query_regex(terms, is_complete, is_url) else {
        bail!("cannot build regex");
    };
    Ok(get_match_features_regex(terms, result_string, &query_regex))
}

#[allow(clippy::cast_precision_loss, clippy::cast_possible_truncation)]
#[must_use]
pub fn get_match_features_regex(
    terms: &[&str],
    result_string: &str,
    query_regex: &Regex,
) -> MatchFeatures {
    let matches = query_regex.find_iter(result_string);

    let mut last_match_char: f32 = 1.0;
    let mut seen_matches = HashSet::new();
    let mut match_length: f32 = 0.0;
    let mut match_counts: HashMap<String, i32> = HashMap::new();
    for match_value in matches {
        let value = match_value.clone().as_str().to_lowercase();
        match match_counts.entry(value.clone()) {
            std::collections::hash_map::Entry::Occupied(mut occupied_entry) => {
                occupied_entry.insert(occupied_entry.get() + 1)
            }
            std::collections::hash_map::Entry::Vacant(vacant_entry) => *vacant_entry.insert(1),
        };
        if !seen_matches.contains(&value) {
            last_match_char = match_value.end() as f32;
            seen_matches.insert(value.clone());
            match_length += value.len() as f32;
        }
    }

    let term_lengths = terms.iter().map(|term| term.len());
    match_features(
        term_lengths,
        last_match_char,
        match_length,
        seen_matches.len(),
    )
}

/// The same match features as [`get_match_features_regex`], without compiling a regex.
pub fn get_match_features_with(
    matcher: &TermMatcher,
    result_string: &str,
) -> Result<MatchFeatures, regex::Error> {
    match_features_in(matcher, result_string, Scorer::Ltr)
}

#[allow(clippy::cast_precision_loss)]
fn match_features_in(
    matcher: &TermMatcher,
    result_string: &str,
    scorer: Scorer,
) -> Result<MatchFeatures, regex::Error> {
    let length = |text: &str| match scorer {
        Scorer::Ltr => text.len(),
        Scorer::Heuristic => text.chars().count(),
    };
    let mut last_match_char: f32 = 1.0;
    let mut match_length: f32 = 0.0;
    let mut seen_term_ids: Vec<usize> = Vec::new();
    matcher.for_each_match(result_string, |found| {
        if !seen_term_ids.contains(&found.term_id) {
            seen_term_ids.push(found.term_id);
            // `end` is where the matcher found a match in `result_string`, so it is a
            // character boundary and the prefix is always there.
            let before_end = result_string.get(..found.end).unwrap_or_default();
            last_match_char = length(before_end) as f32;
            match_length += match scorer {
                Scorer::Ltr => found.len,
                Scorer::Heuristic => found.chars,
            } as f32;
        }
    })?;
    let term_lengths = matcher.terms().iter().map(|term| length(term));
    Ok(match_features(
        term_lengths,
        last_match_char,
        match_length,
        seen_term_ids.len(),
    ))
}

#[allow(clippy::cast_precision_loss)]
fn match_features(
    term_lengths: impl ExactSizeIterator<Item = usize>,
    last_match_char: f32,
    match_length: f32,
    num_distinct_matches: usize,
) -> MatchFeatures {
    let num_terms = term_lengths.len();
    let total_possible_match_length = term_lengths.map(|len| len as f32).sum();
    let match_score =
        MATCH_EXPONENT.powf(match_length - total_possible_match_length) / last_match_char;
    let match_terms = num_distinct_matches as f32;
    let match_term_proportion = match_terms / num_terms as f32;
    MatchFeatures {
        last_match_char,
        match_length,
        total_possible_match_length,
        match_score,
        match_terms,
        match_term_proportion,
    }
}

pub fn get_query_regex(
    terms: &[&str],
    is_complete: bool,
    use_word_boundaries: bool,
) -> Result<Regex, regex::Error> {
    if terms.is_empty() {
        return Regex::new("");
    }

    let word_sep = if use_word_boundaries { r"\b" } else { "" };
    let trailing_sep = if is_complete { word_sep } else { "" };
    let term_patterns: Vec<String> = terms
        .iter()
        .map(|term| format!("{word_sep}{}{trailing_sep}", regex::escape(term)))
        .collect();
    RegexBuilder::new(&term_patterns.join("|"))
        .case_insensitive(true)
        .build()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn doc(title: &str, url: &str) -> Document {
        Document::new(
            title.into(),
            url.into(),
            String::new(),
            None,
            None,
            None,
            None,
            None,
            None,
        )
    }

    #[test]
    fn urls_split_as_pythons_urlparse_splits_them() {
        let cases = [
            (
                "https://Example.COM:8080/a;p?q=1#f",
                ("/a", "Example.COM:8080", "q=1"),
            ),
            (
                "https://user@münchen.de/müller",
                ("/müller", "user@münchen.de", ""),
            ),
            ("not a url?x", ("not a url", "", "x")),
            ("mailto:a@b.c", ("a@b.c", "", "")),
        ];
        for (url, (path, netloc, query)) in cases {
            let expected = (path.to_owned(), netloc.to_owned(), query.to_owned());
            assert_eq!(split_url(url), expected, "{url}");
        }
    }

    #[test]
    fn the_ltr_features_still_split_a_url_with_the_url_crate() {
        let ltr = get_features(&["a"], &doc("a", "https://example.com/a;p"), true).unwrap();
        assert_eq!(ltr.path_length, 4.0);
        assert!(get_features(&["a"], &doc("a", "http://192.168.1.1/"), true).is_err());
    }

    #[test]
    fn an_ip_host_or_a_url_that_does_not_parse_is_scored() {
        let matchers = QueryMatchers::new(&["rust"], true);
        for url in ["http://192.168.1.1/", "not a url"] {
            assert!(score_result(&matchers, &doc("rust", url)) > 0.0, "{url}");
        }
    }

    #[test]
    fn match_positions_and_lengths_count_characters() {
        let matchers = QueryMatchers::new(&["müller"], true);
        let title = doc("é müller", "https://a.b/");
        let features = features_in(&matchers, &title, Scorer::Heuristic).unwrap();
        assert_eq!(features.title.last_match_char, 8.0);
        assert_eq!(features.title.match_length, 6.0);
    }

    #[test]
    fn the_majority_rule_counts_the_fields_python_does() {
        // "org" matches in the domain and "data" in the path, but neither field has both.
        let matchers = QueryMatchers::new(&["org", "data"], true);
        assert_eq!(
            score_result(&matchers, &doc("", "https://python.org/data")),
            0.0
        );
    }
}
