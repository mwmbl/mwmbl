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

use std::env;
use std::io;
use std::path::PathBuf;

use anyhow::Context;
use index_server::term_idf::build_table;

fn main() -> anyhow::Result<()> {
    let output: PathBuf = env::args_os()
        .nth(1)
        .context("Usage: mwmbl-build-term-idf OUTPUT")?
        .into();
    build_table(io::stdin().lock())?.save(&output)
}
