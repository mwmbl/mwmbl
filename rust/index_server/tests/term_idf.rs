use std::path::Path;

use index_server::term_idf::{MIN_COUNT, SAMPLE_ONE_IN, build_table};
use mwmbl_core::blacklist_providers::StaticBlacklistProvider;
use mwmbl_core::index::tokenize_document;
use mwmbl_core::indexer::{Document, IndexMode, TinyIndex, create_index};
use mwmbl_core::top_terms::{TermIdf, term_hash};

/// The bytes of an index the real writer filed `documents` in, and how many copies of them
/// it holds.
async fn index_bytes(name: &str, documents: Vec<Document>) -> (Vec<u8>, usize) {
    let path = Path::new(env!("CARGO_TARGET_TMPDIR"))
        .join(format!("term_idf_{}_{name}.tinysearch", std::process::id()));
    create_index(&path, 64, true).unwrap();
    let index = TinyIndex::from_file(&path, IndexMode::WRITE, 1).unwrap();
    let indexed = index
        .index_documents(
            documents,
            &StaticBlacklistProvider::new(Default::default()),
            tokenize_document,
        )
        .await
        .unwrap();
    let num_copies = indexed.new_page_doc_counts().values().sum();
    let bytes = std::fs::read(&path).unwrap();
    std::fs::remove_file(&path).unwrap();
    (bytes, num_copies)
}

fn urls(count: usize, sampled: bool) -> Vec<String> {
    (0..)
        .map(|number| format!("https://site{number}.org/"))
        .filter(|url| term_hash(url).is_multiple_of(SAMPLE_ONE_IN) == sampled)
        .take(count)
        .collect()
}

/// Documents at `urls` about `topic`, each titled differently: a page keeps only one
/// document of each title.
fn about(urls: &[String], topic: &str) -> Vec<Document> {
    urls.iter()
        .enumerate()
        .map(|(number, url)| {
            Document::new(
                format!("{topic} {number}"),
                url.clone(),
                String::new(),
                None,
                None,
                None,
                None,
                None,
                None,
            )
        })
        .collect()
}

fn assert_idf(table: &TermIdf, term: &str, expected: f32) {
    let idf = table.idf(term);
    assert!((idf - expected).abs() < 1e-6, "{term}: {idf} != {expected}");
}

#[tokio::test]
async fn each_url_counts_once_however_many_copies_the_index_holds() {
    let urls = urls(20, true);
    let (python, rust) = urls.split_at(15);
    let mut documents = about(python, "python tutorial");
    documents.extend(about(rust, "rust guide"));
    let (bytes, num_copies) = index_bytes("once", documents).await;
    assert!(num_copies > 20, "{num_copies}");

    let table = build_table(bytes.as_slice()).unwrap();

    let default_idf = (20.0f32 / MIN_COUNT as f32).ln();
    assert_idf(&table, "org", 0.0);
    assert_idf(&table, "python", (20.0f32 / 15.0).ln());
    assert_idf(&table, "rust", default_idf);
    assert_idf(&table, "unseen", default_idf);
}

#[tokio::test]
async fn only_the_sampled_urls_count() {
    let mut documents = about(&urls(20, true), "python");
    documents.extend(about(&urls(30, false), "rust"));
    let (bytes, _) = index_bytes("sample", documents).await;

    let table = build_table(bytes.as_slice()).unwrap();

    assert_idf(&table, "python", 0.0);
    assert_idf(&table, "rust", (20.0f32 / MIN_COUNT as f32).ln());
}

#[tokio::test]
async fn a_truncated_index_fails() {
    let (bytes, _) = index_bytes("truncated", about(&urls(20, true), "python")).await;

    let error = build_table(&bytes[..bytes.len() - 1]).unwrap_err();

    assert!(
        error.to_string().starts_with("Could not read page"),
        "{error}"
    );
}

#[tokio::test]
async fn an_index_with_too_few_urls_fails() {
    let (bytes, _) = index_bytes("few", about(&urls(1, true), "python")).await;

    let error = build_table(bytes.as_slice()).unwrap_err();

    assert!(error.to_string().starts_with("Only 1 URLs"), "{error}");
}
