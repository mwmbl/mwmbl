use std::collections::HashMap;
use std::os::unix::fs::FileExt;
use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};

use mwmbl_core::blacklist_providers::StaticBlacklistProvider;
use mwmbl_core::index::{pack_page, tokenize_document};
use mwmbl_core::indexer::{
    Document, DocumentSource, DocumentState, IndexMode, PageItem, Removal, TinyIndex, create_index,
};
use serde_json::json;

#[test]
fn state_and_source_are_their_integer_values_as_the_server_has_them() {
    // The shape of a document in the server's `new_items`.
    let json = r#"{"title": "Rust", "url": "https://rust-lang.org/", "extract": "",
        "score": null, "term": "rust", "state": 7, "user_ids": null,
        "last_crawled": null, "source": 4}"#;
    let doc: Document = serde_json::from_str(json).unwrap();
    assert_eq!(doc.state(), Some(&DocumentState::OrganicApproved));

    let value = serde_json::to_value(&doc).unwrap();
    assert_eq!((&value["state"], &value["source"]), (&7.into(), &4.into()));
    let unknown = serde_json::from_str::<DocumentSource>("5").unwrap_err();
    assert!(unknown.to_string().contains("5 is not a DocumentSource"));
}

#[test]
fn pages_are_written_as_python_writes_them() {
    let text = |title: &str| {
        (
            title.to_owned(),
            "https://rust-lang.org/".to_owned(),
            "ext".to_owned(),
        )
    };
    let (title, url, extract) = text("Rust");
    let organic = Document::new(
        title,
        url,
        extract,
        None,
        Some("rust".to_owned()),
        None,
        None,
        None,
        None,
    );
    let (title, url, extract) = text("Curated");
    let curated = Document::new(
        title,
        url,
        extract,
        Some(0.5),
        Some("rust".to_owned()),
        Some(DocumentState::OrganicApproved),
        Some(vec![3]),
        Some(10),
        Some(DocumentSource::Widget),
    );
    let (title, url, extract) = text("Bare");
    let bare = Document::new(title, url, extract, None, None, None, None, None, None);
    // What Document.as_tuple() gives for each, as Python packs it.
    let from_python = [
        json!(["Rust", "https://rust-lang.org/", "ext", null, "rust"]),
        json!([
            "Curated",
            "https://rust-lang.org/",
            "ext",
            0.5,
            "rust",
            7,
            [3],
            10,
            4
        ]),
        json!(["Bare", "https://rust-lang.org/", "ext"]),
    ];

    let items = [PageItem(&organic), PageItem(&curated), PageItem(&bare)];
    assert_eq!(
        pack_page(4096, &items).unwrap(),
        pack_page(4096, &from_python).unwrap()
    );
}

