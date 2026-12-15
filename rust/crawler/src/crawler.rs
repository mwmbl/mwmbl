use anyhow::bail;
use mwmbl_core::blacklist_providers::BlacklistProvider;
use reqwest::{Client, header, redirect::Policy};
use serde_json::Value;
use std::{
    cmp::{max, min},
    collections::VecDeque,
    path::Path,
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    },
    time::Duration,
};
use tokio::{
    spawn,
    sync::{RwLock, Semaphore},
    time::{Instant, sleep, sleep_until},
};

use crate::{
    CrawlerParams,
    allowed_domains::{AllowedDomains, AllowedDomainsBlacklist},
    batch::{PostResultsResponse, SendResult, SendResults},
    bloomdb::BloomDatabase,
    constants::{
        ALLOWED_DOMAINS_FILE, API_PRODUCT, MAX_DOMAIN_DELAY, MAX_DROPPED_PAGES_REPORTED,
        MAX_SUBMIT_QUEUE_SIZE, PROJECT_URL, READ_TIMEOUT, SEND_TIMEOUT, SUBMIT_BATCH_SIZE,
        UPGRADE_REQUIRED_WAIT,
    },
    curated_domains::{CuratedDomains, DefaultBlackList, get_default_blacklist_provider},
    path_creation::{get_device_name, healthcheck},
    retrieve::{CrawlResult, crawl},
    robots::RobotCache,
    ssrf::PublicAddressResolver,
    url_queue::SharedURLQueue,
};

#[derive(Clone)]
pub struct Crawler<T: BlacklistProvider = AllowedDomainsBlacklist<DefaultBlackList>> {
    url_queue: SharedURLQueue<T>,
    blacklist: T,
    username: Arc<RwLock<Option<String>>>,
    params: Arc<CrawlerParams>,
    robots_cache: RobotCache,
    domainlinkdb: Arc<BloomDatabase>,
    crawl_semaphore: Arc<Semaphore>,
    submit_semaphore: Arc<Semaphore>,
    to_submit: Arc<RwLock<VecDeque<SendResult>>>,
    submit_paused_until: Arc<RwLock<Option<Instant>>>,
    count: Arc<AtomicUsize>,
    dropped_pages: Arc<AtomicUsize>,
    device_name: String,
}

#[derive(Debug)]
enum Submission {
    Accepted,
    /// The server's explanation of why it wants a newer crawler.
    UpgradeRequired(String),
}

async fn post_results(
    client: &reqwest::Client,
    remote_server: &str,
    results: &SendResults,
) -> anyhow::Result<Submission> {
    let response = client
        .post(format!("{remote_server}/api/v1/crawler/results"))
        .json(results)
        .send()
        .await;

    let Ok(response) = response else {
        bail!("Error in sending result, error {response:#?}");
    };
    let code = response.status();
    if code == 426 {
        return Ok(Submission::UpgradeRequired(response.text().await?));
    }
    let Ok(response) = response.error_for_status() else {
        bail!("Error in sending result, error code: {code}");
    };
    if response.json::<PostResultsResponse>().await.is_err() {
        bail!("Error in parsing PostResultsResponse");
    }
    Ok(Submission::Accepted)
}

/// Posts `results` with the pages dropped since the last submission, at most what the
/// server takes in one. The server records the count before indexing, so it is kept for the
/// next submission only when the server turned this one away for being too old. A failed
/// submission's own pages are lost with it, so they count as dropped too.
///
/// # Errors
///
/// Fails if the request can't be sent, or the server answers with an error status other
/// than 426 or a body that doesn't parse.
async fn post_results_with_dropped_pages(
    client: &reqwest::Client,
    remote_server: &str,
    results: Vec<SendResult>,
    device_name: &str,
    dropped_pages: &AtomicUsize,
) -> anyhow::Result<Submission> {
    let dropped = dropped_pages.swap(0, Ordering::Relaxed);
    let reported = dropped.min(MAX_DROPPED_PAGES_REPORTED);
    dropped_pages.fetch_add(dropped - reported, Ordering::Relaxed);
    let num_results = results.len();
    let results = SendResults::new(
        results,
        Some(env!("CARGO_PKG_VERSION").to_owned()),
        Some(device_name.to_owned()),
        reported,
    );
    let submission = post_results(client, remote_server, &results).await;
    match submission {
        Ok(Submission::Accepted) => {}
        Ok(Submission::UpgradeRequired(_)) => {
            dropped_pages.fetch_add(reported, Ordering::Relaxed);
        }
        Err(_) => {
            dropped_pages.fetch_add(num_results, Ordering::Relaxed);
        }
    }
    submission
}

