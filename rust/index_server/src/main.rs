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
//! Runs the index server until SIGTERM:
//!
//! ```text
//! mwmbl-index-server SOCKET_PATH INDEX_PATH NUM_THREADS
//! ```

use std::path::PathBuf;

use anyhow::{Context, bail};

fn main() -> anyhow::Result<()> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let [socket_path, index_path, num_threads] = args.as_slice() else {
        bail!("Usage: mwmbl-index-server SOCKET_PATH INDEX_PATH NUM_THREADS");
    };
    let num_threads: usize = num_threads
        .parse()
        .with_context(|| format!("NUM_THREADS must be a number, not '{num_threads}'"))?;
    index_server::run(
        &PathBuf::from(socket_path),
        &PathBuf::from(index_path),
        num_threads,
    )
}
