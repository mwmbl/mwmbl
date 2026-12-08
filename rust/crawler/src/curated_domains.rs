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

use crate::crawler::Crawler;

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

    /// Whether this host is a curated site, with or without its `www.` label.
    pub async fn is_domain_curated(&self, domain: &str) -> bool {
        let curated = self.domains_set.read().await;
        curation_covers(&curated, domain_no_www(domain))
    }

    async fn clears_listed_domain(&self, listed_domain: &str) -> bool {
        let curated = self.domains_set.read().await;
        curation_covers(&curated, listed_domain)
    }

    pub fn get_non_static_domains(&self) -> Arc<RwLock<Vec<String>>> {
        self.non_static_domains.clone()
    }
}

/// Whether this domain, or its `www.` form, is curated, as `domains_to_unblock` decides on
/// the server. A submission arrives as whatever host was entered, so an approved
/// `www.example.com` has to clear the `example.com` entry the lists hold. Nothing deeper
/// is stripped, since clearing an apex for one approved subdomain would clear its siblings.
fn curation_covers(curated: &HashSet<String>, domain: &str) -> bool {
    curated.contains(domain) || curated.contains(&format!("www.{domain}"))
}

#[derive(Clone)]
pub struct CuratedBlacklistProvider<T: BlacklistProvider> {
    parent: T,
    curated_domains: CuratedDomains,
}

impl<T: BlacklistProvider> CuratedBlacklistProvider<T> {
    pub fn new(parent: T, curated_domains: CuratedDomains) -> Self {
        Self {
            parent,
            curated_domains,
        }
    }
}

impl<T: BlacklistProvider> BlacklistProvider for CuratedBlacklistProvider<T> {
    async fn is_domain_blacklisted(&self, domain: &str) -> bool {
        self.parent.is_domain_blacklisted(domain).await
            && !self.curated_domains.clears_listed_domain(domain).await
    }
    async fn refresh(&mut self) -> anyhow::Result<()> {
        self.curated_domains.refresh().await?;
        self.parent.refresh().await
    }
}

/// The built-in rules, or the remote lists less the curated domains. Curation clears a
/// domain only from the remote lists: the built-in rules hold site owners' opt-outs. A
/// host is checked against the remote lists along with each of its parents, and curation
/// clears only the entry it names, so curating a subdomain leaves a listed apex in force.
pub type CuratedBlacklist<R> = CombinedBlacklistProvider<
    BuiltInRulesBlacklistProvider,
    NormalizedBlacklistProvider<CuratedBlacklistProvider<R>>,
>;

pub type DefaultBlackList = SharedSelfRefreshingBlacklistProvider<
    CuratedBlacklist<CombinedBlacklistProvider<RemoteBlacklistProvider, RemoteBlacklistProvider>>,
>;

fn curated_blacklist<R: BlacklistProvider>(
    remote: R,
    curated_domains: CuratedDomains,
) -> CuratedBlacklist<R> {
    let curated_remote =
        NormalizedBlacklistProvider::new(CuratedBlacklistProvider::new(remote, curated_domains));
    CombinedBlacklistProvider::new(BuiltInRulesBlacklistProvider::new(), curated_remote)
}

/// Builds the crawler's blacklist and loads it for the first time.
///
/// # Errors
///
/// Fails if the curated domains or either remote list can't be downloaded.
pub async fn get_default_blacklist_provider(
    curated_domains: CuratedDomains,
) -> anyhow::Result<DefaultBlackList> {
    let threats =
        RemoteBlacklistProvider::new(BlacklistUrls::HageziUrlTifMedium.as_str().to_owned());
    let adult = RemoteBlacklistProvider::new(BlacklistUrls::AdultContent.as_str().to_owned());
    let remote = CombinedBlacklistProvider::new(threats, adult);
    SharedSelfRefreshingBlacklistProvider::new(curated_blacklist(remote, curated_domains)).await
}

#[cfg(test)]
mod tests {
    use std::{collections::HashSet, sync::Arc};

    use mwmbl_core::blacklist_providers::{BlacklistProvider, StaticBlacklistProvider};
    use tokio::sync::RwLock;

    use super::{CuratedDomains, curated_blacklist};

