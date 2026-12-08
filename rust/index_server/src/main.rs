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

use clap::Parser;

#[derive(Debug, Parser)]
#[command(name = "mwmbl-index-server")]
#[command(version, about = "Serves writes to the mwmbl index over a Unix socket", long_about = None)]
struct Cli {
    /// Unix socket to listen on
    socket_path: PathBuf,
    /// The index file to serve
    index_path: PathBuf,
    /// Number of partition owner threads
    num_threads: usize,
}

fn main() -> anyhow::Result<()> {
    let cli = Cli::parse();
    index_server::run(&cli.socket_path, &cli.index_path, cli.num_threads)
}
