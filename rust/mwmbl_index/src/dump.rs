//! Reading a `TinyIndex` file as a stream, as `zstd -d` gives a dump of one: the copy of
//! each URL on each page, as one `url<TAB>json` line apiece.

use std::io::{Read, Write};
use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc;
use std::thread;

use anyhow::{Context, bail};
use mwmbl_core::constants::METADATA_CONSTANT;
use mwmbl_core::index::decompress_page;
use mwmbl_core::indexer::{Document, DocumentSource};
use rayon::iter::{ParallelBridge, ParallelIterator};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};

use crate::copies::StoredCopy;

const METADATA_SIZE: usize = 4096;
/// Pages are 4 KB; anything much bigger is a corrupt header, which mustn't decide how much
/// to allocate.
const MAX_PAGE_SIZE: usize = 64 * 1024;
/// Where the state sits in a document written as a tuple, as in `Document.as_tuple`.
const STATE_INDEX: usize = 5;
/// Pages handed to a worker at a time: 4 MB of a 4 KB-page index.
const PAGES_PER_CHUNK: u64 = 1024;

#[derive(Deserialize)]
struct IndexMetadata {
    page_size: usize,
    num_pages: u64,
}

/// The size and SHA-256 of a whole index file, as a dump's manifest records them.
#[derive(Serialize, Deserialize, Debug, PartialEq, Eq)]
pub struct Checksum {
    pub size: u64,
    pub sha256: String,
}

/// What `cat` read, which `load` checks against the dump's manifest and what it loaded.
#[derive(Serialize, Deserialize, Debug, Default)]
pub struct CatSummary {
    pub pages: u64,
    /// The copies written out.
    pub copies: u64,
    /// Pages that would not decode.
    pub unreadable_pages: u64,
    /// Copies that won't parse, whose URL holds a tab or newline, which would corrupt the
    /// stream, or which are widgets, which `index_widgets` writes afresh.
    pub skipped_copies: u64,
    /// `None` when only some of the pages were read.
    pub checksum: Option<Checksum>,
}

#[derive(Default)]
struct Counters {
    copies: AtomicU64,
    unreadable_pages: AtomicU64,
    skipped_copies: AtomicU64,
}

/// Writes a line to `output` for each document on the pages of the index read from `input`,
/// in no particular order, and returns what it read. It stops after `max_pages` if given.
///
/// # Errors
///
/// Fails if `input` isn't an index, or ends before the pages its metadata promises, or if
/// writing fails. A page that won't decode is reported and skipped.
pub fn cat_index(
    mut input: impl Read + Send,
    mut output: impl Write,
    max_pages: Option<u64>,
) -> anyhow::Result<CatSummary> {
    let mut metadata_bytes = vec![0u8; METADATA_SIZE];
    input
        .read_exact(&mut metadata_bytes)
        .context("Could not read the index metadata")?;
    let metadata = parse_metadata(&metadata_bytes)?;
    let mut sha256 = Sha256::new();
    sha256.update(&metadata_bytes);

    let pages_to_read = max_pages.map_or(metadata.num_pages, |max| max.min(metadata.num_pages));
    let page_size = metadata.page_size;
    let size = pages_to_read
        .checked_mul(page_size as u64)
        .and_then(|pages_size| pages_size.checked_add(METADATA_SIZE as u64))
        .context("The index metadata gives an impossible size")?;
    let mut pages_read: u64 = 0;
    let chunks = std::iter::from_fn(|| {
        let remaining = pages_to_read - pages_read;
        if remaining == 0 {
            return None;
        }
        let num_pages = remaining.min(PAGES_PER_CHUNK);
        let first_page = pages_read;
        pages_read += num_pages;
        Some(
            read_chunk(&mut input, num_pages, page_size, &mut sha256)
                .map(|chunk| (first_page, chunk)),
        )
    });
    let counters = Counters::default();
    // The workers decode chunks in parallel and send their lines here, to be written by this
    // thread alone.
    let (sender, receiver) = mpsc::sync_channel(rayon::current_num_threads());
    thread::scope(|scope| {
        scope.spawn(|| {
            // A send fails only once this thread has stopped writing, with its own error, so
            // the workers just stop.
            chunks
                .par_bridge()
                .try_for_each_with(sender, |sender, chunk| {
                    let lines = chunk.and_then(|(first_page, chunk)| {
                        chunk_lines(first_page, &chunk, page_size, &counters)
                    });
                    sender.send(lines)
                })
        });
        for lines in receiver {
            output
                .write_all(&lines?)
                .context("Could not write output")?;
        }
        output.flush().context("Could not flush output")
    })?;

    let read_all = pages_to_read == metadata.num_pages;
    Ok(CatSummary {
        pages: pages_to_read,
        copies: counters.copies.into_inner(),
        unreadable_pages: counters.unreadable_pages.into_inner(),
        skipped_copies: counters.skipped_copies.into_inner(),
        checksum: read_all.then(|| Checksum {
            size,
            sha256: format!("{:x}", sha256.finalize()),
        }),
    })
}

