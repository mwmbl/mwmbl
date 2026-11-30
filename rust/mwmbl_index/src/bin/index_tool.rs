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
//! Builds the tantivy index from a dump of the `TinyIndex`, streaming end to end:
//!
//! ```sh
//! index-tool fetch "$DUMP_URL" \
//!   | zstd -d \
//!   | index-tool cat --summary-out cat-summary.json \
//!   | LC_ALL=C sort -t$'\t' -k1,1 -S 4G --parallel=4 --batch-size=256 --compress-program=zstd \
//!       -T /big/scratch \
//!   | index-tool load tantivy-index/ --manifest manifest.json --cat-summary cat-summary.json
//! ```
//!
//! where `manifest.json` is the dump's manifest, downloaded from `$DUMP_URL.json`. The large
//! `--batch-size` lets sort merge its ~130 temporary files in one pass.
//!
//! Verification is what makes a failed stage fail the build: `load` commits nothing unless
//! `cat` read the whole dump and every copy it wrote arrived, whatever the pipe's exit
//! status. A page or copy that won't read is skipped and counted rather than failing hours
//! of work.
use std::io::{self, BufReader, BufWriter, Read};
use std::num::NonZeroUsize;
use std::path::{Path, PathBuf};

use anyhow::Context;
use clap::{Parser, Subcommand};
use mwmbl_index::dump::{cat_index, verify_dump};
use mwmbl_index::fetch::fetch;
use mwmbl_index::load::{LoadOptions, LoadSummary, load};

const OUTPUT_BUFFER_BYTES: usize = 16 * 1024 * 1024;

#[derive(Parser)]
#[command(about = "Build the tantivy search index from a dump of the TinyIndex")]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    /// Download a dump to stdout a range at a time, retrying each range.
    Fetch {
        url: String,
        #[arg(long, default_value = "4")]
        concurrency: NonZeroUsize,
    },
    /// Print a `url<TAB>json` line for each copy of a URL in an uncompressed index.
    Cat {
        /// The index file; stdin if not given.
        input: Option<PathBuf>,
        /// Where to write a summary of what was read, for `load` to check.
        #[arg(long)]
        summary_out: Option<PathBuf>,
        /// Stop after this many pages, to try a slice of the index.
        #[arg(long)]
        max_pages: Option<u64>,
    },
    /// Build a new index from `cat`'s lines, sorted by URL, on stdin.
    Load {
        directory: PathBuf,
        /// The dump's manifest.
        #[arg(long)]
        manifest: PathBuf,
        /// The file `cat --summary-out` wrote.
        #[arg(long)]
        cat_summary: PathBuf,
        #[arg(long, default_value_t = 4)]
        threads: usize,
        #[arg(long, default_value_t = 2048)]
        heap_mb: usize,
    },
}

fn main() -> anyhow::Result<()> {
    match Cli::parse().command {
        Command::Fetch { url, concurrency } => {
            fetch(&url, BufWriter::new(io::stdout().lock()), concurrency)
        }
        Command::Cat {
            input,
            summary_out,
            max_pages,
        } => match input {
            Some(path) => {
                let file = std::fs::File::open(&path)
                    .with_context(|| format!("Could not open {}", path.display()))?;
                cat(file, summary_out.as_deref(), max_pages)
            }
            None => cat(io::stdin(), summary_out.as_deref(), max_pages),
        },
        Command::Load {
            directory,
            manifest,
            cat_summary,
            threads,
            heap_mb,
        } => {
            std::fs::create_dir_all(&directory)
                .with_context(|| format!("Could not create {}", directory.display()))?;
            let options = LoadOptions {
                num_threads: threads,
                heap_bytes: heap_mb
                    .checked_mul(1024 * 1024)
                    .context("--heap-mb is too big")?,
            };
            let verify =
                |summary: &LoadSummary| verify_dump(&manifest, &cat_summary, summary.copies);
            let summary = load(io::stdin().lock(), &directory, &options, verify)?;
            eprintln!("{summary:?}");
            Ok(())
        }
    }
}

fn cat(
    input: impl Read + Send,
    summary_out: Option<&Path>,
    max_pages: Option<u64>,
) -> anyhow::Result<()> {
    // A summary left by an earlier run must not vouch for this one if it fails.
    if let Some(path) = summary_out {
        std::fs::remove_file(path).or_else(|error| match error.kind() {
            io::ErrorKind::NotFound => Ok(()),
            _ => Err(error),
        })?;
    }
    let output = BufWriter::with_capacity(OUTPUT_BUFFER_BYTES, io::stdout());
    let summary = cat_index(BufReader::new(input), output, max_pages)?;
    eprintln!("{summary:?}");
    if let Some(path) = summary_out {
        std::fs::write(path, serde_json::to_vec(&summary)?)
            .with_context(|| format!("Could not write {}", path.display()))?;
    }
    Ok(())
}
