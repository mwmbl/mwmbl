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

use clap::{
    CommandFactory, FromArgMatches, Parser, ValueEnum, builder::StyledStr, clap_derive::Args,
};
use itertools::Itertools;
use std::path::PathBuf;

use crate::crawler::Crawler;

#[derive(Debug, Parser)] // requires `derive` feature
#[command(name = "crawler")]
#[command(bin_name = "crawler")]
#[command(version, about = "mwmbl crawler, rust implementation", long_about = None)]
struct Cli {
    #[arg(value_enum, env = "CRAWL_SPEED_PRESET", long)]
    preset: Option<Presets>,
    #[command(flatten)]
    crawler_params: CrawlerParams,
    #[command(flatten)]
    perf_params: PerformanceOverrides,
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
    /// The Mwmbl API the crawler submits results to and reads curated domains from.
    #[arg(
        env = "MWMBL_REMOTE_SERVER",
        long,
        default_value = "https://api.mwmbl.org"
    )]
    remote_server: String,
    /// user home directory, used to derive data path
    #[arg(env = "HOME", long)]
    home: PathBuf,
}

#[derive(Debug, Clone, Args)]
pub struct PerformanceParams {
    use_current_thread: bool,
    crawler_workers: usize,
    blocking_workers: usize,
    crawl_delay_seconds: f32,
    max_submit_task: usize,
    max_crawl_task: usize,
}

impl std::fmt::Display for PerformanceParams {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        if self.use_current_thread {
            writeln!(
                f,
                "- single core (CRAWL_THREADS and BLOCKING_THREADS ignored)"
            )?;
        } else {
            writeln!(f, "- CRAWL_THREADS: {}", self.crawler_workers)?;
            writeln!(f, "- BLOCKING_THREADS: {}", self.blocking_workers)?;
        }
        writeln!(f, "- CRAWL_DELAY_SECONDS: {}", self.crawl_delay_seconds)?;
        writeln!(f, "- SUBMIT_MAX_TASKS: {}", self.max_submit_task)?;
        writeln!(f, "- CRAWL_MAX_TASKS: {}", self.max_crawl_task)
    }
}

#[derive(Debug, Clone, Args)]
pub struct PerformanceOverrides {
    /// number of async workers
    #[arg(env = "CRAWL_THREADS", long)]
    crawler_workers: Option<usize>,
    /// number of blocking workers (used for html parsing)
    #[arg(env = "BLOCKING_THREADS", long)]
    blocking_workers: Option<usize>,
    /// Seconds to wait between starting one fetch and the next. Each
    /// domain is also limited to the Crawl-delay its robots.txt asks for, or 5 seconds.
    #[arg(env = "CRAWL_DELAY_SECONDS", long, value_parser = parse_postive_f32)]
    crawl_delay_seconds: Option<f32>,
    /// maximum amount of simultaneous indexing task that can run at any point.
    #[arg(env = "SUBMIT_MAX_TASKS", long)]
    max_submit_task: Option<usize>,
    /// maximum amount of simultaneous crawling task that can run at any point.
    #[arg(env = "CRAWL_MAX_TASKS", long)]
    max_crawl_task: Option<usize>,
}

#[derive(ValueEnum, Clone, Debug, Default)]
pub enum Presets {
    Slow,
    #[default]
    Medium,
    /// hello
    Fast,
    /// hello2
    UtlraFast,
    /// hello6
    SingleThreadFast,
}