impl Crawler {
    pub async fn new(params: CrawlerParams) -> anyhow::Result<Crawler> {
        let username = Arc::new(RwLock::new(None));
        let curated_domains = CuratedDomains::new(&params.remote_server);
        let allowed_domains = AllowedDomains::load(Path::new(ALLOWED_DOMAINS_FILE))?;
        match &allowed_domains {
            Some(allowed) => println!(
                "Only crawling the {} domains in {ALLOWED_DOMAINS_FILE}.",
                allowed.domains().len()
            ),
            None => println!("No {ALLOWED_DOMAINS_FILE}, crawling every domain."),
        }
        let default_blacklist = get_default_blacklist_provider(curated_domains.clone()).await?;
        let blacklist = AllowedDomainsBlacklist::new(default_blacklist, allowed_domains.clone());
        let url_queue = SharedURLQueue::new(blacklist.clone(), curated_domains, allowed_domains);
        let domainlinkdb = BloomDatabase::new(&params.home).await?;
        let device_name = get_device_name(&params.home, params.device_name.clone()).await;

        Ok(Crawler {
            url_queue,
            blacklist,
            username,
            robots_cache: RobotCache::new(),
            crawl_semaphore: Arc::new(Semaphore::new(params.max_crawl_task)),
            submit_semaphore: Arc::new(Semaphore::new(params.max_submit_task)),
            params: Arc::new(params),
            domainlinkdb,
            count: Arc::new(AtomicUsize::new(0)),
            dropped_pages: Arc::new(AtomicUsize::new(0)),
            to_submit: Arc::new(RwLock::new(VecDeque::new())),
            submit_paused_until: Arc::new(RwLock::new(None)),
            device_name,
        })
    }

    fn get_client(&self) -> anyhow::Result<reqwest::Client> {
        Ok(reqwest::Client::builder()
            .brotli(true)
            .deflate(true)
            .gzip(true)
            .zstd(true)
            .read_timeout(READ_TIMEOUT)
            .user_agent(self.crawl_user_agent())
            // fetch follows redirects itself, to check each one against the blacklist.
            .redirect(Policy::none())
            .dns_resolver(PublicAddressResolver::system()?)
            .build()?)
    }

    pub async fn run(&mut self) -> anyhow::Result<()> {
        let client = self.get_client()?;
        let start = Instant::now();
        let delay = Duration::from_secs_f32(self.params.crawl_delay_seconds);

        self.send_to_remote().await?;

        loop {
            let loop_start = Instant::now();
            let permit = self.crawl_semaphore.clone().acquire_owned().await?;
            let cache = self.robots_cache.clone();
            let crawl_client = client.clone();
            let blacklist = self.blacklist.clone();
            #[cfg(feature = "servo")]
            let user_agent = self.crawl_user_agent();
            let mut url_queue = self.url_queue.clone();
            let db = self.domainlinkdb.clone();
            let to_submit = self.to_submit.clone();
            let count = self.count.clone();
            let dropped_pages = self.dropped_pages.clone();
            let submit_paused_until = self.submit_paused_until.clone();

            spawn(async move {
                let url = url_queue.get_url().await;
                let permit = permit;
                let (url, result) = crawl(
                    url,
                    cache.clone(),
                    crawl_client,
                    &blacklist,
                    #[cfg(feature = "servo")]
                    user_agent,
                )
                .await;

                drop(permit);

                let (resolved_domain, status) = result.get_resolved_info();

                if let Some(domain) = url.url().domain() {
                    let time_a = cache.domain_delay(status, domain).await;
                    let time_b = if let Some(resolved_domain) = resolved_domain
                        && resolved_domain != domain
                    {
                        cache.domain_delay(status, resolved_domain).await
                    } else {
                        Duration::ZERO
                    };
                    let time = max(time_a, time_b);
                    let time = min(MAX_DOMAIN_DELAY, time);
                    url.release_after_delay(resolved_domain, time);
                }

                url_queue.record_url_in_database(db, &result).await;

                if let CrawlResult::CrawlContent(result) = result {
                    let mut lock = to_submit.write().await;
                    let count = count.fetch_add(1, Ordering::SeqCst);
                    println!(
                        "speed: {}/s | queue {} | crawled {}",
                        ((count as u64) + 1) / (1 + start.elapsed().as_secs()),
                        lock.len(),
                        result.url.as_str(),
                    );
                    lock.push_back(result.to_send_result());
                    let dropped = lock.len() > MAX_SUBMIT_QUEUE_SIZE;
                    if dropped {
                        lock.pop_front();
                    }
                    drop(lock);
                    // Pages dropped while paused for an upgrade say nothing about whether the
                    // server keeps up, so they aren't reported.
                    if dropped
                        && (*submit_paused_until.read().await)
                            .is_none_or(|until| until <= Instant::now())
                    {
                        dropped_pages.fetch_add(1, Ordering::Relaxed);
                    }
                }
            });
            if let Some(delay_left) = delay.checked_sub(loop_start.elapsed()) {
                sleep(delay_left).await;
            }
        }
    }

