//! The HTTP API, under `/v1/`. Its routes take operations rather than finished pages.

use std::{
    collections::{HashMap, HashSet},
    sync::Arc,
};

use anyhow::{Context, anyhow};
use axum::{
    Json, Router,
    extract::{FromRef, State},
    http::StatusCode,
    response::{IntoResponse, Response},
    routing::{get, post},
};
use futures_util::future::{Shared, join_all};
use mwmbl_core::{
    agreement::Agreement,
    blacklist_providers::StaticBlacklistProvider,
    index::tokenize_document,
    indexer::{Document, Removal, TinyIndex},
    top_terms::{TermIdf, top_terms},
};
use serde::{Deserialize, Serialize};
use tokio::sync::oneshot;

/// The index, once the server holds its lock.
pub type OpenIndex = Shared<oneshot::Receiver<Arc<TinyIndex>>>;

/// The terms `/v1/documents` files each document under, and so those `/v1/purge` removes
/// it from.
pub enum DocumentTerms {
    /// `tokenize_document`'s: the first tokens of each field and their bigrams.
    Tokenized,
    /// The `count` with the highest IDF times field weight.
    Top { idf: TermIdf, count: usize },
}

impl DocumentTerms {
    fn of(&self, document: &Document) -> Vec<String> {
        let (url, title, extract) = (document.url(), document.title(), document.extract());
        match self {
            DocumentTerms::Tokenized => tokenize_document(url, title, extract),
            DocumentTerms::Top { idf, count } => top_terms(url, title, extract, idf, *count),
        }
    }

    /// The terms a copy of `document` may be filed under, to purge it from: those `of`
    /// gives, those `tokenize_document` gives, which most of the index was filed under
    /// before top terms, and its own term.
    fn to_purge(&self, document: &Document) -> Vec<String> {
        let mut terms = self.of(document);
        if matches!(self, DocumentTerms::Top { .. }) {
            terms.extend(tokenize_document(
                document.url(),
                document.title(),
                document.extract(),
            ));
        }
        terms.extend(document.term().cloned());
        terms.sort_unstable();
        terms.dedup();
        terms
    }
}

#[derive(Clone)]
struct ServerState {
    index: OpenIndex,
    terms: Arc<DocumentTerms>,
}

impl FromRef<ServerState> for OpenIndex {
    fn from_ref(state: &ServerState) -> OpenIndex {
        state.index.clone()
    }
}

impl FromRef<ServerState> for Arc<DocumentTerms> {
    fn from_ref(state: &ServerState) -> Arc<DocumentTerms> {
        Arc::clone(&state.terms)
    }
}

pub fn router(index: OpenIndex, terms: DocumentTerms) -> Router {
    let terms = Arc::new(terms);
    Router::new()
        .route("/v1/health", get(health))
        .route("/v1/documents", post(index_documents))
        .route("/v1/pages", post(index_pages))
        .route("/v1/retrieve", post(retrieve))
        .route("/v1/remove", post(remove))
        .route("/v1/purge", post(purge))
        .route("/v1/read", post(read))
        .with_state(ServerState { index, terms })
}

pub struct ApiError(anyhow::Error);

impl From<anyhow::Error> for ApiError {
    fn from(error: anyhow::Error) -> Self {
        ApiError(error)
    }
}

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        let ApiError(error) = self;
        eprintln!("Index request failed: {error:#}");
        (StatusCode::INTERNAL_SERVER_ERROR, format!("{error:#}")).into_response()
    }
}

/// Answers whether or not the server holds the index's lock yet, so that a deploy's
/// healthcheck never waits for the container it replaces.
async fn health() -> &'static str {
    "ok"
}

async fn open(index: OpenIndex) -> anyhow::Result<Arc<TinyIndex>> {
    index
        .await
        .context("The index server stopped before its index was open")
}

#[derive(Deserialize)]
struct DocumentsRequest {
    documents: Vec<Document>,
}

#[derive(Serialize)]
struct DocumentsResponse<'a> {
    stored_urls: &'a HashSet<String>,
    new_urls: &'a HashSet<String>,
    new_page_doc_counts: &'a HashMap<String, usize>,
    agreements: &'a [Agreement],
}

