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
mod allowed_domains;
mod batch;
mod bloomdb;
mod constants;
mod crawler;
mod curated_domains;
mod path_creation;
mod retrieve;
mod robots;
mod ssrf;
#[cfg(test)]
mod test_support;
mod url_queue;

use std::path::PathBuf;

use clap::{Args, Parser};

use crate::crawler::Crawler;

#[derive(Debug, Parser)] // requires `derive` feature
#[command(name = "crawler")]
#[command(bin_name = "crawler")]
#[command(version, about = "mwmbl crawler, rust implementation", long_about = None)]
struct Cli {
    #[command(flatten)]
    crawler_params: CrawlerParams,
    /// number of async workers
    #[arg(env = "CRAWL_THREADS", long, default_value = "8")]
    crawler_workers: usize,
    /// number of blocking workers (used for html parsing)
    #[arg(env = "BLOCKING_THREADS", long, default_value = "4")]
    blocking_workers: usize,
}

#[derive(Debug, Clone, Args)]
pub struct CrawlerParams {
    /// API key for mwmbl server
    #[arg(env = "MWMBL_API_KEY", long, required = true)]
    api_key: String,
    /// Contact information configuration - required for responsible crawling
    #[arg(env = "MWMBL_CONTACT_INFO", long, required = true)]
    contact_info: String,
    /// Name this crawler reports itself as, so its owner can tell their crawlers apart in the
    /// devices list. Left unset, a random id is generated on first run and kept in the data
    /// directory. The machine hostname is deliberately never used, as hostnames routinely carry
    /// their owner's real name.
    #[arg(env = "MWMBL_DEVICE_NAME", long, required = false)]
    device_name: Option<String>,
    /// Seconds to wait between starting one fetch and the next. Each
    /// domain is also limited to the Crawl-delay its robots.txt asks for, or 5 seconds.
    #[arg(env = "CRAWL_DELAY_SECONDS", long, default_value = "0.05", value_parser = parse_postive_f32)]
    crawl_delay_seconds: f32,
    /// The Mwmbl API the crawler submits results to and reads curated domains from.
    #[arg(
        env = "MWMBL_REMOTE_SERVER",
        long,
        default_value = "https://api.mwmbl.org"
    )]
    remote_server: String,
    /// maximum amount of simultaneous indexing task that can run at any point.
    #[arg(env = "SUBMIT_MAX_TASKS", long, default_value = "4")]
    max_submit_task: usize,
    /// maximum amount of simultaneous crawling task that can run at any point.
    #[arg(env = "CRAWL_MAX_TASKS", long, default_value = "16")]
    max_crawl_task: usize,
    /// user home directory, used to derive data path
    #[arg(env = "HOME", long)]
    home: PathBuf,
}

fn main() -> anyhow::Result<()> {
    let args = Cli::parse();

    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(args.crawler_workers)
        .enable_all()
        .max_blocking_threads(args.blocking_workers)
        .build()?
        .block_on(async move { tokio_main(args).await })
}

async fn tokio_main(args: Cli) -> anyhow::Result<()> {
    let mut crawler = Crawler::new(args.crawler_params).await?;
    crawler.run().await?;
    Ok(())
}

fn parse_postive_f32(s: &str) -> Result<f32, String> {
    match s.parse() {
        Ok(v) => {
            if v < 0.0 {
                return Err("Value must be positive".to_owned());
            }
            Ok(v)
        }
        Err(e) => Err(e.to_string()),
    }
}