#[test]
fn a_page_tuple_from_python_may_leave_off_its_trailing_nones() {
    let short: Document =
        serde_json::from_str(r#"["Rust", "https://rust-lang.org/", "ext"]"#).unwrap();
    assert_eq!((short.title(), short.state()), ("Rust", None));

    let json = r#"["Rust", "https://rust-lang.org/", "ext", 1.0, "rust", 7, [3], 1795000000]"#;
    let doc: Document = serde_json::from_str(json).unwrap();
    assert_eq!(doc.state(), Some(&DocumentState::OrganicApproved));
    assert_eq!(
        (doc.last_crawled(), doc.source()),
        (Some(1_795_000_000), None)
    );
}

#[test]
fn a_state_or_source_added_since_reads_as_none() {
    let json = r#"["Rust", "https://rust-lang.org/", "ext", null, "rust", 99, null, null, 99]"#;
    let doc: Document = serde_json::from_str(json).unwrap();
    assert_eq!((doc.state(), doc.source()), (None, None));
}

fn document(title: &str, url: &str, last_crawled: i64, user_id: i32) -> Document {
    document_with(title, url, last_crawled, vec![user_id], None)
}

fn document_with(
    title: &str,
    url: &str,
    last_crawled: i64,
    user_ids: Vec<i32>,
    source: Option<DocumentSource>,
) -> Document {
    Document::new(
        title.to_owned(),
        url.to_owned(),
        "rust is a language".to_owned(),
        None,
        Some("rust".to_owned()),
        None,
        Some(user_ids),
        Some(last_crawled),
        source,
    )
}

/// An index file removed when the test ends, so the tests need no tempfile crate.
struct ScratchIndex {
    path: PathBuf,
}

impl ScratchIndex {
    fn new(num_pages: usize) -> ScratchIndex {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let name = format!(
            "mwmbl_core_indexer_{}_{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        );
        let path = std::env::temp_dir().join(name);
        // create_index keeps an index already at the path, and the test needs an empty one.
        assert!(!path.exists(), "{} is left over", path.display());
        create_index(&path, num_pages, false).unwrap();
        ScratchIndex { path }
    }
}

impl Drop for ScratchIndex {
    fn drop(&mut self) {
        std::fs::remove_file(&self.path).unwrap();
    }
}

#[tokio::test]
async fn the_kept_copys_author_is_last_and_a_later_title_is_dropped() {
    let scratch = ScratchIndex::new(8);
    let index = TinyIndex::from_file(&scratch.path, IndexMode::WRITE, 2).unwrap();
    let page = index.get_key_page_index("rust");
    let held = document_with("Rust", "https://rust-lang.org/", 10, vec![5, 1], None);
    let existing = vec![held, document("Other", "https://other.example/rust", 5, 4)];
    let incoming = vec![
        document("Rust", "https://rust-lang.org/", 20, 2),
        document("Rust", "https://copy.example/rust", 30, 3),
    ];
    index
        .index_pages(HashMap::from([(page, existing)]), None)
        .await
        .unwrap();

    index
        .index_pages(HashMap::from([(page, incoming)]), Some(&"rust".to_owned()))
        .await
        .unwrap();
    let combined = index.retrieve("rust").await.unwrap();

    let urls: Vec<&str> = combined.iter().map(Document::url).collect();
    assert_eq!(
        urls,
        ["https://rust-lang.org/", "https://other.example/rust"]
    );
    // The incoming copy ranks first, so its author goes last, and two ids at most are
    // kept. The copy with the same title at another URL is dropped, its ids with it.
    let rust = combined.first().unwrap();
    assert_eq!(rust.last_crawled(), Some(20));
    assert_eq!(rust.user_ids(), Some(&vec![1, 2]));
    assert!(
        combined
            .iter()
            .all(|doc| matches!(doc.state(), Some(DocumentState::SyncedWithMainIndex)))
    );
    let other = combined.get(1).unwrap();
    assert_eq!(
        (other.last_crawled(), other.user_ids()),
        (Some(5), Some(&vec![4]))
    );
}

#[tokio::test]
async fn a_widget_stored_again_replaces_its_old_copy_where_it_was() {
    let scratch = ScratchIndex::new(8);
    let index = TinyIndex::from_file(&scratch.path, IndexMode::WRITE, 2).unwrap();
    let page = index.get_key_page_index("rust");
    let widget = |title: &str, url: &str| {
        document_with(title, url, 1, vec![1], Some(DocumentSource::Widget))
    };
    let existing = vec![
        widget("X", "https://x.example/"),
        widget("Y", "https://y.example/"),
    ];
    let incoming = vec![
        widget("Z", "https://z.example/"),
        widget("Y2", "https://y.example/"),
    ];
    index
        .index_pages(HashMap::from([(page, existing)]), None)
        .await
        .unwrap();

    index
        .index_pages(HashMap::from([(page, incoming)]), None)
        .await
        .unwrap();
    let combined = index.retrieve("rust").await.unwrap();

    let titles: Vec<&str> = combined.iter().map(Document::title).collect();
    assert_eq!(titles, ["X", "Y2", "Z"]);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn concurrent_writes_to_one_page_lose_no_documents() {
    let scratch = ScratchIndex::new(4);
    let index = TinyIndex::from_file(&scratch.path, IndexMode::WRITE, 3).unwrap();
    let page = index.get_key_page_index("rust");
    let tasks: Vec<_> = (0..20)
        .map(|n| {
            let index = index.clone();
            let doc = document(&format!("Rust {n}"), &format!("https://{n}.example/"), n, 1);
            tokio::spawn(async move {
                index
                    .index_pages(HashMap::from([(page, vec![doc])]), None)
                    .await
            })
        })
        .collect();
    for task in tasks {
        task.await.unwrap().unwrap();
    }

    let stored = index.retrieve("rust").await.unwrap();
    assert_eq!(stored.len(), 20);
}

#[tokio::test]
async fn only_another_crawlers_stored_copy_makes_an_agreement() {
    let scratch = ScratchIndex::new(64);
    let index = TinyIndex::from_file(&scratch.path, IndexMode::WRITE, 2).unwrap();
    let no_blacklist = StaticBlacklistProvider::new(std::collections::HashSet::new());
    let submit =
        |user_id, crawled| vec![document("Rust", "https://rust-lang.org/", crawled, user_id)];
    index
        .index_documents(submit(1, 1), &no_blacklist, tokenize_document)
        .await
        .unwrap();

    let other = index
        .index_documents(submit(2, 2), &no_blacklist, tokenize_document)
        .await
        .unwrap();
    let own = index
        .index_documents(submit(2, 3), &no_blacklist, tokenize_document)
        .await
        .unwrap();

    assert_eq!(other.agreements().len(), 1);
    assert_eq!(own.agreements().len(), 0);
}

/// The agreements crawler 2 earns by submitting rust-lang.org, when the page already holds
/// `stored` under "rust".
async fn agreements_against(stored: Document) -> usize {
    let scratch = ScratchIndex::new(64);
    let index = TinyIndex::from_file(&scratch.path, IndexMode::WRITE, 2).unwrap();
    let page = index.get_key_page_index("rust");
    index
        .index_pages(HashMap::from([(page, vec![stored])]), None)
        .await
        .unwrap();
    let no_blacklist = StaticBlacklistProvider::new(std::collections::HashSet::new());
    let submitted = vec![document("Rust", "https://rust-lang.org/", 2, 2)];
    let indexed = index
        .index_documents(submitted, &no_blacklist, tokenize_document)
        .await
        .unwrap();
    indexed.agreements().len()
}

fn stored_copy(user_ids: Vec<i32>, source: Option<DocumentSource>) -> Document {
    document_with("Rust", "https://rust-lang.org/", 1, user_ids, source)
}

#[tokio::test]
async fn another_crawlers_stored_copy_makes_an_agreement() {
    assert_eq!(agreements_against(stored_copy(vec![1], None)).await, 1);
}

#[tokio::test]
async fn a_curated_copy_makes_no_agreement() {
    let curated = Document::new(
        "Rust".to_owned(),
        "https://rust-lang.org/".to_owned(),
        "rust is a language".to_owned(),
        None,
        Some("rust".to_owned()),
        Some(DocumentState::OrganicApproved),
        Some(vec![1]),
        Some(1),
        None,
    );
    assert_eq!(agreements_against(curated).await, 0);
}

#[tokio::test]
async fn a_copy_with_a_source_makes_no_agreement() {
    let staan = stored_copy(vec![1], Some(DocumentSource::Staan));
    assert_eq!(agreements_against(staan).await, 0);
}

#[tokio::test]
async fn an_unattributed_copy_makes_no_agreement() {
    assert_eq!(agreements_against(stored_copy(vec![], None)).await, 0);
}

#[tokio::test]
async fn a_copy_whose_author_is_the_submitter_makes_no_agreement() {
    // Only the last id, the author of the stored text, decides: crawler 2's id earlier on
    // the copy does not stop an agreement with crawler 1's text.
    assert_eq!(agreements_against(stored_copy(vec![1, 2], None)).await, 0);
    assert_eq!(agreements_against(stored_copy(vec![2, 1], None)).await, 1);
}

#[tokio::test]
async fn widgets_are_stored_after_curated_documents_and_before_the_rest() {
    let scratch = ScratchIndex::new(8);
    let index = TinyIndex::from_file(&scratch.path, IndexMode::WRITE, 2).unwrap();
    let page = index.get_key_page_index("rust");
    let curated = Document::new(
        "Curated".to_owned(),
        "https://curated.example/".to_owned(),
        "rust is a language".to_owned(),
        None,
        Some("rust".to_owned()),
        Some(DocumentState::OrganicApproved),
        Some(vec![1]),
        Some(1),
        None,
    );
    let existing = vec![
        document("Crawled", "https://crawled.example/", 1, 1),
        curated,
    ];
    let incoming = vec![
        document("New", "https://new.example/", 2, 2),
        document_with(
            "Widget",
            "https://widget.example/",
            1,
            vec![1],
            Some(DocumentSource::Widget),
        ),
    ];
    index
        .index_pages(HashMap::from([(page, existing)]), None)
        .await
        .unwrap();

    index
        .index_pages(HashMap::from([(page, incoming)]), None)
        .await
        .unwrap();

    let titles: Vec<String> = index
        .retrieve("rust")
        .await
        .unwrap()
        .iter()
        .map(|doc| doc.title().to_owned())
        .collect();
    assert_eq!(&titles[..2], ["Curated", "Widget"]);
    assert_eq!(titles.len(), 4);
}

#[tokio::test]
async fn a_corrupt_page_is_reset_by_the_next_write() {
    let scratch = ScratchIndex::new(4);
    let index = TinyIndex::from_file(&scratch.path, IndexMode::WRITE, 2).unwrap();
    let page = index.get_key_page_index("rust");
    let offset = u64::try_from((page + 1) * 4096).unwrap();
    let file = std::fs::OpenOptions::new()
        .write(true)
        .open(&scratch.path)
        .unwrap();
    file.write_all_at(&[0xff; 4096], offset).unwrap();
    assert!(index.retrieve("rust").await.is_err());

    let doc = document("Rust", "https://rust-lang.org/", 1, 1);
    index
        .index_pages(HashMap::from([(page, vec![doc])]), None)
        .await
        .unwrap();

    let stored = index.retrieve("rust").await.unwrap();
    assert_eq!(stored.len(), 1);
}

#[test]
fn only_one_handle_may_write_an_index_at_a_time() {
    let scratch = ScratchIndex::new(4);
    let writer = TinyIndex::from_file(&scratch.path, IndexMode::WRITE, 1).unwrap();
    let Err(error) = TinyIndex::from_file(&scratch.path, IndexMode::WRITE, 1) else {
        panic!("a second writer opened the index");
    };
    assert!(
        error.to_string().contains("already open for writing"),
        "{error}"
    );
    TinyIndex::from_file(&scratch.path, IndexMode::READ, 1).unwrap();

    drop(writer);
    TinyIndex::from_file(&scratch.path, IndexMode::WRITE, 1).unwrap();
}

#[tokio::test]
async fn a_page_outside_the_index_is_an_error() {
    let scratch = ScratchIndex::new(4);
    let index = TinyIndex::from_file(&scratch.path, IndexMode::WRITE, 1).unwrap();
    let page = index.get_key_page_index("rust");
    let doc = document("Rust", "https://rust-lang.org/", 1, 1);
    let page_documents = HashMap::from([(page, vec![doc.clone()]), (4, vec![doc])]);
    assert!(index.index_pages(page_documents, None).await.is_err());
    assert!(index.retrieve("rust").await.unwrap().is_empty());
}

fn removal(term: &str, url: &str) -> Removal {
    Removal {
        term: term.to_owned(),
        url: url.to_owned(),
    }
}

#[tokio::test]
async fn a_remove_takes_the_url_out_of_the_terms_documents_only() {
    let scratch = ScratchIndex::new(1);
    let index = TinyIndex::from_file(&scratch.path, IndexMode::WRITE, 1).unwrap();
    // Written as Python writes it, since a merge would combine the two copies of the URL:
    // one filed under another term on the same page, the only page there is.
    let page = [
        json!(["Rust", "https://rust-lang.org/", "ext", null, "rust"]),
        json!(["Other", "https://other.example/", "ext", null, "rust"]),
        json!(["Rust", "https://rust-lang.org/", "ext", null, "language"]),
    ];
    let (bytes, _) = pack_page(4096, &page).unwrap();
    let file = std::fs::OpenOptions::new()
        .write(true)
        .open(&scratch.path)
        .unwrap();
    file.write_all_at(&bytes, 4096).unwrap();

    let num_removed = index
        .remove(vec![removal("rust", "https://rust-lang.org/")])
        .await
        .unwrap();

    assert_eq!(num_removed, 1);
    let rust = urls(index.retrieve("rust").await.unwrap());
    assert_eq!(rust, ["https://other.example/"]);
    let language = urls(index.retrieve("language").await.unwrap());
    assert_eq!(language, ["https://rust-lang.org/"]);
}

fn urls(documents: Vec<Document>) -> Vec<String> {
    documents.iter().map(|doc| doc.url().to_owned()).collect()
}

#[tokio::test]
async fn a_remove_queued_behind_a_merge_to_its_page_sees_the_merge() {
    let scratch = ScratchIndex::new(4);
    let index = TinyIndex::from_file(&scratch.path, IndexMode::WRITE, 2).unwrap();
    let page = index.get_key_page_index("rust");
    let doc = document("Rust", "https://rust-lang.org/", 1, 1);

    // join! polls in order, and each sends its request before its first await.
    let (merged, removed) = tokio::join!(
        index.index_pages(HashMap::from([(page, vec![doc])]), None),
        index.remove(vec![removal("rust", "https://rust-lang.org/")]),
    );

    merged.unwrap();
    assert_eq!(removed.unwrap(), 1);
    assert!(index.retrieve("rust").await.unwrap().is_empty());
}

#[tokio::test]
async fn removing_what_is_not_there_changes_nothing() {
    let scratch = ScratchIndex::new(4);
    let index = TinyIndex::from_file(&scratch.path, IndexMode::WRITE, 2).unwrap();
    let page = index.get_key_page_index("rust");
    let doc = document("Rust", "https://rust-lang.org/", 1, 1);
    index
        .index_pages(HashMap::from([(page, vec![doc])]), None)
        .await
        .unwrap();

    let num_removed = index
        .remove(vec![
            removal("rust", "https://absent.example/"),
            removal("absent", "https://rust-lang.org/"),
        ])
        .await
        .unwrap();

    assert_eq!(num_removed, 0);
    assert_eq!(index.retrieve("rust").await.unwrap().len(), 1);
}

#[tokio::test]
async fn read_pages_gives_the_pages_as_they_are_in_the_file() {
    let scratch = ScratchIndex::new(4);
    let index = TinyIndex::from_file(&scratch.path, IndexMode::WRITE, 3).unwrap();
    let page = index.get_key_page_index("rust");
    let doc = document("Rust", "https://rust-lang.org/", 1, 1);
    index
        .index_pages(HashMap::from([(page, vec![doc])]), None)
        .await
        .unwrap();

    let read = index.read_pages(1, 3).await.unwrap();

    let file = std::fs::read(&scratch.path).unwrap();
    assert_eq!(read, file[4096 * 2..]);
    let past_the_end = index.read_pages(2, 3).await.unwrap_err();
    assert!(past_the_end.to_string().contains("index of 4 pages"));
}

#[tokio::test]
async fn a_read_sees_the_write_queued_before_it() {
    let scratch = ScratchIndex::new(4);
    let index = TinyIndex::from_file(&scratch.path, IndexMode::WRITE, 2).unwrap();
    let page = index.get_key_page_index("rust");
    let doc = document("Rust", "https://rust-lang.org/", 1, 1);

    // join! polls the write first, so it is queued on the page's owner before the read.
    let (written, read) = tokio::join!(
        index.index_pages(HashMap::from([(page, vec![doc])]), None),
        index.read_pages(page, 1)
    );

    written.unwrap();
    let file = std::fs::read(&scratch.path).unwrap();
    let offset = 4096 * (page + 1);
    assert_eq!(read.unwrap(), file[offset..offset + 4096]);
    let empty = pack_page::<PageItem>(4096, &[]).unwrap().0;
    assert_ne!(file[offset..offset + 4096], empty[..]);
}
