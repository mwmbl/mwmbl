use anyhow::bail;
use mwmbl_core::{blacklist_providers::BlacklistProvider, indexer::Document};
use rand::RngExt;
use reqwest::{Client, StatusCode, header, redirect::Policy};
use serde_json::Value;
use std::{
    cmp::{max, min},
    collections::VecDeque,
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
    batch::{SendResult, SendResults},
    bloomdb::BloomDatabase,
    constants::{
        API_PRODUCT, DROPPED_REPORT_INTERVAL, MAX_DOMAIN_DELAY, PROJECT_URL, READ_TIMEOUT,
        SEND_TIMEOUT, SERVER_UNAVAILABLE_WAIT_SECONDS, SUBMIT_BATCH_SIZE,
        SUBMIT_QUEUE_BATCHES_PER_TASK, UPGRADE_REQUIRED_WAIT,
    },
    curated_domains::{CuratedDomains, DefaultBlackList, get_default_blacklist_provider},
    path_creation::{get_device_name, healthcheck},
    retrieve::{CrawlResult, crawl},
    robots::RobotCache,
    ssrf::PublicAddressResolver,
    url_queue::SharedURLQueue,
};

#[derive(Clone)]
pub struct Crawler<T: BlacklistProvider = DefaultBlackList> {
    url_queue: SharedURLQueue<T>,
    blacklist: T,
    username: Arc<RwLock<Option<String>>>,
    params: Arc<CrawlerParams>,
    robots_cache: RobotCache,
    domainlinkdb: Arc<BloomDatabase>,
    crawl_semaphore: Arc<Semaphore>,
    submit_semaphore: Arc<Semaphore>,
    to_submit: Arc<RwLock<VecDeque<Document>>>,
    submit_paused_until: Arc<RwLock<Option<Instant>>>,
    count: Arc<AtomicUsize>,
    dropped: Arc<AtomicUsize>,
    max_queue_size: usize,
    device_name: String,
}

#[derive(Debug)]
enum Submission {
    Accepted,
    /// The server's explanation of why it wants a newer crawler.
    UpgradeRequired(String),
    /// The server can't index results for now, and asks for them again later.
    Unavailable,
}

/// Drops the oldest documents beyond `max_size`, returning how many it dropped.
fn drop_oldest(queue: &mut VecDeque<Document>, max_size: usize) -> usize {
    let excess = queue.len().saturating_sub(max_size);
    queue.drain(..excess);
    excess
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
    // Proxies answer 502 and 504 while the server restarts or is overloaded.
    if matches!(
        code,
        StatusCode::BAD_GATEWAY | StatusCode::SERVICE_UNAVAILABLE | StatusCode::GATEWAY_TIMEOUT
    ) {
        return Ok(Submission::Unavailable);
    }
    if !code.is_success() {
        bail!("Error in sending result, error code: {code}");
    }
    Ok(Submission::Accepted)
}

