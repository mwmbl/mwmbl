use std::{
    path::{Path, PathBuf},
    sync::Arc,
    time::Duration,
};

use axum::{
    Router,
    body::Body,
    http::{Request, StatusCode},
};
use futures_util::FutureExt;
use http_body_util::BodyExt;
use index_server::{
    api::{self, DocumentTerms},
    serve,
};
use mwmbl_core::{
    indexer::{IndexMode, TinyIndex, create_index},
    top_terms::TermIdf,
};
use serde_json::{Value, json};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::UnixStream,
    sync::oneshot,
    task::JoinHandle,
    time::{sleep, timeout},
};
use tower::ServiceExt;

/// A directory holding a test's index and socket, removed when the test ends.
struct Scratch {
    directory: PathBuf,
}

impl Scratch {
    fn new(name: &str) -> Scratch {
        let directory =
            std::env::temp_dir().join(format!("mwmbl_server_{}_{name}", std::process::id()));
        std::fs::create_dir_all(&directory).unwrap();
        let scratch = Scratch { directory };
        create_index(&scratch.index(), 16, true).unwrap();
        scratch
    }

    fn index(&self) -> PathBuf {
        self.directory.join("index.tinysearch")
    }

    fn socket(&self) -> PathBuf {
        self.directory.join("index.sock")
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        std::fs::remove_dir_all(&self.directory).unwrap();
    }
}

fn router(path: &Path) -> Router {
    router_filing_under(path, DocumentTerms::Tokenized)
}

fn router_filing_under(path: &Path, terms: DocumentTerms) -> Router {
    let index = TinyIndex::from_file(path, IndexMode::WRITE, 2).unwrap();
    let (opened, open_index) = oneshot::channel();
    assert!(opened.send(Arc::new(index)).is_ok());
    api::router(open_index.shared(), terms)
}

fn document() -> Value {
    json!({"title": "Rust", "url": "https://rust-lang.org/", "extract": "rust is a language"})
}

async fn post(router: &Router, uri: &str, body: Value) -> (StatusCode, Value) {
    let request = Request::post(uri)
        .header("content-type", "application/json")
        .body(Body::from(body.to_string()))
        .unwrap();
    let response = router.clone().oneshot(request).await.unwrap();
    let status = response.status();
    let bytes = response.into_body().collect().await.unwrap().to_bytes();
    (
        status,
        serde_json::from_slice(&bytes).unwrap_or(Value::Null),
    )
}

#[tokio::test]
async fn indexed_documents_are_retrieved() {
    let scratch = Scratch::new("round_trip");
    let router = router(&scratch.index());

    let (status, body) = post(&router, "/v1/documents", json!({"documents": [document()]})).await;

    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["stored_urls"], json!(["https://rust-lang.org/"]));
    assert_eq!(body["new_urls"], json!(["https://rust-lang.org/"]));
    assert_eq!(body["agreements"], json!([]));
    let (status, body) = post(&router, "/v1/retrieve", json!({"terms": ["rust"]})).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["results"]["rust"].as_array().unwrap().len(), 1);
    let removal = json!({"term": "rust", "url": "https://rust-lang.org/"});
    let (status, body) = post(&router, "/v1/remove", json!({"documents": [removal]})).await;
    assert_eq!((status, body), (StatusCode::OK, json!({"num_removed": 1})));
    let (status, _) = post(&router, "/v1/pages", json!({"pages": {"16": []}})).await;
    assert_eq!(status, StatusCode::INTERNAL_SERVER_ERROR);
}

#[tokio::test]
async fn documents_are_filed_under_their_top_terms_given_an_idf_table() {
    let scratch = Scratch::new("top_terms");
    let idf = TermIdf::new(vec![], 1.0).unwrap();
    let router = router_filing_under(&scratch.index(), DocumentTerms::Top { idf, count: 2 });

    let (status, body) = post(&router, "/v1/documents", json!({"documents": [document()]})).await;

    assert_eq!(status, StatusCode::OK, "{body}");
    // With every IDF the same, the title's "rust" scores 3 and the URL's terms 2, of which
    // "rust-lang org" sorts last. The extract's "language" would be filed by tokenize_document.
    assert_eq!(
        body["new_page_doc_counts"],
        json!({"rust": 1, "rust-lang org": 1})
    );
    let (_, body) = post(&router, "/v1/retrieve", json!({"terms": ["language"]})).await;
    assert_eq!(body["results"]["language"], json!([]));
}

#[tokio::test]
async fn a_purge_removes_a_document_from_its_top_terms_and_its_own_term() {
    let scratch = Scratch::new("purge");
    let idf = TermIdf::new(vec![], 1.0).unwrap();
    let router = router_filing_under(&scratch.index(), DocumentTerms::Top { idf, count: 2 });
    post(&router, "/v1/documents", json!({"documents": [document()]})).await;
    let mut curated = document();
    curated["term"] = json!("programming");
    let page = TinyIndex::from_file(&scratch.index(), IndexMode::READ, 1)
        .unwrap()
        .get_key_page_index("programming");
    let pages = json!({"pages": {page.to_string(): [curated]}});
    post(&router, "/v1/pages", pages).await;

    let (status, body) = post(&router, "/v1/purge", json!({"documents": [curated]})).await;

    assert_eq!((status, body), (StatusCode::OK, json!({"num_removed": 1})));
    let terms = json!({"terms": ["rust", "rust-lang org", "programming"]});
    let (_, body) = post(&router, "/v1/retrieve", terms).await;
    for term in ["rust", "rust-lang org", "programming"] {
        assert_eq!(body["results"][term], json!([]), "{term}");
    }
}