    fn crawl_user_agent(&self) -> String {
        format!(
            "{API_PRODUCT} (https://github.com/mwmbl/mwmbl/ contact {})",
            self.params.contact_info
        )
    }

    pub fn api_user_agent(username: Option<&String>) -> String {
        let identity = if let Some(username) = username {
            format!("+{}; user {}", PROJECT_URL, urlencoding::encode(username))
        } else {
            format!("+{PROJECT_URL}")
        };
        format!("{API_PRODUCT} ({identity})")
    }

    pub async fn send_to_remote(&self) -> anyhow::Result<()> {
        let clone = self.clone();
        let semaphore = self.submit_semaphore.clone();
        let to_submit = self.to_submit.clone();
        let submit_paused_until = self.submit_paused_until.clone();

        let client = clone.get_send_client().await?;
        spawn(async move {
            loop {
                // Documents keep queueing (up to MAX_SUBMIT_QUEUE_SIZE) while paused, so the
                // newest are sent once the pause is over rather than drained into rejections.
                let paused_until = *submit_paused_until.read().await;
                if let Some(paused_until) = paused_until
                    && paused_until > Instant::now()
                {
                    sleep_until(paused_until).await;
                    continue;
                }
                let mut lock = to_submit.write().await;
                if lock.len() >= SUBMIT_BATCH_SIZE {
                    let docs: Vec<SendResult> = lock.drain(0..SUBMIT_BATCH_SIZE).collect();
                    drop(lock);

                    let Ok(permit) = semaphore.clone().acquire_owned().await else {
                        eprintln!("Could not aquire permit for indexing");
                        continue;
                    };
                    let clone = clone.clone();
                    let client = client.clone();
                    spawn(async move {
                        println!("Sending results.");
                        if let Err(err) = clone.send_to_remote_batch(docs, client).await {
                            eprintln!("Error during indexing : {err}");
                        }
                        drop(permit);
                    });
                } else {
                    drop(lock);
                    sleep(Duration::from_secs(1)).await;
                }
            }
        });
        Ok(())
    }

    async fn send_to_remote_batch(
        &self,
        docs: Vec<SendResult>,
        client: Client,
    ) -> anyhow::Result<()> {
        let submission = post_results_with_dropped_pages(
            &client,
            &self.params.remote_server,
            docs,
            &self.device_name,
            &self.dropped_pages,
        )
        .await?;
        if let Submission::UpgradeRequired(message) = submission {
            // Waiting gives an external updater (compose timer, systemd timer) time to
            // replace this crawler, where retrying every batch would hammer the server.
            *self.submit_paused_until.write().await = Some(Instant::now() + UPGRADE_REQUIRED_WAIT);
            bail!(
                "The server requires a newer crawler: {message} Pausing submission for {} \
                 seconds instead of sending results the server would reject.",
                UPGRADE_REQUIRED_WAIT.as_secs()
            );
        }
        if healthcheck(&self.params.home).await.is_err() {
            eprintln!("Failed to update healthfile");
        }
        println!("Results sendt.");
        Ok(())
    }

    async fn get_send_client(&self) -> anyhow::Result<reqwest::Client> {
        let mut headers = header::HeaderMap::new();
        let Ok(mut auth_value) = header::HeaderValue::from_str(&self.params.api_key) else {
            bail!("Invalid api key header");
        };
        auth_value.set_sensitive(true);
        headers.insert("X-API-Key", auth_value);

        let client = reqwest::Client::builder()
            .brotli(true)
            .deflate(true)
            .gzip(true)
            .zstd(true)
            .timeout(SEND_TIMEOUT)
            .default_headers(headers)
            .user_agent(Self::api_user_agent(self.fetch_username().await.as_ref()))
            .build()?;
        Ok(client)
    }

