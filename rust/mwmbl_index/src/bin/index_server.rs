#![cfg_attr(
    not(test),
    deny(
        clippy::exit,
        clippy::expect_used,
        clippy::indexing_slicing,
        clippy::unwrap_used,
        clippy::panic,
        clippy::string_slice,
        clippy::unimplemented,
        clippy::unreachable,
        clippy::todo,
        clippy::pedantic
    )
)]
//! Serves the tantivy index over a local web API and holds its only writer. See issue #717.
//!
//! - `POST /index` `{"documents": [{"url", "title", "extract", "user_ids", "last_crawled",
//!   "source"}], "results_time"}` merges each copy into the URL's stored one, and returns
//!   each URL's previous copy. `results_time` is the upload time of the results object the
//!   copies came from.
//! - `POST /purge` `{"urls": [...], "domains": [...]}` deletes URLs, and domains with their
//!   subdomains.
//! - `POST /retrieve` `{"terms": [...], "limit"}` returns the top documents by BM25. It also
//!   takes the weights of `RetrievalParams`, each optional, for tuning retrieval.
//! - `GET /status` returns the latest results time of the last commit. Replay after a crash
//!   starts a margin before it, since results can arrive out of order.
//!
//! Writes become searchable at the next commit, every `--commit-seconds`, and on shutdown.
//! If a commit fails, the server stops, so that it restarts from the last commit rather than
//! accepting writes it can't commit.
use std::net::SocketAddr;
use std::num::NonZeroU64;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use anyhow::Context;
use axum::extract::{DefaultBodyLimit, State};
use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use clap::Parser;
use mwmbl_index::retrieve::{RetrievalParams, RetrievedDocument};
use mwmbl_index::schema::{open_index, open_index_for_random_reads};
use mwmbl_index::server::{IncomingCopy, IndexServer, IndexedUrl};
use serde::{Deserialize, Serialize};
use tokio::signal::unix::{SignalKind, signal};

/// Enough for `MAX_INDEXED` copies of a few kB each.
const MAX_BODY_BYTES: usize = 16 * 1024 * 1024;

#[derive(Parser)]
#[command(about = "Serve the tantivy search index and hold its writer")]
struct Cli {
    directory: PathBuf,
    /// Local only: the API has no authentication.
    #[arg(long, default_value = "127.0.0.1:7700")]
    listen: SocketAddr,
    #[arg(long, default_value = "30")]
    commit_seconds: NonZeroU64,
    #[arg(long, default_value_t = 2)]
    threads: usize,
    #[arg(long, default_value_t = 1024)]
    heap_mb: usize,
    /// Map the index for random access, without readahead.
    #[arg(long)]
    random_reads: bool,
}

#[derive(Deserialize)]
struct IndexRequest {
    documents: Vec<IncomingCopy>,
    results_time: Option<i64>,
}

#[derive(Deserialize)]
struct PurgeRequest {
    urls: Vec<String>,
    domains: Vec<String>,
}

#[derive(Deserialize)]
struct RetrieveRequest {
    terms: Vec<String>,
    limit: usize,
    #[serde(flatten)]
    params: RetrievalParams,
}

#[derive(Serialize)]
struct Status {
    results_time: Option<i64>,
}

/// An error, returned to the client as a 500.
struct ServerError(anyhow::Error);

impl IntoResponse for ServerError {
    fn into_response(self) -> Response {
        eprintln!("Request failed: {:#}", self.0);
        (StatusCode::INTERNAL_SERVER_ERROR, format!("{:#}", self.0)).into_response()
    }
}

impl<E: Into<anyhow::Error>> From<E> for ServerError {
    fn from(error: E) -> Self {
        ServerError(error.into())
    }
}

type Shared = Arc<IndexServer>;

/// Runs `operation` off the async threads, since it reads and writes the disk.
async fn blocking<T: Send + 'static>(
    server: Shared,
    operation: impl FnOnce(&IndexServer) -> anyhow::Result<T> + Send + 'static,
) -> Result<Json<T>, ServerError> {
    let result = tokio::task::spawn_blocking(move || operation(&server)).await??;
    Ok(Json(result))
}

async fn index(
    State(server): State<Shared>,
    Json(request): Json<IndexRequest>,
) -> Result<Json<Vec<IndexedUrl>>, ServerError> {
    blocking(server, move |server| {
        server.index(request.documents, request.results_time)
    })
    .await
}

async fn purge(
    State(server): State<Shared>,
    Json(request): Json<PurgeRequest>,
) -> Result<Json<()>, ServerError> {
    blocking(server, move |server| {
        server.purge(&request.urls, &request.domains)
    })
    .await
}

async fn retrieve(
    State(server): State<Shared>,
    Json(request): Json<RetrieveRequest>,
) -> Result<Json<Vec<RetrievedDocument>>, ServerError> {
    blocking(server, move |server| {
        server.retrieve(&request.terms, request.limit, &request.params)
    })
    .await
}

async fn status(State(server): State<Shared>) -> Result<Json<Status>, ServerError> {
    blocking(server, |server| {
        Ok(Status {
            results_time: server.committed_results_time()?,
        })
    })
    .await
}

/// Commits every `period` until a commit fails, and returns why.
async fn commit_periodically(server: Shared, period: Duration) -> anyhow::Error {
    let mut interval = tokio::time::interval(period);
    loop {
        interval.tick().await;
        let committing = Arc::clone(&server);
        match tokio::task::spawn_blocking(move || committing.commit()).await {
            Ok(Ok(())) => {}
            Ok(Err(error)) => return error,
            Err(error) => return error.into(),
        }
    }
}

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    let cli = Cli::parse();
    let opened = if cli.random_reads {
        open_index_for_random_reads(&cli.directory)?
    } else {
        open_index(&cli.directory)?
    };
    let heap_bytes = cli
        .heap_mb
        .checked_mul(1024 * 1024)
        .context("--heap-mb is too big")?;
    let server = Arc::new(IndexServer::new(&opened, cli.threads, heap_bytes)?);
    let committer = tokio::spawn(commit_periodically(
        Arc::clone(&server),
        Duration::from_secs(cli.commit_seconds.get()),
    ));

    let app = Router::new()
        .route("/index", post(index))
        .route("/purge", post(purge))
        .route("/retrieve", post(retrieve))
        .route("/status", get(status))
        .layer(DefaultBodyLimit::max(MAX_BODY_BYTES))
        .with_state(Arc::clone(&server));
    let mut interrupt = signal(SignalKind::interrupt())?;
    let mut terminate = signal(SignalKind::terminate())?;
    let listener = tokio::net::TcpListener::bind(cli.listen).await?;
    eprintln!("Serving {} on {}", cli.directory.display(), cli.listen);
    let serving = axum::serve(listener, app).with_graceful_shutdown(async move {
        tokio::select! {
            _ = interrupt.recv() => {}
            _ = terminate.recv() => {}
        }
    });
    tokio::select! {
        stopped = serving => stopped?,
        error = committer => return Err(error?.context("Stopped because a commit failed")),
    }
    tokio::task::spawn_blocking(move || server.commit()).await??;
    eprintln!("Committed and stopped");
    Ok(())
}
