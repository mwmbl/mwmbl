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
//! The index server: the only writer to the server's main index. Clients send it
//! operations over HTTP on a Unix socket, and the index's owner threads apply them, so no
//! client ever does a read-modify-write of a page itself.

pub mod api;
pub mod term_idf;

use std::{fs, io::ErrorKind, path::Path, sync::Arc};

use anyhow::{Context, bail};
use futures_util::FutureExt;
use mwmbl_core::{indexer::TinyIndex, top_terms::TermIdf};
use tokio::{
    net::UnixListener,
    signal::unix::{SignalKind, signal},
    sync::oneshot,
};

/// Serves the index at `index_path` on `socket_path` until `shutdown` completes, and then
/// until every request already received has been answered. `/v1/documents` files
/// documents under their `top_terms` given `term_idf`.
///
/// The socket is bound at once, and requests wait until the server holds the index's
/// lock. During a deploy the server being replaced keeps them until it has applied its
/// last writes and exits, and the new one takes over its queue without failing a request.
/// If `shutdown` completes before the lock is held, the waiting requests fail.
///
/// # Errors
///
/// Fails if the socket can't be bound, the index can't be opened, or serving fails.
pub async fn serve(
    socket_path: &Path,
    index_path: &Path,
    num_threads: usize,
    term_idf: Option<TermIdf>,
    shutdown: impl Future<Output = ()> + Send + 'static,
) -> anyhow::Result<()> {
    let listener = bind(socket_path)?;
    let (opened, index) = oneshot::channel();
    let shutdown = shutdown.shared();
    let serving = async {
        axum::serve(listener, api::router(index.shared(), term_idf))
            .with_graceful_shutdown(shutdown.clone())
            .await
            .context("The index server failed")
    };
    let opening = async {
        tokio::select! {
            index = TinyIndex::open_when_unlocked(index_path, num_threads) => {
                let index = Arc::new(index.context("Could not open the index")?);
                if opened.send(Arc::clone(&index)).is_err() {
                    bail!("The index server stopped before its index was open");
                }
                Ok(Some(index))
            }
            () = shutdown.clone() => {
                // Fails the requests waiting for the index.
                drop(opened);
                Ok(None)
            }
        }
    };
    let ((), index) = tokio::try_join!(serving, opening)?;
    // Dropping the last handle to the index joins its owner threads, which would block a
    // runtime thread.
    tokio::task::spawn_blocking(move || drop(index))
        .await
        .context("Could not close the index")
}

/// Binds the socket, replacing one a server this container ran before left behind.
fn bind(socket_path: &Path) -> anyhow::Result<UnixListener> {
    match fs::remove_file(socket_path) {
        Ok(()) => {}
        Err(error) if error.kind() == ErrorKind::NotFound => {}
        Err(error) => return Err(error).context("Could not remove the old index server socket"),
    }
    UnixListener::bind(socket_path).context("Could not bind the socket")
}

/// Runs `serve` on a runtime of its own until the process gets SIGTERM.
///
/// # Errors
///
/// Fails as `serve` does, or if the runtime or the signal handler can't be set up.
pub fn run(
    socket_path: &Path,
    index_path: &Path,
    num_threads: usize,
    term_idf: Option<TermIdf>,
) -> anyhow::Result<()> {
    let runtime = tokio::runtime::Runtime::new().context("Could not start a runtime")?;
    let served = runtime.block_on(async {
        let mut terminate = signal(SignalKind::terminate()).context("Could not handle SIGTERM")?;
        let shutdown = async move {
            terminate.recv().await;
        };
        serve(socket_path, index_path, num_threads, term_idf, shutdown).await
    });
    // A server stopped before it got its locks is still blocked waiting for one, so don't
    // wait for that.
    runtime.shutdown_background();
    served
}