    pub async fn fetch_username(&self) -> Option<String> {
        if let Some(username) = self.username.read().await.clone() {
            return Some(username);
        }
        let Ok(response) = reqwest::Client::default()
            .get(format!(
                "{}/api/v1/platform/user",
                self.params.remote_server
            ))
            .header("User-Agent", Self::api_user_agent(None))
            .header("X-API-Key", &self.params.api_key)
            .timeout(Duration::from_secs(10))
            .send()
            .await
        else {
            return None;
        };

        let Ok(response) = response.error_for_status() else {
            return None;
        };

        let Ok(response) = response.json::<Value>().await else {
            return None;
        };
        match response {
            Value::Object(map) => match map.get("username") {
                Some(Value::String(s)) => {
                    Some(self.username.write().await.insert(s.to_owned()).to_owned())
                }
                _ => None,
            },
            _ => None,
        }
    }
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::{AtomicUsize, Ordering};

    use super::{Crawler, Submission, post_results, post_results_with_dropped_pages};
    use crate::{
        batch::{SendResult, SendResults},
        constants::MAX_DROPPED_PAGES_REPORTED,
        test_support::{TestServer, client, text},
    };

    async fn post_with_dropped_pages(
        status: u16,
        body: &str,
        dropped_pages: &AtomicUsize,
    ) -> anyhow::Result<Submission> {
        let server = TestServer::start(vec![("/api/v1/crawler/results", text(status, body))]).await;
        let remote_server = server.url("").as_str().trim_end_matches('/').to_owned();
        let results = vec![SendResult::new("https://example.com/", "Example", "An example.", 0); 2];
        post_results_with_dropped_pages(
            &client(),
            &remote_server,
            results,
            "blue-heron",
            dropped_pages,
        )
        .await
    }

    #[tokio::test]
    async fn an_accepted_submission_reports_the_dropped_pages() {
        let dropped_pages = AtomicUsize::new(7);

        let submission =
            post_with_dropped_pages(200, r#"{"status": "ok", "url": null}"#, &dropped_pages).await;

        assert!(
            matches!(submission, Ok(Submission::Accepted)),
            "{submission:?}"
        );
        assert_eq!(dropped_pages.load(Ordering::Relaxed), 0);
    }

    #[tokio::test]
    async fn a_failed_submission_counts_its_own_pages_as_dropped() {
        let dropped_pages = AtomicUsize::new(7);

        let submission = post_with_dropped_pages(503, "unavailable", &dropped_pages).await;

        assert!(submission.is_err(), "{submission:?}");
        assert_eq!(dropped_pages.load(Ordering::Relaxed), 2);
    }

    #[tokio::test]
    async fn a_submission_too_old_to_be_taken_keeps_the_dropped_pages() {
        let dropped_pages = AtomicUsize::new(7);

        let submission = post_with_dropped_pages(426, "too old", &dropped_pages).await;

        assert!(
            matches!(submission, Ok(Submission::UpgradeRequired(_))),
            "{submission:?}"
        );
        assert_eq!(dropped_pages.load(Ordering::Relaxed), 7);
    }

    #[tokio::test]
    async fn pages_above_the_servers_limit_wait_for_the_next_submission() {
        let dropped_pages = AtomicUsize::new(MAX_DROPPED_PAGES_REPORTED + 5);

        let submission =
            post_with_dropped_pages(200, r#"{"status": "ok", "url": null}"#, &dropped_pages).await;

        assert!(
            matches!(submission, Ok(Submission::Accepted)),
            "{submission:?}"
        );
        assert_eq!(dropped_pages.load(Ordering::Relaxed), 5);
    }

    #[tokio::test]
    async fn an_upgrade_required_response_is_reported_with_the_servers_message() {
        let server = TestServer::start(vec![(
            "/api/v1/crawler/results",
            text(426, "Crawler 2.0.0 is too old, please upgrade."),
        )])
        .await;
        let remote_server = server.url("").as_str().trim_end_matches('/').to_owned();
        let results = SendResults::new(Vec::new(), None, None, 0);

        let submission = post_results(&client(), &remote_server, &results)
            .await
            .unwrap();

        assert!(
            matches!(&submission, Submission::UpgradeRequired(message) if message == "Crawler 2.0.0 is too old, please upgrade."),
            "{submission:?}"
        );
    }

    #[test]
    fn the_api_user_agent_names_the_version_and_the_url_encoded_username() {
        let version = env!("CARGO_PKG_VERSION");
        assert_eq!(
            Crawler::api_user_agent(None),
            format!("mwmbl-crawler/{version} (+https://github.com/mwmbl/mwmbl)")
        );
        assert_eq!(
            Crawler::api_user_agent(Some(&"jo bloggs".to_owned())),
            format!("mwmbl-crawler/{version} (+https://github.com/mwmbl/mwmbl; user jo%20bloggs)")
        );
    }
}
