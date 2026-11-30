use std::{collections::HashSet, sync::Arc, time::Duration};

use anyhow::Ok;
use mwmbl_core::{
    blacklist::{BlacklistUrls, domain_no_www},
    blacklist_providers::{
        BlacklistProvider, BuiltInRulesBlacklistProvider, CombinedBlacklistProvider,
        NormalizedBlacklistProvider, RemoteBlacklistProvider,
        SharedSelfRefreshingBlacklistProvider,
    },
    hn_top_domains_filtered::DOMAINS,
};
use reqwest::Client;
use serde::Deserialize;
use tokio::sync::RwLock;

use crate::{blocked_urls::BlockedUrls, crawler::Crawler};

#[derive(Deserialize, Debug)]
pub struct SingleDomainResponse {
    name: String,
}

#[derive(Deserialize, Debug)]
pub struct CuratedDomainsResponse {
    domains: Vec<SingleDomainResponse>,
}

#[derive(Clone)]
pub struct CuratedDomains {
    domains_set: Arc<RwLock<HashSet<String>>>,
    non_static_domains: Arc<RwLock<Vec<String>>>,
    url: Arc<RwLock<String>>,
}

impl CuratedDomains {
    #[must_use]
    pub fn new(remote_server: &str) -> Self {
        let url = format!("{remote_server}/api/v1/crawler/curated-domains");
        Self {
            domains_set: Arc::new(RwLock::new(HashSet::default())),
            url: Arc::new(RwLock::new(url)),
            non_static_domains: Arc::new(RwLock::new(Vec::new())),
        }
    }

    pub async fn refresh(&mut self) -> anyhow::Result<()> {
        let response = Client::default()
            .get(self.url.read().await.clone())
            .header("User-Agent", Crawler::api_user_agent(None))
            .timeout(Duration::from_secs(10))
            .send()
            .await?;

        let response: CuratedDomainsResponse = response.error_for_status()?.json().await?;

        let mut curated_domains: HashSet<String> = HashSet::default();
        let mut curated_non_static_domains: Vec<String> = Vec::default();

        for domain in response.domains {
            curated_domains.insert(domain.name);
        }

        for domain in &curated_domains {
            if !DOMAINS.contains_key(domain) {
                curated_non_static_domains.push(domain.clone());
            }
        }

        let mut curated_domains_lock = self.domains_set.write().await;
        let mut curated_non_static_domains_lock = self.non_static_domains.write().await;

        *curated_domains_lock = curated_domains;
        *curated_non_static_domains_lock = curated_non_static_domains;

        Ok(())
    }
    pub async fn is_domain_curated(&self, domain: &str) -> bool {
        self.domains_set
            .read()
            .await
            .contains(&domain_no_www(domain))
    }

    pub fn get_non_static_domains(&self) -> Arc<RwLock<Vec<String>>> {
        self.non_static_domains.clone()
    }
}

#[derive(Clone)]
pub struct CuratedBlacklistProvider<T: BlacklistProvider> {
    parent: T,
    curated_domains: CuratedDomains,
    blocked_urls: BlockedUrls,
}

impl<T: BlacklistProvider> CuratedBlacklistProvider<T> {
    pub fn new(parent: T, curated_domains: CuratedDomains, blocked_urls: BlockedUrls) -> Self {
        Self {
            parent,
            curated_domains,
            blocked_urls,
        }
    }
}

impl<T: BlacklistProvider> BlacklistProvider for CuratedBlacklistProvider<T> {
    async fn is_domain_blacklisted(&self, domain: &str) -> bool {
        self.parent.is_domain_blacklisted(domain).await
            && !self.curated_domains.is_domain_curated(domain).await
    }
    async fn is_url_blocked(&self, url: &str) -> bool {
        self.blocked_urls.is_url_blocked(url).await || self.parent.is_url_blocked(url).await
    }
    async fn refresh(&mut self) -> anyhow::Result<()> {
        self.curated_domains.refresh().await?;
        // A list of single pages shouldn't stop a crawler starting, or its domain lists refreshing,
        // when the server is older than it or briefly fails. The last list loaded stays in use.
        if let Err(err) = self.blocked_urls.refresh().await {
            eprintln!("Could not refresh the blocked URLs: {err:#}");
        }
        self.parent.refresh().await
    }
}

pub type DefaultBlackList = SharedSelfRefreshingBlacklistProvider<
    CuratedBlacklistProvider<
        NormalizedBlacklistProvider<
            CombinedBlacklistProvider<
                CombinedBlacklistProvider<BuiltInRulesBlacklistProvider, RemoteBlacklistProvider>,
                RemoteBlacklistProvider,
            >,
        >,
    >,
>;

pub async fn get_default_blacklist_provider(
    curated_domains: CuratedDomains,
    blocked_urls: BlockedUrls,
) -> anyhow::Result<DefaultBlackList> {
    let first = BuiltInRulesBlacklistProvider::new();
    let second =
        RemoteBlacklistProvider::new(BlacklistUrls::HageziUrlTifMedium.as_str().to_owned());
    let third = RemoteBlacklistProvider::new(BlacklistUrls::AdultContent.as_str().to_owned());
    let first_second = CombinedBlacklistProvider::new(first, second);
    let combined = CombinedBlacklistProvider::new(first_second, third);
    let normalized = NormalizedBlacklistProvider::new(combined);
    let curated = CuratedBlacklistProvider::new(normalized, curated_domains, blocked_urls);
    let refreshing = SharedSelfRefreshingBlacklistProvider::new(curated);
    refreshing.await
}

#[cfg(test)]
mod tests {
    use mwmbl_core::blacklist_providers::BlacklistProvider;

    use super::{CuratedBlacklistProvider, CuratedDomains};
    use crate::{
        blocked_urls::BlockedUrls,
        test_support::{TestServer, no_blacklist, text},
    };

    #[tokio::test]
    async fn a_server_without_the_blocked_url_list_still_refreshes() {
        let server = TestServer::start(vec![(
            "/api/v1/crawler/curated-domains",
            text(200, r#"{"domains": [{"name": "curated.example"}]}"#),
        )])
        .await;
        let remote = server.url("/");
        let remote = remote.as_str().trim_end_matches('/');
        let mut provider = CuratedBlacklistProvider::new(
            no_blacklist(),
            CuratedDomains::new(remote),
            BlockedUrls::new(remote),
        );

        provider.refresh().await.unwrap();

        assert!(
            provider
                .curated_domains
                .is_domain_curated("curated.example")
                .await
        );
    }
}
