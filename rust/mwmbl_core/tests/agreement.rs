use mwmbl_core::agreement::Agreement;
use mwmbl_core::indexer::Document;

fn similarities(title: &str, copy_title: &str) -> (f64, f64) {
    let document = Document::new(
        title.to_owned(),
        "https://rust-lang.org/".to_owned(),
        String::new(),
        None,
        None,
        None,
        None,
        None,
        None,
    );
    let agreement = Agreement::new(&document, copy_title, document.url(), "", 1, None);
    let value = serde_json::to_value(agreement).unwrap();
    (
        value["title_similarity"].as_f64().unwrap(),
        value["extract_similarity"].as_f64().unwrap(),
    )
}

#[test]
fn a_string_shorter_than_a_trigram_is_its_own_gram() {
    // The extracts are both empty, so they match.
    assert_eq!(similarities("ab", "AB"), (1.0, 1.0));
    assert_eq!(similarities("a", "b"), (0.0, 1.0));
    assert_eq!(similarities("ab", "abc"), (0.0, 1.0));
    assert_eq!(similarities("Rust  is\tgreat", "rust is great"), (1.0, 1.0));
}