impl Presets {
    fn help(&self) -> &'static str {
        match self {
            Presets::Slow => "Use when ressources are limited",
            Presets::Medium => {
                "[default] Use with smaller server that share ressources with others services"
            }
            Presets::Fast => "Use on beefy machine when you have ressources to spare",
            Presets::UtlraFast => {
                "Use on dedicated machines, it will try to use everything it can to crawl as fast as possible"
            }
            Presets::SingleThreadFast => {
                "[Special] Use when you only want to use a single core but go as fast as possible with it.\nReduced RAM usage, no limit on network usage."
            }
        }
    }

    #[must_use]
    pub fn default_performance_values(&self) -> PerformanceParams {
        let num_cpu = std::thread::available_parallelism().map_or(16, std::num::NonZero::get);
        match self {
            Presets::Slow => PerformanceParams {
                crawler_workers: 1,
                blocking_workers: 1,
                crawl_delay_seconds: 0.25,
                max_submit_task: 4,
                max_crawl_task: 16,
                use_current_thread: false,
            },
            Presets::Medium => PerformanceParams {
                crawler_workers: num_cpu,
                blocking_workers: num_cpu.div_ceil(2),
                crawl_delay_seconds: 0.05,
                max_submit_task: 4,
                max_crawl_task: 32,
                use_current_thread: false,
            },
            Presets::Fast => PerformanceParams {
                crawler_workers: num_cpu,
                blocking_workers: num_cpu,
                crawl_delay_seconds: 0.01,
                max_submit_task: 4,
                max_crawl_task: 128,
                use_current_thread: false,
            },
            Presets::UtlraFast => PerformanceParams {
                crawler_workers: num_cpu,
                blocking_workers: num_cpu,
                crawl_delay_seconds: 0.0,
                max_submit_task: 8,
                max_crawl_task: 512,
                use_current_thread: false,
            },
            Presets::SingleThreadFast => PerformanceParams {
                crawler_workers: 0,
                blocking_workers: 0,
                crawl_delay_seconds: 0.0,
                max_submit_task: 8,
                max_crawl_task: 256,
                use_current_thread: true,
            },
        }
    }

    #[must_use]
    pub fn help_long(&self) -> String {
        let short = self.help();
        let params = self.default_performance_values();
        format!("{short}\n\nDetails:\n{params}")
    }

    #[must_use]
    pub fn augment(cmd: clap::Command) -> clap::Command {
        let (long, short) = Presets::value_variants().iter().fold(
            (
                StyledStr::from("Possible Values:\n"),
                StyledStr::from("Possible Values:\n"),
            ),
            |(mut long, mut short), variant| {
                if let Some(value) = variant.clone().to_possible_value() {
                    long.push_str(&color_print::cformat!(
                        "<s>\t{}</>\n\t\t{}\n",
                        value.get_name(),
                        variant.help_long().lines().join("\n\t\t")
                    ));
                    short.push_str(&color_print::cformat!(
                        "<s>\t{}</>\n\t\t{}\n",
                        value.get_name(),
                        variant.help().lines().join("\n\t\t")
                    ));
                }
                (long, short)
            },
        );
        cmd.mut_arg("preset", |a| {
            a.hide_possible_values(true).help(short).long_help(long)
        })
    }
}

#[must_use]
pub fn load_with_preset(preset: &Presets, overrides: &PerformanceOverrides) -> PerformanceParams {
    let preset = preset.default_performance_values();
    PerformanceParams {
        crawler_workers: overrides.crawler_workers.unwrap_or(preset.crawler_workers),
        blocking_workers: overrides
            .blocking_workers
            .unwrap_or(preset.blocking_workers),
        crawl_delay_seconds: overrides
            .crawl_delay_seconds
            .unwrap_or(preset.crawl_delay_seconds),
        max_submit_task: overrides.max_submit_task.unwrap_or(preset.max_submit_task),
        max_crawl_task: overrides.max_crawl_task.unwrap_or(preset.max_crawl_task),
        use_current_thread: preset.use_current_thread,
    }
}

fn main() -> anyhow::Result<()> {
    let cmd = Presets::augment(Cli::command());
    let cmd = cmd.mut_args(|a| {
        let long = a.get_long().map(std::borrow::ToOwned::to_owned);
        if let Some(long) = long {
            a.alias(long.replace('-', "_"))
        } else {
            a
        }
    });

    #[cfg(feature = "ui")]
    {
        let _ = claui::run(cmd, |matches| {
            let cli = Cli::from_arg_matches(matches);
            if let Ok(cli) = cli {
                let _ = run(cli);
            }
        });
        Ok(())
    }
    #[cfg(not(feature = "ui"))]
    {
        let matches: clap::ArgMatches = cmd.try_get_matches()?;
        let cli = Cli::from_arg_matches(&matches)?;
        run(cli)
    }
}

fn run(args: Cli) -> anyhow::Result<()> {
    let perf_params = load_with_preset(&args.preset.unwrap_or_default(), &args.perf_params);
    let crawler_params = args.crawler_params;

    let mut builder = if perf_params.use_current_thread {
        tokio::runtime::Builder::new_current_thread()
    } else {
        let mut builder = tokio::runtime::Builder::new_multi_thread();
        builder
            .worker_threads(perf_params.crawler_workers)
            .max_blocking_threads(perf_params.blocking_workers);
        builder
    };

    builder
        .enable_all()
        .build()?
        .block_on(async move { tokio_main(crawler_params, perf_params).await })
}

async fn tokio_main(
    crawler_params: CrawlerParams,
    perf_params: PerformanceParams,
) -> anyhow::Result<()> {
    let mut crawler = Crawler::new(crawler_params, perf_params).await?;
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