impl Crawler {
    pub async fn new(params: CrawlerParams) -> anyhow::Result<Crawler> {
        let username = Arc::new(RwLock::new(None));
        let curated_domains = CuratedDomains::new(&params.remote_server);
        let blacklist = get_default_blacklist_provider(curated_domains.clone()).await?;
        let url_queue = SharedURLQueue::new(blacklist.clone(), curated_domains);
        let domainlinkdb = BloomDatabase::new(&params.home).await?;
        let device_name = get_device_name(&params.home, params.device_name.clone()).await;
        // Room for every batch in flight to be put back, and twice as many new pages.
        let max_queue_size =
            SUBMIT_QUEUE_BATCHES_PER_TASK * params.max_submit_task * SUBMIT_BATCH_SIZE;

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
            dropped: Arc::new(AtomicUsize::new(0)),
            max_queue_size,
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

        self.submit_results().await?;

        loop {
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
            let dropped = self.dropped.clone();
            let max_queue_size = self.max_queue_size;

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
                    lock.push_back(result.to_document());
                    dropped.fetch_add(drop_oldest(&mut lock, max_queue_size), Ordering::SeqCst);
                    drop(lock);
                }
            });

            if self.params.crawl_delay_seconds > 0.0 {
                let random_time = rand::rng().random_range(
                    0.9 * self.params.crawl_delay_seconds..1.1 * self.params.crawl_delay_seconds,
                );
                sleep(Duration::from_secs_f32(random_time)).await;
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

    async fn submit_results(&self) -> anyhow::Result<()> {
        let clone = self.clone();
        let semaphore = self.submit_semaphore.clone();
        let to_submit = self.to_submit.clone();
        let submit_paused_until = self.submit_paused_until.clone();
        let dropped = self.dropped.clone();

        let client = clone.get_send_client().await?;
        spawn(async move {
            loop {
                let dropped = dropped.swap(0, Ordering::SeqCst);
                if dropped > 0 {
                    eprintln!("The submission queue is full: dropped the oldest {dropped} pages.");
                }
                // Taken before the pause is checked: while waiting for it, a send in flight
                // may be told to pause.
                let Ok(permit) = semaphore.clone().acquire_owned().await else {
                    eprintln!("The submission semaphore is closed: no more results are sent.");
                    break;
                };
                // Documents keep queueing while paused, so the newest are sent once the pause
                // is over rather than drained into rejections. The pause is slept in steps so
                // pages dropped meanwhile are reported.
                let paused_until = *submit_paused_until.read().await;
                if let Some(paused_until) = paused_until
                    && paused_until > Instant::now()
                {
                    drop(permit);
                    sleep_until(min(paused_until, Instant::now() + DROPPED_REPORT_INTERVAL)).await;
                    continue;
                }
                let mut lock = to_submit.write().await;
                if lock.len() >= SUBMIT_BATCH_SIZE {
                    let docs: Vec<Document> = lock.drain(0..SUBMIT_BATCH_SIZE).collect();
                    drop(lock);

                    let clone = clone.clone();
                    let client = client.clone();
                    spawn(async move {
                        println!("Sending results.");
                        if let Err(err) = clone.submit_batch(docs, client).await {
                            eprintln!("Error during submission: {err}");
                        }
                        drop(permit);
                    });
                } else {
                    drop(lock);
                    drop(permit);
                    sleep(Duration::from_secs(1)).await;
                }
            }
        });
        Ok(())
    }

    async fn submit_batch(&self, docs: Vec<Document>, client: Client) -> anyhow::Result<()> {
        let results = SendResults::new(
            docs.iter().map(SendResult::new).collect(),
            Some(env!("CARGO_PKG_VERSION").to_owned()),
            Some(self.device_name.clone()),
            Some(false),
        );
        match post_results(&client, &self.params.remote_server, &results).await? {
            Submission::Accepted => {}
            Submission::UpgradeRequired(message) => {
                // Waiting gives an external updater (compose timer, systemd timer) time to
                // replace this crawler, where retrying every batch would hammer the server.
                self.pause_submission(UPGRADE_REQUIRED_WAIT).await;
                bail!(
                    "The server requires a newer crawler: {message} Pausing submission for {} \
                     seconds instead of sending results the server would reject.",
                    UPGRADE_REQUIRED_WAIT.as_secs()
                );
            }
            Submission::Unavailable => {
                // Jittered, so crawlers paused together don't all come back at once. A batch
                // the server timed out on may have been written already; writing it again
                // stores the same documents.
                let wait = Duration::from_secs(
                    rand::rng().random_range(SERVER_UNAVAILABLE_WAIT_SECONDS.clone()),
                );
                self.pause_submission(wait).await;
                self.requeue(docs).await;
                bail!(
                    "The server can't index results for now. Pausing submission for {} seconds \
                     and sending these results again after.",
                    wait.as_secs()
                );
            }
        }
        if healthcheck(&self.params.home).await.is_err() {
            eprintln!("Failed to update healthfile");
        }
        println!("Results sendt.");
        Ok(())
    }

    /// Pauses submission for `wait`, unless it is already paused for longer.
    async fn pause_submission(&self, wait: Duration) {
        let until = Instant::now() + wait;
        let mut paused_until = self.submit_paused_until.write().await;
        *paused_until = Some(paused_until.map_or(until, |paused| max(paused, until)));
    }

    /// Puts documents the server didn't take back at the front of the queue, as its oldest.
    async fn requeue(&self, docs: Vec<Document>) {
        let mut queue = self.to_submit.write().await;
        for doc in docs.into_iter().rev() {
            queue.push_front(doc);
        }
        self.dropped.fetch_add(
            drop_oldest(&mut queue, self.max_queue_size),
            Ordering::SeqCst,
        );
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
    use std::collections::VecDeque;

    use mwmbl_core::indexer::Document;

    use super::{Crawler, Submission, drop_oldest, post_results};
    use crate::{
        batch::SendResults,
        test_support::{TestServer, client, text},
    };

    fn document(url: &str) -> Document {
        Document::new(
            "A page".to_owned(),
            url.to_owned(),
            String::new(),
            None,
            None,
            None,
            None,
            None,
            None,
        )
    }

    #[tokio::test]
    async fn an_unavailable_server_or_proxy_is_asked_for_the_results_again_later() {
        for status in [502, 503, 504] {
            let server = TestServer::start(vec![(
                "/api/v1/crawler/results",
                text(status, "Try again later."),
            )])
            .await;
            let remote_server = server.url("").as_str().trim_end_matches('/').to_owned();
            let results = SendResults::new(Vec::new(), None, None, Some(false));

            let submission = post_results(&client(), &remote_server, &results)
                .await
                .unwrap();

            assert!(
                matches!(submission, Submission::Unavailable),
                "{status}: {submission:?}"
            );
        }
    }

    #[test]
    fn a_full_queue_drops_its_oldest_documents_and_counts_them() {
        let mut queue: VecDeque<Document> = (0..10)
            .map(|i| document(&format!("https://example.com/{i}")))
            .collect();

        assert_eq!(drop_oldest(&mut queue, 7), 3);
        assert_eq!(queue.len(), 7);
        assert_eq!(queue.front().unwrap().url(), "https://example.com/3");
        assert_eq!(drop_oldest(&mut queue, 7), 0);
    }

    #[tokio::test]
    async fn an_upgrade_required_response_is_reported_with_the_servers_message() {
        let server = TestServer::start(vec![(
            "/api/v1/crawler/results",
            text(426, "Crawler 2.0.0 is too old, please upgrade."),
        )])
        .await;
        let remote_server = server.url("").as_str().trim_end_matches('/').to_owned();
        let results = SendResults::new(Vec::new(), None, None, Some(true));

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
