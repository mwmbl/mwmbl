use std::{collections::HashSet, sync::Arc, time::Duration};

use anyhow::Context;
use mwmbl_core::blacklist::url_block_hash;
use reqwest::Client;
use serde::Deserialize;
use tokio::sync::RwLock;

use crate::crawler::Crawler;

#[derive(Deserialize, Debug)]
struct BlockedUrlsResponse {
    hashes: Vec<String>,
}

/// The pages the server has blocked, by moderators or its page classifier, as the hashes it
/// publishes them under: the list is public, so it names no URLs.
#[derive(Clone)]
pub struct BlockedUrls {
    hashes: Arc<RwLock<HashSet<u64>>>,
    url: String,
}

impl BlockedUrls {
    #[must_use]
    pub fn new(remote_server: &str) -> Self {
        Self {
            hashes: Arc::new(RwLock::new(HashSet::new())),
            url: format!("{remote_server}/api/v1/crawler/blocked-urls"),
        }
    }

    /// Replace the hashes with the server's current list.
    ///
    /// # Errors
    /// If the list can't be fetched or holds a hash that isn't 16 hex digits. The list
    /// already loaded stays in use.
    pub async fn refresh(&self) -> anyhow::Result<()> {
        let response: BlockedUrlsResponse = Client::default()
            .get(&self.url)
            .header("User-Agent", Crawler::api_user_agent(None))
            .timeout(Duration::from_secs(10))
            .send()
            .await?
            .error_for_status()?
            .json()
            .await?;
        let hashes = response
            .hashes
            .iter()
            .map(|hash| {
                u64::from_str_radix(hash, 16)
                    .with_context(|| format!("parsing blocked URL hash {hash}"))
            })
            .collect::<anyhow::Result<HashSet<u64>>>()?;
        *self.hashes.write().await = hashes;
        Ok(())
    }

    pub async fn is_url_blocked(&self, url: &str) -> bool {
        match url_block_hash(url) {
            Ok(hash) => self.hashes.read().await.contains(&hash),
            Err(err) => {
                eprintln!("Could not check whether {url} is blocked: {err:#}");
                false
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::BlockedUrls;
    use mwmbl_core::blacklist::url_block_hash;

    #[tokio::test]
    async fn a_url_is_blocked_when_its_hash_is_listed() {
        let blocked = BlockedUrls::new("http://localhost");
        blocked
            .hashes
            .write()
            .await
            .insert(url_block_hash("https://example.com/page").unwrap());

        assert!(blocked.is_url_blocked("https://example.com/page#top").await);
        assert!(!blocked.is_url_blocked("https://example.com/other").await);
    }
}
