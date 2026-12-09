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
//! mwmbl-index-server SOCKET_PATH INDEX_PATH NUM_THREADS [--term-idf PATH]
//! ```

use std::path::PathBuf;

use clap::Parser;
use mwmbl_core::top_terms::TermIdf;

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
    /// The table `mwmbl-build-term-idf` built, to file documents under their top terms
    #[arg(long)]
    term_idf: Option<PathBuf>,
}

fn main() -> anyhow::Result<()> {
    let cli = Cli::parse();
    let term_idf = cli.term_idf.map(|path| TermIdf::load(&path)).transpose()?;
    index_server::run(&cli.socket_path, &cli.index_path, cli.num_threads, term_idf)
}