fn read_chunk(
    input: &mut impl Read,
    num_pages: u64,
    page_size: usize,
    sha256: &mut Sha256,
) -> anyhow::Result<Vec<u8>> {
    let chunk_size = usize::try_from(num_pages)?
        .checked_mul(page_size)
        .context("A chunk is too big")?;
    let mut chunk = vec![0u8; chunk_size];
    input
        .read_exact(&mut chunk)
        .context("The index ended before the pages its metadata promises")?;
    sha256.update(&chunk);
    Ok(chunk)
}

fn parse_metadata(bytes: &[u8]) -> anyhow::Result<IndexMetadata> {
    let Some(rest) = bytes.strip_prefix(METADATA_CONSTANT.as_slice()) else {
        bail!("The input is not an index: it doesn't start with the metadata constant");
    };
    let Some(json) = rest.split(|&byte| byte == 0).next() else {
        bail!("The index metadata is empty");
    };
    let metadata: IndexMetadata =
        serde_json::from_slice(json).context("Could not parse the index metadata")?;
    if !(1..=MAX_PAGE_SIZE).contains(&metadata.page_size) {
        bail!(
            "The index metadata gives a page size of {}",
            metadata.page_size
        );
    }
    Ok(metadata)
}

/// The document `value` holds, ignoring its state as the new index does, so that an old
/// document whose state isn't a number still reads. Python fixes these the same way.
fn parse_document(mut value: Value) -> serde_json::Result<Document> {
    match &mut value {
        Value::Array(items) => {
            if let Some(state) = items.get_mut(STATE_INDEX) {
                *state = Value::Null;
            }
        }
        Value::Object(fields) => {
            fields.remove("state");
        }
        _ => {}
    }
    serde_json::from_value(value)
}

fn read_page(page: &[u8]) -> anyhow::Result<Vec<Value>> {
    let json = decompress_page(page)?;
    // Rare, so it costs nothing to parse those pages twice.
    serde_json::from_slice(&json)
        .or_else(|_| serde_json::from_slice(&replace_lone_surrogates(&json)))
        .context("The page isn't JSON")
}

/// `json` with each escaped UTF-16 surrogate that has no partner replaced by U+FFFD. Python
/// writes them when text is cut in the middle of an emoji, and serde rejects them.
fn replace_lone_surrogates(json: &[u8]) -> Vec<u8> {
    let mut fixed = Vec::with_capacity(json.len());
    let mut rest = json;
    while let Some((&byte, after)) = rest.split_first() {
        fixed.push(byte);
        rest = after;
        if byte != b'\\' {
            continue;
        }
        let Some((&escaped, after)) = rest.split_first() else {
            break;
        };
        fixed.push(escaped);
        rest = after;
        if escaped != b'u' {
            continue;
        }
        let Some((code, after_code)) = split_code(rest) else {
            continue;
        };
        let low = after_code.strip_prefix(b"\\u").and_then(split_code);
        match low {
            Some((low, after_low))
                if (0xD800..=0xDBFF).contains(&code) && (0xDC00..=0xDFFF).contains(&low) =>
            {
                fixed.extend_from_slice(format!(r"{code:04x}\u{low:04x}").as_bytes());
                rest = after_low;
            }
            _ if (0xD800..=0xDFFF).contains(&code) => {
                fixed.extend_from_slice(b"fffd");
                rest = after_code;
            }
            _ => {}
        }
    }
    fixed
}

