use mwmbl_core::top_terms::{Field, TermIdf, candidate_terms, term_hash, top_terms};

fn table(entries: &[(&str, f32)], default_idf: f32) -> TermIdf {
    let entries = entries
        .iter()
        .map(|(term, idf)| (term_hash(term), *idf))
        .collect();
    TermIdf::new(entries, default_idf)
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
fn only_the_first_hundred_tokens_of_a_field_are_candidates() {
    let path: Vec<String> = (0..150).map(|i| format!("t{i}")).collect();

    let candidates = candidate_terms(&format!("https://example.com/{}", path.join("/")), "", "");

    assert!(candidates.contains_key("t97"));
    assert!(!candidates.contains_key("t98"));
    assert!(!candidates.contains_key("t97 t98"));
}

#[test]
fn terms_are_ranked_by_idf_times_field_weight() {
    let idf = table(&[("rust", 2.0), ("tokio", 5.0), ("crate", 7.0)], 1.0);

    // tokio: 5 x 3 = 15, crate: 7 x 1 = 7, rust: 2 x 3 = 6, then the rest at 3 or less.
    let terms = top_terms("", "Rust tokio", "crate", &idf);

    assert_eq!(terms[..3], ["tokio", "crate", "rust"]);
}

#[test]
fn ten_terms_are_kept_and_ties_go_to_the_term_that_sorts_last() {
    let idf = table(&[], 4.0);

    let terms = top_terms("", "apple banana cherry damson elder fig", "", &idf);

    assert_eq!(terms.len(), 10);
    assert_eq!(terms[..3], ["fig", "elder fig", "elder"]);
    assert_eq!(terms[9], "apple banana");
}

#[test]
fn the_filter_drops_junk_terms_and_stop_words() {
    let idf = table(&[("basanta |", 20.0), ("www libhunt", 20.0)], 1.0);

    let terms = top_terms(
        "https://www.libhunt.com/r/basanta",
        "The Basanta | Nepal",
        "",
        &idf,
    );

    assert!(terms.contains(&"basanta".to_owned()));
    assert!(terms.contains(&"nepal".to_owned()));
    assert!(!terms.contains(&"basanta |".to_owned()));
    assert!(!terms.contains(&"www libhunt".to_owned()));
    assert!(!terms.contains(&"the".to_owned()));
}

#[test]
fn copies_of_a_url_share_its_best_term() {
    let idf = table(&[("tokio", 6.0)], 5.0);
    let url = "https://example.com/tokio";

    let first = top_terms(url, "apple banana cherry damson elder fig", "", &idf);
    let second = top_terms(url, "lemon mango nectarine olive peach quince", "", &idf);
    let already_top = top_terms(url, "Tokio lemon mango nectarine olive peach", "", &idf);

    assert_eq!(first.len(), 11);
    assert_eq!(first.last(), Some(&"tokio".to_owned()));
    assert_eq!(second.last(), Some(&"tokio".to_owned()));
    assert_eq!(already_top.len(), 10);
    assert_eq!(already_top[0], "tokio");
}

/// A table is built once and loaded by servers built later, so the hash must never change.
#[test]
fn term_hashes_are_stable() {
    assert_eq!(term_hash(""), 0xefd0_1f60_ba99_2926);
    assert_eq!(term_hash("rust"), 0x48f4_cd76_f75c_3646);
    assert_eq!(term_hash("of the"), 0x1ec7_9b3c_1d81_58fb);
}

#[test]
fn a_table_survives_a_round_trip_through_a_file() {
    let path = std::path::Path::new(env!("CARGO_TARGET_TMPDIR"))
        .join(format!("term_idf_{}.bin", std::process::id()));
    let idf = table(&[("rust", 2.5), ("of the", 0.1), ("tokio", 13.37)], 17.0);

    idf.save(&path).unwrap();
    let loaded = TermIdf::load(&path).unwrap();
    let mut bytes = std::fs::read(&path).unwrap();
    bytes.pop();
    std::fs::write(&path, bytes).unwrap();
    let truncated = TermIdf::load(&path);
    std::fs::remove_file(&path).unwrap();

    assert_eq!(loaded, idf);
    assert!(truncated.is_err());
}
