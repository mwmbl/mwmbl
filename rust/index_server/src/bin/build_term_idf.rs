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
//! Builds the IDF table the index server picks a document's terms with, from a dump of the
//! index on stdin:
//!
//! ```sh
//! curl -sL "$DUMP_URL" | zstd -dc | mwmbl-build-term-idf term-idf.bin
//! ```
//!
//! Document frequencies change slowly, so rebuilding it with a monthly dump is plenty.

use std::io::{self, BufReader};
use std::path::PathBuf;

use anyhow::Context;
use clap::Parser;
use index_server::term_idf::TermCounts;

#[derive(Debug, Parser)]
#[command(name = "mwmbl-build-term-idf")]
#[command(about = "Builds the term IDF table from an uncompressed index dump on stdin")]
struct Cli {
    /// Where to write the table
    output: PathBuf,
    /// Count one URL in this many. Counting takes memory in proportion to the URLs
    /// counted: about 3.5 GB at 1 in 50 over production's index, and five times that at 1 in
    /// 10. The sample also sets the IDF of terms left out of the table, ln(URLs counted /
    /// min count), so it changes which terms are chosen, not just how precisely.
    #[arg(long, default_value_t = 50)]
    sample_one_in: u64,
    /// Keep the terms in at least this many of the URLs counted
    #[arg(long, default_value_t = 10)]
    min_count: u32,
}

fn main() -> anyhow::Result<()> {
    let cli = Cli::parse();
    let mut counts = TermCounts::new(cli.sample_one_in)?;
    counts.add_index(BufReader::with_capacity(1 << 24, io::stdin().lock()))?;
    let (pages, unreadable_pages) = counts.pages();
    eprintln!(
        "Read {pages} pages, {unreadable_pages} of them unreadable, and counted {} URLs with {} distinct terms",
        counts.num_documents(),
        counts.num_terms()
    );
    let table = counts.into_table(cli.min_count)?;
    let bytes = table.to_bytes()?;
    std::fs::write(&cli.output, &bytes)
        .with_context(|| format!("Could not write {}", cli.output.display()))?;
    eprintln!(
        "Wrote {} terms, {} bytes, to {}",
        table.len(),
        bytes.len(),
        cli.output.display()
    );
    Ok(())
}
