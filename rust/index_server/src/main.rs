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
//! mwmbl-index-server SOCKET_PATH INDEX_PATH NUM_THREADS [--term-idf PATH [--num-terms N]]
//! ```
//!
//! Given an IDF table, `/v1/documents` files each document under its top terms by IDF
//! times field weight, rather than those `tokenize_document` gives.

use std::path::PathBuf;

use anyhow::bail;
use clap::Parser;
use index_server::api::DocumentTerms;
use mwmbl_core::top_terms::{DEFAULT_NUM_TERMS, TermIdf};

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
    /// The IDF table `mwmbl-build-term-idf` built, to file documents under their top terms
    #[arg(long)]
    term_idf: Option<PathBuf>,
    /// How many terms to file each document under, given --term-idf. At least 1
    #[arg(long, default_value_t = DEFAULT_NUM_TERMS)]
    num_terms: usize,
}

fn main() -> anyhow::Result<()> {
    let cli = Cli::parse();
    if cli.num_terms == 0 {
        bail!("--num-terms must be at least 1");
    }
    let terms = match cli.term_idf {
        Some(path) => DocumentTerms::Top {
            idf: TermIdf::load(&path)?,
            count: cli.num_terms,
        },
        None => DocumentTerms::Tokenized,
    };
    index_server::run(&cli.socket_path, &cli.index_path, cli.num_threads, terms)
}
