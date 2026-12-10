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
//! Builds the IDF table the index server picks a document's terms with, from an
//! uncompressed index dump on stdin:
//!
//! ```sh
//! curl -sL "$DUMP_URL" | zstd -dc | mwmbl-build-term-idf term-idf.bin
//! ```

use std::io;
use std::path::PathBuf;

use clap::Parser;
use index_server::term_idf::build_table;

#[derive(Parser)]
struct Cli {
    /// The file to write the table to
    output: PathBuf,
}

fn main() -> anyhow::Result<()> {
    let cli = Cli::parse();
    build_table(io::stdin().lock())?.save(&cli.output)
}