/// Indexes the documents under each of their terms. Clients filter out blacklisted
/// documents before sending them, so nothing is blocked here.
async fn index_documents(
    State(index): State<OpenIndex>,
    State(terms): State<Arc<DocumentTerms>>,
    Json(request): Json<DocumentsRequest>,
) -> Result<Response, ApiError> {
    let no_blacklist = StaticBlacklistProvider::new(HashSet::new());
    let index = open(index).await?;
    let result = index
        .index_documents_under(request.documents, &no_blacklist, |document| {
            terms.of(document)
        })
        .await?;
    let response = DocumentsResponse {
        stored_urls: result.stored_urls(),
        new_urls: result.new_urls(),
        new_page_doc_counts: result.new_page_doc_counts(),
        agreements: result.agreements(),
    };
    Ok(Json(response).into_response())
}

#[derive(Deserialize)]
struct PagesRequest {
    pages: HashMap<usize, Vec<Document>>,
    /// The one term whose organic documents are marked as synced with the main index.
    /// Python's `index_pages(mark_synced: bool)` marks those of every term on the pages.
    mark_synced_term: Option<String>,
}

#[derive(Serialize)]
struct PagesResponse {
    new_page_doc_counts: HashMap<String, usize>,
}

/// Merges documents into the pages given, with no tokenizing.
async fn index_pages(
    State(index): State<OpenIndex>,
    Json(request): Json<PagesRequest>,
) -> Result<Json<PagesResponse>, ApiError> {
    let index = open(index).await?;
    let new_page_doc_counts = index
        .index_pages(request.pages, request.mark_synced_term.as_ref())
        .await?;
    Ok(Json(PagesResponse {
        new_page_doc_counts,
    }))
}

#[derive(Deserialize)]
struct RetrieveRequest {
    terms: Vec<String>,
}

#[derive(Serialize)]
struct RetrieveResponse {
    results: HashMap<String, Vec<Document>>,
}

/// The documents for each term, read in parallel by the terms' owner threads.
async fn retrieve(
    State(index): State<OpenIndex>,
    Json(request): Json<RetrieveRequest>,
) -> Result<Json<RetrieveResponse>, ApiError> {
    let index = open(index).await?;
    let documents = join_all(request.terms.iter().map(|term| index.retrieve(term))).await;
    let results = request
        .terms
        .into_iter()
        .zip(documents)
        .map(|(term, documents)| Ok((term, documents?)))
        .collect::<anyhow::Result<_>>()?;
    Ok(Json(RetrieveResponse { results }))
}

#[derive(Deserialize)]
struct RemoveRequest {
    documents: Vec<Removal>,
}

#[derive(Serialize)]
struct RemoveResponse {
    num_removed: usize,
}

/// Removes each `{term, url}` from the documents the term retrieves, and counts the URLs
/// removed.
async fn remove(
    State(index): State<OpenIndex>,
    Json(request): Json<RemoveRequest>,
) -> Result<Json<RemoveResponse>, ApiError> {
    let index = open(index).await?;
    let num_removed = index.remove(request.documents).await?;
    Ok(Json(RemoveResponse { num_removed }))
}

#[derive(Deserialize)]
struct PurgeRequest {
    documents: Vec<Document>,
}

/// Removes each document's URL from every term it is filed under, and counts the URLs
/// removed: the terms `/v1/documents` gives it, those `tokenize_document` gave it before
/// top terms, and its own term, if it has one, which a query-specific write or curation
/// filed it under. The server works the terms out, so they are always those it files
/// documents under.
async fn purge(
    State(index): State<OpenIndex>,
    State(terms): State<Arc<DocumentTerms>>,
    Json(request): Json<PurgeRequest>,
) -> Result<Json<RemoveResponse>, ApiError> {
    let mut removals = Vec::new();
    for document in &request.documents {
        removals.extend(terms.to_purge(document).into_iter().map(|term| Removal {
            term,
            url: document.url().to_owned(),
        }));
    }
    let index = open(index).await?;
    let num_removed = index.remove(removals).await?;
    Ok(Json(RemoveResponse { num_removed }))
}

#[derive(Deserialize)]
struct ReadRequest {
    start_page: usize,
    num_pages: usize,
}

/// At most 16 MB in a response, which a single request holds in memory.
const MAX_READ_PAGES: usize = 4096;

/// The bytes of a run of pages, as they are in the file, for dumps. Each page is read by
/// its owner thread, so none is caught half-written.
async fn read(
    State(index): State<OpenIndex>,
    Json(request): Json<ReadRequest>,
) -> Result<Vec<u8>, ApiError> {
    if request.num_pages > MAX_READ_PAGES {
        return Err(anyhow!("Read at most {MAX_READ_PAGES} pages at a time").into());
    }
    let index = open(index).await?;
    Ok(index
        .read_pages(request.start_page, request.num_pages)
        .await?)
}
