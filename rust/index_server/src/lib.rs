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
//! The index server: the only writer to the server's index files. Clients send it
//! operations over HTTP on a Unix socket, and each index's owner threads apply them, so no
//! client ever does a read-modify-write of a page itself.

pub mod api;

use std::{
    collections::HashMap,
    fs,
    io::ErrorKind,
    path::{Path, PathBuf},
    sync::Arc,
};

use anyhow::{Context, bail};
use futures_util::FutureExt;
use mwmbl_core::indexer::TinyIndex;
use tokio::{
    net::UnixListener,
    signal::unix::{SignalKind, signal},
    sync::oneshot,
};

/// Serves the indexes at `index_paths`, named by their keys, on `socket_path` until
/// `shutdown` completes, and then until every request already received has been answered.
///
/// The socket is bound at once, and requests wait until the server holds the indexes'
/// locks. During a deploy the server being replaced keeps them until it has applied its
/// last writes and exits, and the new one takes over its queue without failing a request.
/// If `shutdown` completes before the locks are held, the waiting requests fail.
///
/// # Errors
///
/// Fails if the socket can't be bound, an index can't be opened, or serving fails.
pub async fn serve(
    socket_path: &Path,
    index_paths: &[(String, PathBuf)],
    num_threads: usize,
    shutdown: impl Future<Output = ()> + Send + 'static,
) -> anyhow::Result<()> {
    let listener = bind(socket_path)?;
    let (opened, indexes) = oneshot::channel();
    let shutdown = shutdown.shared();
    let serving = async {
        axum::serve(listener, api::router(indexes.shared()))
            .with_graceful_shutdown(shutdown.clone())
            .await
            .context("The index server failed")
    };
    let opening = async {
        tokio::select! {
            indexes = open_indexes(index_paths, num_threads) => {
                let indexes = Arc::new(indexes?);
                if opened.send(Arc::clone(&indexes)).is_err() {
                    bail!("The index server stopped before its indexes were open");
                }
                Ok(Some(indexes))
            }
            () = shutdown.clone() => {
                // Fails the requests waiting for the indexes.
                drop(opened);
                Ok(None)
            }
        }
    };
    let ((), indexes) = tokio::try_join!(serving, opening)?;
    // Dropping the last handle to an index joins its owner threads, which would block a
    // runtime thread.
    tokio::task::spawn_blocking(move || drop(indexes))
        .await
        .context("Could not close the indexes")
}

async fn open_indexes(
    index_paths: &[(String, PathBuf)],
    num_threads: usize,
) -> anyhow::Result<HashMap<String, TinyIndex>> {
    let mut indexes = HashMap::new();
    for (name, path) in index_paths {
        let index = TinyIndex::open_when_unlocked(path, num_threads)
            .await
            .with_context(|| format!("Could not open the {name} index"))?;
        indexes.insert(name.clone(), index);
    }
    Ok(indexes)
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
    index_paths: &[(String, PathBuf)],
    num_threads: usize,
) -> anyhow::Result<()> {
    let runtime = tokio::runtime::Runtime::new().context("Could not start a runtime")?;
    let served = runtime.block_on(async {
        let mut terminate = signal(SignalKind::terminate()).context("Could not handle SIGTERM")?;
        let shutdown = async move {
            terminate.recv().await;
        };
        serve(socket_path, index_paths, num_threads, shutdown).await
    });
    // A server stopped before it got its locks is still blocked waiting for one, so don't
    // wait for that.
    runtime.shutdown_background();
    served
}
