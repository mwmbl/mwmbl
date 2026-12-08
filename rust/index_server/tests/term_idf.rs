use std::path::PathBuf;

use index_server::term_idf::TermCounts;
use mwmbl_core::blacklist_providers::StaticBlacklistProvider;
use mwmbl_core::constants::{METADATA_BYTES, PAGE_BYTES};
use mwmbl_core::index::decode_index_page;
use mwmbl_core::indexer::{Document, IndexMode, TinyIndex, create_index};
use mwmbl_core::top_terms::term_hash;

/// An index file holding `documents`, each under all of its usual terms, removed when the
/// test ends.
struct IndexFile {
    path: PathBuf,
}

impl IndexFile {
    async fn new(name: &str, documents: Vec<Document>) -> IndexFile {
        let path = std::env::temp_dir().join(format!(
            "mwmbl_term_idf_{}_{name}.tinysearch",
            std::process::id()
        ));
        create_index(&path, 64, true).unwrap();
        let index = TinyIndex::from_file(&path, IndexMode::WRITE, 1).unwrap();
        let no_blacklist = StaticBlacklistProvider::new(Default::default());
        index
            .index_documents(documents, &no_blacklist)
            .await
            .unwrap();
        IndexFile { path }
    }

    fn bytes(&self) -> Vec<u8> {
        std::fs::read(&self.path).unwrap()
    }

    fn num_copies(&self) -> usize {
        let bytes = self.bytes();
        bytes[METADATA_BYTES..]
            .as_chunks::<PAGE_BYTES>()
            .0
            .iter()
            .map(|page| decode_index_page::<Document>(page).unwrap().len())
            .sum()
    }
}

impl Drop for IndexFile {
    fn drop(&mut self) {
        std::fs::remove_file(&self.path).unwrap();
    }
}

fn document(url: &str, title: &str) -> Document {
    Document::new(
        title.to_owned(),
        url.to_owned(),
        String::new(),
        None,
        None,
        None,
        None,
        None,
        None,
    )
}

fn documents() -> Vec<Document> {
    vec![
        document("https://a.com/", "python tutorial"),
        document("https://b.com/", "python reference"),
        document("https://c.com/", "rust tutorial"),
        document("https://d.com/", "python guide"),
    ]
}

#[tokio::test]
async fn each_url_counts_once_however_many_copies_the_index_holds() {
    let index = IndexFile::new("once", documents()).await;
    assert!(index.num_copies() > documents().len());
    let mut counts = TermCounts::new(1).unwrap();

    counts.add_index(index.bytes().as_slice()).unwrap();

    assert_eq!(counts.num_documents(), 4);
    assert_eq!(counts.pages(), (64, 0));
    let table = counts.into_table(2).unwrap();
    // In every document, 3 of 4, 2 of 4, and fewer than the cutoff of 2.
    let expected = [
        ("com", 0.0),
        ("python", (4.0f32 / 3.0).ln()),
        ("tutorial", 2.0f32.ln()),
        ("rust", 2.0f32.ln()),
    ];
    for (term, idf) in expected {
        assert!((table.idf(term) - idf).abs() < 1e-3, "{term}");
    }
    assert_eq!(table.len(), 3);
}

#[tokio::test]
async fn only_the_sampled_urls_are_counted() {
    let many: Vec<Document> = (0..40)
        .map(|number| {
            document(
                &format!("https://site{number}.org/"),
                &format!("topic{number}"),
            )
        })
        .collect();
    let index = IndexFile::new("sample", many.clone()).await;
    let mut counts = TermCounts::new(3).unwrap();

    counts.add_index(index.bytes().as_slice()).unwrap();

    let sampled = many
        .iter()
        .filter(|document| term_hash(document.url()).is_multiple_of(3))
        .count();
    assert!(0 < sampled && sampled < many.len(), "{sampled}");
    assert_eq!(counts.num_documents(), sampled);
}

#[tokio::test]
async fn an_index_cut_short_or_run_on_fails() {
    let index = IndexFile::new("short", documents()).await;
    let bytes = index.bytes();
    let mut run_on = bytes.clone();
    run_on.push(0);

    for (case, bytes) in [("short", &bytes[..bytes.len() - 1]), ("run on", &run_on)] {
        let mut counts = TermCounts::new(1).unwrap();
        assert!(counts.add_index(bytes).is_err(), "{case}");
    }
}

#[tokio::test]
async fn an_unreadable_page_is_skipped_and_counted() {
    let index = IndexFile::new("unreadable", documents()).await;
    let mut bytes = index.bytes();
    let second_page = METADATA_BYTES + PAGE_BYTES;
    bytes[second_page..second_page + PAGE_BYTES].fill(0xff);
    let mut counts = TermCounts::new(1).unwrap();

    counts.add_index(bytes.as_slice()).unwrap();

    assert_eq!(counts.pages(), (64, 1));
}

#[test]
fn the_cutoff_must_be_within_the_documents_counted() {
    assert!(TermCounts::new(0).is_err());
    assert!(TermCounts::new(1).unwrap().into_table(1).is_err());
    let mut counts = TermCounts::new(1).unwrap();
    counts.add(&document("https://a.com/", "python"));
    assert!(counts.into_table(0).is_err());
}