#[tokio::test]
async fn a_purge_under_top_terms_removes_the_copies_filed_under_tokenized_terms() {
    let scratch = Scratch::new("purge_old_copies");
    post(
        &router(&scratch.index()),
        "/v1/documents",
        json!({"documents": [document()]}),
    )
    .await;
    let idf = TermIdf::new(vec![], 1.0).unwrap();
    let router = router_filing_under(&scratch.index(), DocumentTerms::Top { idf, count: 2 });

    let (status, body) = post(&router, "/v1/purge", json!({"documents": [document()]})).await;

    assert_eq!((status, body), (StatusCode::OK, json!({"num_removed": 1})));
    // Every page is empty again, whichever scheme filed the copies.
    let file = std::fs::File::open(scratch.index()).unwrap();
    for page in 0..16 {
        let offset = 4096 * (page + 1);
        let documents: Vec<Value> =
            mwmbl_core::index::read_index_page(&file, offset, 4096, None).unwrap();
        assert_eq!(documents, Vec::<Value>::new(), "page {page}");
    }
}

#[tokio::test]
async fn read_gives_the_bytes_of_the_pages() {
    let scratch = Scratch::new("read");
    let router = router(&scratch.index());
    let request = Request::post("/v1/read")
        .header("content-type", "application/json")
        .body(Body::from(
            json!({"start_page": 2, "num_pages": 3}).to_string(),
        ))
        .unwrap();

    let response = router.oneshot(request).await.unwrap();

    assert_eq!(response.status(), StatusCode::OK);
    let bytes = response.into_body().collect().await.unwrap().to_bytes();
    let file = std::fs::read(scratch.index()).unwrap();
    assert_eq!(bytes, file[4096 * 3..4096 * 6]);
}

#[tokio::test]
async fn a_second_server_queues_writes_until_the_first_releases_the_lock() {
    let scratch = Scratch::new("handover");
    let first = TinyIndex::from_file(&scratch.index(), IndexMode::WRITE, 1).unwrap();
    let page = first.get_key_page_index("rust");
    let (stop, server) = start(&scratch).await;

    let mut health = send(&scratch.socket(), "GET", "/v1/health", "").await;
    assert!(response(&mut health).await.starts_with("HTTP/1.1 200"));
    let mut page_document = document();
    page_document["term"] = json!("rust");
    let pages = json!({"pages": {page.to_string(): [page_document]}}).to_string();
    let mut stream = send(&scratch.socket(), "POST", "/v1/pages", &pages).await;
    let write = tokio::spawn(async move { response(&mut stream).await });
    sleep(Duration::from_millis(200)).await;
    assert!(
        !write.is_finished(),
        "The write was applied without the lock"
    );

    tokio::task::spawn_blocking(move || drop(first))
        .await
        .unwrap();
    let written = write.await.unwrap();
    assert!(written.starts_with("HTTP/1.1 200"), "{written}");
    assert!(written.ends_with(r#"{"new_page_doc_counts":{"rust":1}}"#));
    stop.send(()).unwrap();
    stopped(server).await;
    let index = TinyIndex::from_file(&scratch.index(), IndexMode::READ, 1).unwrap();
    assert_eq!(index.retrieve("rust").await.unwrap().len(), 1);
}

#[tokio::test]
async fn shutting_down_with_the_lock_applies_the_writes_already_sent() {
    let scratch = Scratch::new("drain");
    let (stop, server) = start(&scratch).await;
    let mut streams = Vec::new();
    for n in 0..8 {
        let url = format!("https://{n}.rust-lang.org/");
        let doc = json!({"title": format!("Rust {n}"), "url": url, "extract": "rust"});
        let body = json!({"documents": [doc]}).to_string();
        streams.push(send(&scratch.socket(), "POST", "/v1/documents", &body).await);
    }
    // Long enough for the server to read the requests: one sent after shutdown begins is
    // never read, and its connection is closed.
    sleep(Duration::from_millis(100)).await;

    stop.send(()).unwrap();

    for stream in &mut streams {
        assert!(response(stream).await.starts_with("HTTP/1.1 200"));
    }
    stopped(server).await;
    let index = TinyIndex::from_file(&scratch.index(), IndexMode::READ, 1).unwrap();
    assert_eq!(index.retrieve("rust").await.unwrap().len(), 8);
}

async fn start(scratch: &Scratch) -> (oneshot::Sender<()>, JoinHandle<anyhow::Result<()>>) {
    let (stop, stopped) = oneshot::channel::<()>();
    let index_path = scratch.index();
    let socket_path = scratch.socket();
    let server = tokio::spawn(async move {
        serve(
            &socket_path,
            &index_path,
            2,
            DocumentTerms::Tokenized,
            async move { stopped.await.unwrap() },
        )
        .await
    });
    sleep(Duration::from_millis(100)).await;
    (stop, server)
}

async fn stopped(server: JoinHandle<anyhow::Result<()>>) {
    timeout(Duration::from_secs(5), server)
        .await
        .unwrap()
        .unwrap()
        .unwrap();
}

async fn send(socket: &Path, method: &str, uri: &str, body: &str) -> UnixStream {
    let mut stream = UnixStream::connect(socket).await.unwrap();
    let request = format!(
        "{method} {uri} HTTP/1.1\r\nhost: index\r\ncontent-type: application/json\r\n\
         content-length: {}\r\nconnection: close\r\n\r\n{body}",
        body.len()
    );
    stream.write_all(request.as_bytes()).await.unwrap();
    stream
}

async fn response(stream: &mut UnixStream) -> String {
    let mut response = String::new();
    stream.read_to_string(&mut response).await.unwrap();
    response
}
