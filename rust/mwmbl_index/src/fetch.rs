//! Downloading a dump a range at a time, so that a dropped connection hours into a 250 GB
//! download costs one range's retries rather than the whole run. The same as
//! `_RangedObjectReader` in `mwmbl/indexer/dump.py`, but with several ranges in flight.
//! Rayon rather than threads, because a panic in rayon propagates as one, while a joined
//! thread hands it back as an error that would need handling.

use std::io::Write;
use std::num::NonZeroUsize;
use std::thread;
use std::time::Duration;

use anyhow::{Context, bail};
use rayon::iter::{IntoParallelRefIterator, ParallelIterator};
use reqwest::StatusCode;
use reqwest::blocking::Client;
use reqwest::header::{CONTENT_LENGTH, RANGE};

const RANGE_SIZE: u64 = 64 * 1024 * 1024;
const RANGE_ATTEMPTS: u32 = 5;
const RANGE_RETRY: Duration = Duration::from_secs(2);
const RANGE_TIMEOUT: Duration = Duration::from_mins(10);

/// Writes the object at `url` to `output`, downloading `concurrency` ranges at once while
/// the ranges before them are written.
///
/// # Errors
///
/// Fails if the size can't be found, a range fails every attempt, or writing fails.
pub fn fetch(
    url: &str,
    mut output: impl Write + Send,
    concurrency: NonZeroUsize,
) -> anyhow::Result<()> {
    let client = Client::builder().timeout(RANGE_TIMEOUT).build()?;
    let size = object_size(&client, url)?;
    let ranges: Vec<(u64, u64)> = (0..size)
        .step_by(usize::try_from(RANGE_SIZE)?)
        .map(|start| (start, (start + RANGE_SIZE).min(size)))
        .collect();
    let mut downloaded = Vec::new();
    for batch in ranges.chunks(concurrency.get()) {
        let (written, next) = rayon::join(
            || write_ranges(&mut output, &downloaded),
            || {
                batch
                    .par_iter()
                    .map(|&(start, end)| fetch_range(&client, url, start, end))
                    .collect::<anyhow::Result<Vec<_>>>()
            },
        );
        written?;
        downloaded = next?;
    }
    write_ranges(&mut output, &downloaded)?;
    output.flush().context("Could not flush output")
}

fn write_ranges(output: &mut impl Write, ranges: &[impl AsRef<[u8]>]) -> anyhow::Result<()> {
    for range in ranges {
        output
            .write_all(range.as_ref())
            .context("Could not write output")?;
    }
    Ok(())
}

fn object_size(client: &Client, url: &str) -> anyhow::Result<u64> {
    let response = client.head(url).send()?.error_for_status()?;
    let Some(length) = response.headers().get(CONTENT_LENGTH) else {
        bail!("{url} gave no Content-Length");
    };
    let length = length.to_str().context("Content-Length isn't text")?;
    length.parse().context("Content-Length isn't a number")
}

/// Bytes `start` up to `end` of the object, retrying with exponential backoff.
fn fetch_range(
    client: &Client,
    url: &str,
    start: u64,
    end: u64,
) -> anyhow::Result<impl AsRef<[u8]> + Send> {
    let mut attempt = 1;
    loop {
        match try_fetch_range(client, url, start, end) {
            Ok(bytes) => return Ok(bytes),
            Err(error) if attempt < RANGE_ATTEMPTS => {
                eprintln!("Fetching bytes {start}-{end} failed ({error:#}); retrying");
                thread::sleep(RANGE_RETRY * 2u32.pow(attempt - 1));
                attempt += 1;
            }
            Err(error) => return Err(error.context(format!("Could not fetch bytes {start}-{end}"))),
        }
    }
}

fn try_fetch_range(
    client: &Client,
    url: &str,
    start: u64,
    end: u64,
) -> anyhow::Result<impl AsRef<[u8]> + Send> {
    let response = client
        .get(url)
        .header(RANGE, format!("bytes={start}-{}", end - 1))
        .send()?
        .error_for_status()?;
    if response.status() != StatusCode::PARTIAL_CONTENT {
        bail!("Expected a partial response, got {}", response.status());
    }
    let bytes = response.bytes()?;
    if bytes.len() as u64 != end - start {
        bail!("Got {} bytes, expected {}", bytes.len(), end - start);
    }
    Ok(bytes)
}
