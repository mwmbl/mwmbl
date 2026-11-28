use std::collections::HashSet;

use itertools::Itertools;
use serde::Serialize;

use crate::indexer::Document;

#[allow(dead_code)]
#[derive(Serialize)]
pub struct Agreement {
    url: String,
    existing_user_id: i32,
    title_similarity: f32,
    extract_similarity: f32,
    extract_empty: bool,
    /// Whether the incoming copy's extract is empty. A copy with an empty extract scores zero
    /// against any other, and a quarter of the agreements replayed from a real crawl had one, so
    /// these need telling apart from copies that disagree
    existing_extract_empty: bool,
    last_crawled_delta: Option<i64>,
    /// Seconds from the stored copy's crawl to the incoming one's: pages change, so a large
    /// gap explains a low similarity that a small one does not. The stored crawl time is the
    /// latest of the copies merged into it, not necessarily that of its text.
    title: String,
    extract: String,
    existing_title: String,
    existing_extract: String,
}

/// Another crawler's copy of a URL, as a page holds it. Its crawl time is left out, since
/// that is the latest of the copies merged on each page and so can differ between pages
/// holding the same copy.
#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize)]
pub struct StoredCopy {
    pub(crate) url: String,
    /// The last of its `user_ids`, which `combine_documents` keeps for the kept copy's author.
    pub(crate) author_id: i32,
    pub(crate) title: String,
    pub(crate) extract: String,
}

impl Agreement {
    #[must_use]
    pub fn new(
        document: &Document,
        stored_copy: &StoredCopy,
        stored_last_crawled: Option<i64>,
    ) -> Self {
        Self {
            url: stored_copy.url.clone(),
            existing_user_id: stored_copy.author_id,
            title_similarity: trigram_similarity(document.title(), &stored_copy.title),
            extract_similarity: trigram_similarity(document.extract(), &stored_copy.extract),
            extract_empty: document.extract().chars().all(is_python_whitespace),
            existing_extract_empty: stored_copy.extract.chars().all(is_python_whitespace),
            last_crawled_delta: document
                .last_crawled()
                .and_then(|v| stored_last_crawled.map(|v2| v - v2)),
            title: document.title().to_owned(),
            extract: document.extract().to_owned(),
            existing_title: stored_copy.title.clone(),
            existing_extract: stored_copy.extract.clone(),
        }
    }
}

/// Jaccard similarity of the two strings' character trigrams.
#[allow(clippy::cast_precision_loss)]
fn trigram_similarity(first: &str, second: &str) -> f32 {
    let first_trigrams = trigrams(first);
    let second_trigrams = trigrams(second);
    let shared = first_trigrams.intersection(&second_trigrams).count();
    let all = first_trigrams.union(&second_trigrams).count();
    shared as f32 / all as f32
}

/// Whitespace as Python's `str.split` and `str.strip` see it, which takes in the
/// separators U+001C to U+001F too.
fn is_python_whitespace(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// A string shorter than a trigram is its own only gram, so "" matches "" and "a" doesn't
/// match "b".
fn trigrams(text: &str) -> HashSet<String> {
    let normalised: Vec<char> = text
        .to_lowercase()
        .split(is_python_whitespace)
        .filter(|word| !word.is_empty())
        .join(" ")
        .chars()
        .collect();
    if normalised.len() < 3 {
        return HashSet::from([normalised.into_iter().collect()]);
    }
    normalised
        .windows(3)
        .map(|trigram| trigram.iter().collect())
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn two_empty_strings_are_the_same() {
        assert!((trigram_similarity("", "") - 1.0).abs() < f32::EPSILON);
    }

    #[test]
    fn a_string_shorter_than_a_trigram_is_its_own_gram() {
        assert!((trigram_similarity("ab", "AB") - 1.0).abs() < f32::EPSILON);
        assert!(trigram_similarity("a", "b").abs() < f32::EPSILON);
        assert!(trigram_similarity("ab", "abc").abs() < f32::EPSILON);
    }

    #[test]
    fn trigrams_count_characters_not_bytes() {
        assert_eq!(trigrams("éé"), HashSet::from(["éé".to_owned()]));
        assert_eq!(
            trigrams("café"),
            HashSet::from(["caf".to_owned(), "afé".to_owned()])
        );
    }

    #[test]
    fn similarity_ignores_case_and_runs_of_whitespace() {
        assert!(
            (trigram_similarity("Rust  is\tgreat", "rust is great") - 1.0).abs() < f32::EPSILON
        );
    }
}