/// The code of the four hex digits at the start of `bytes`, and the bytes after them.
fn split_code(bytes: &[u8]) -> Option<(u32, &[u8])> {
    let (digits, rest) = bytes.split_first_chunk::<4>()?;
    let code = u32::from_str_radix(std::str::from_utf8(digits).ok()?, 16).ok()?;
    Some((code, rest))
}

fn chunk_lines(
    first_page: u64,
    chunk: &[u8],
    page_size: usize,
    counters: &Counters,
) -> anyhow::Result<Vec<u8>> {
    let mut lines = Vec::with_capacity(chunk.len() * 3);
    for (page_number, page) in (first_page..).zip(chunk.chunks_exact(page_size)) {
        let documents = match read_page(page) {
            Ok(documents) => documents,
            Err(error) => {
                eprintln!("Skipping page {page_number}, which won't decode: {error}");
                counters.unreadable_pages.fetch_add(1, Ordering::Relaxed);
                continue;
            }
        };
        for value in documents {
            let document = match parse_document(value) {
                Ok(document) => document,
                Err(error) => {
                    eprintln!(
                        "Skipping a document on page {page_number} that won't parse: {error}"
                    );
                    counters.skipped_copies.fetch_add(1, Ordering::Relaxed);
                    continue;
                }
            };
            if document.url().contains(['\t', '\n']) {
                eprintln!("Skipping a URL with a tab or newline: {:?}", document.url());
                counters.skipped_copies.fetch_add(1, Ordering::Relaxed);
                continue;
            }
            if document.source() == Some(&DocumentSource::Widget) {
                counters.skipped_copies.fetch_add(1, Ordering::Relaxed);
                continue;
            }
            lines.extend_from_slice(document.url().as_bytes());
            lines.push(b'\t');
            serde_json::to_writer(&mut lines, &StoredCopy::from(&document))?;
            lines.push(b'\n');
            counters.copies.fetch_add(1, Ordering::Relaxed);
        }
    }
    Ok(lines)
}

/// Fails unless the summary `cat` wrote to `summary_path` read the whole dump that `manifest`
/// describes, and wrote out `copies` copies: fewer reach `load` if `sort` stops early.
///
/// # Errors
///
/// Fails if they differ, or either file can't be read.
pub fn verify_dump(manifest: &Path, summary_path: &Path, copies: u64) -> anyhow::Result<()> {
    let manifest_json = std::fs::read(manifest)
        .with_context(|| format!("Could not read the manifest {}", manifest.display()))?;
    let expected: Checksum = serde_json::from_slice(&manifest_json)
        .with_context(|| format!("Could not parse the manifest {}", manifest.display()))?;
    let summary_json = std::fs::read(summary_path)
        .with_context(|| format!("No summary at {}: did cat fail?", summary_path.display()))?;
    let summary: CatSummary = serde_json::from_slice(&summary_json)
        .with_context(|| format!("Could not parse {}", summary_path.display()))?;
    if summary.checksum.as_ref() != Some(&expected) {
        bail!("The dump doesn't match its manifest: read {summary:?}, expected {expected:?}");
    }
    if summary.copies != copies {
        bail!(
            "cat wrote {} copies, but {copies} were loaded",
            summary.copies
        );
    }
    Ok(())
}