    fn curated(domains: &[&str]) -> CuratedDomains {
        let domains_set: HashSet<String> = domains.iter().copied().map(str::to_owned).collect();
        CuratedDomains {
            domains_set: Arc::new(RwLock::new(domains_set)),
            non_static_domains: Arc::new(RwLock::new(Vec::new())),
            url: Arc::new(RwLock::new(String::new())),
        }
    }

    fn remote(domains: &[&str]) -> StaticBlacklistProvider {
        StaticBlacklistProvider::new(domains.iter().copied().map(str::to_owned).collect())
    }

    #[tokio::test]
    async fn curation_does_not_override_an_excluded_domain() {
        let blacklist = curated_blacklist(remote(&[]), curated(&["web.archive.org", "lain.ovh"]));
        assert!(blacklist.is_domain_blacklisted("web.archive.org").await);
        assert!(blacklist.is_domain_blacklisted("lain.ovh").await);
    }

    #[tokio::test]
    async fn a_curated_subdomain_of_an_excluded_domain_is_blacklisted() {
        let blacklist = curated_blacklist(remote(&[]), curated(&["blog.schorn.ch"]));
        assert!(blacklist.is_domain_blacklisted("blog.schorn.ch").await);
    }

    #[tokio::test]
    async fn curation_clears_a_domain_from_the_remote_lists() {
        let blacklist = curated_blacklist(
            remote(&["contactmusic.com", "spam.example"]),
            curated(&["contactmusic.com"]),
        );
        assert!(!blacklist.is_domain_blacklisted("contactmusic.com").await);
        assert!(blacklist.is_domain_blacklisted("spam.example").await);
        assert!(blacklist.is_domain_blacklisted("cdn.spam.example").await);
    }

    #[tokio::test]
    async fn curating_a_subdomain_leaves_its_listed_parent_in_force() {
        let blacklist =
            curated_blacklist(remote(&["spam.example"]), curated(&["sub.spam.example"]));
        assert!(blacklist.is_domain_blacklisted("sub.spam.example").await);
    }

    #[tokio::test]
    async fn curating_an_apex_clears_it_for_its_www_host() {
        let blacklist = curated_blacklist(
            remote(&["contactmusic.com"]),
            curated(&["contactmusic.com"]),
        );
        assert!(
            !blacklist
                .is_domain_blacklisted("www.contactmusic.com")
                .await
        );
    }

    #[tokio::test]
    async fn curating_a_www_host_clears_its_listed_apex() {
        let blacklist = curated_blacklist(
            remote(&["contactmusic.com", "spam.example"]),
            curated(&["www.contactmusic.com", "blog.spam.example"]),
        );
        assert!(!blacklist.is_domain_blacklisted("contactmusic.com").await);
        assert!(
            !blacklist
                .is_domain_blacklisted("www.contactmusic.com")
                .await
        );
        assert!(blacklist.is_domain_blacklisted("blog.spam.example").await);
    }

    #[tokio::test]
    async fn a_host_is_curated_with_or_without_its_www_label() {
        let curated_domains = curated(&["contactmusic.com", "www.pudding.cool"]);
        assert!(
            curated_domains
                .is_domain_curated("www.contactmusic.com")
                .await
        );
        assert!(curated_domains.is_domain_curated("contactmusic.com").await);
        assert!(curated_domains.is_domain_curated("pudding.cool").await);
        assert!(curated_domains.is_domain_curated("www.pudding.cool").await);
        assert!(
            !curated_domains
                .is_domain_curated("blog.contactmusic.com")
                .await
        );
    }

    #[tokio::test]
    async fn curating_the_www_form_of_an_excluded_domain_leaves_it_excluded() {
        let blacklist = curated_blacklist(remote(&[]), curated(&["www.lain.ovh"]));
        assert!(blacklist.is_domain_blacklisted("www.lain.ovh").await);
        assert!(blacklist.is_domain_blacklisted("lain.ovh").await);
    }

    #[tokio::test]
    async fn curating_an_apex_leaves_a_listed_www_host_blocked() {
        let blacklist = curated_blacklist(remote(&["www.x.example"]), curated(&["x.example"]));
        assert!(blacklist.is_domain_blacklisted("www.x.example").await);
        assert!(!blacklist.is_domain_blacklisted("x.example").await);
    }
}
