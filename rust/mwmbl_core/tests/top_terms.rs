use mwmbl_core::top_terms::{Field, TermIdf, candidate_terms, term_hash, top_terms};

fn table(entries: &[(&str, f32)], default_idf: f32) -> TermIdf {
    let entries = entries
        .iter()
        .map(|(term, idf)| (term_hash(term), *idf))
        .collect();
    TermIdf::new(entries, default_idf).unwrap()
}

#[test]
fn a_term_keeps_the_best_field_it_appears_in() {
    let candidates = candidate_terms(
        "https://example.com/rust-guide",
        "Learn Rust",
        "rust guide for beginners",
    );

    assert_eq!(candidates.get("rust"), Some(&Field::Title));
    assert_eq!(candidates.get("learn rust"), Some(&Field::Title));
    assert_eq!(candidates.get("rust-guide"), Some(&Field::Url));
    assert_eq!(candidates.get("example com"), Some(&Field::Url));
    assert_eq!(candidates.get("guide"), Some(&Field::Extract));
    assert_eq!(candidates.get("for beginners"), Some(&Field::Extract));
}

#[test]
fn candidates_take_every_token_and_bigram_of_the_extract() {
    let words: Vec<String> = (0..40).map(|number| format!("word{number}")).collect();
    let candidates = candidate_terms("https://example.com/", "", &words.join(" "));

    assert!(candidates.contains_key("word39"));
    assert!(candidates.contains_key("word38 word39"));
}

#[test]
fn the_url_is_prepared_as_for_tokenize_document() {
    let candidates = candidate_terms("https://docs.rs/serde_json?query=x", "", "");

    for term in ["docs", "rs", "serde", "json", "docs rs", "serde json"] {
        assert_eq!(candidates.get(term), Some(&Field::Url), "{term}");
    }
    assert!(!candidates.contains_key("json?query=x"));
}

#[test]
fn terms_are_ranked_by_idf_times_field_weight() {
    let idf = table(&[("rust", 2.0), ("tokio", 5.0), ("crate", 7.0)], 1.0);

    // tokio: 5 x 3 = 15, crate: 7 x 1 = 7, rust: 2 x 3 = 6.
    let terms = top_terms("https://a.b/", "Rust tokio", "crate", &idf, 3);

    assert_eq!(terms, vec!["tokio", "crate", "rust"]);
}

#[test]
fn only_the_top_terms_are_kept() {
    let idf = table(&[("alpha", 9.0), ("beta", 8.0), ("gamma", 7.0)], 1.0);

    let terms = top_terms("", "alpha beta gamma", "", &idf, 2);

    assert_eq!(terms, vec!["alpha", "beta"]);
}

#[test]
fn a_term_missing_from_the_table_gets_its_default_idf() {
    let idf = table(&[("common", 1.0)], 10.0);

    assert!((idf.idf("common") - 1.0).abs() < 1e-3);
    assert!((idf.idf("rare") - 10.0).abs() < 1e-3);
    let terms = top_terms("", "common rare", "", &idf, 1);
    assert_eq!(terms, vec!["rare"]);
}

#[test]
fn stop_words_are_chosen_only_inside_a_bigram() {
    let idf = table(&[("of", 20.0), ("the", 20.0), ("of the", 20.0)], 1.0);

    let terms = top_terms("", "The Lord of the Rings", "", &idf, 10);

    assert!(!terms.contains(&"of".to_owned()));
    assert!(!terms.contains(&"the".to_owned()));
    assert_eq!(terms.first().map(String::as_str), Some("of the"));
}

#[test]
fn ties_go_to_the_term_that_sorts_last() {
    let idf = table(&[], 4.0);

    let terms = top_terms("", "apple banana", "", &idf, 3);

    assert_eq!(terms, vec!["banana", "apple banana", "apple"]);
}

#[test]
fn terms_sharing_a_hash_keep_the_lower_idf() {
    let idf = TermIdf::new(
        vec![(term_hash("rust"), 9.0), (term_hash("rust"), 2.0)],
        1.0,
    )
    .unwrap();

    assert_eq!(idf.len(), 1);
    assert!((idf.idf("rust") - 2.0).abs() < 1e-3);
}

#[test]
fn a_table_refuses_idfs_out_of_range() {
    assert!(TermIdf::new(vec![(1, -1.0)], 1.0).is_err());
    assert!(TermIdf::new(vec![(1, -1e-6)], 1.0).is_err());
    assert!(TermIdf::new(vec![(1, f32::NAN)], 1.0).is_err());
    assert!(TermIdf::new(vec![(1, f32::INFINITY)], 1.0).is_err());
    assert!(TermIdf::new(vec![], 64.0).is_err());
}

/// A table is built once and loaded by servers built later, so the hash must never change.
#[test]
fn term_hashes_are_stable() {
    assert_eq!(term_hash(""), 0xefd0_1f60_ba99_2926);
    assert_eq!(term_hash("rust"), 0x48f4_cd76_f75c_3646);
    assert_eq!(term_hash("of the"), 0x1ec7_9b3c_1d81_58fb);
}
