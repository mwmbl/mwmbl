use std::{collections::HashSet, path::Path, sync::Arc};

use anyhow::{Context, bail};
use mwmbl_core::blacklist_providers::BlacklistProvider;

/// The only domains the crawler may fetch, search for URLs on, or queue.
#[derive(Clone)]
pub struct AllowedDomains {
    domains: Arc<Vec<String>>,
    lookup: Arc<HashSet<String>>,
}

impl AllowedDomains {
    /// Reads one domain per line, ignoring blank lines and `#` comments.
    ///
    /// # Errors
    ///
    /// Fails if the file can't be read or lists no domains.
    pub fn load(path: &Path) -> anyhow::Result<AllowedDomains> {
        let contents = std::fs::read_to_string(path)
            .with_context(|| format!("could not read {}", path.display()))?;
        let domains = Self::parse(&contents);
        if domains.is_empty() {
            bail!("{} lists no domains", path.display());
        }
        Ok(AllowedDomains {
            lookup: Arc::new(domains.iter().cloned().collect()),
            domains: Arc::new(domains),
        })
    }

    fn parse(contents: &str) -> Vec<String> {
        let mut domains: Vec<String> = contents
            .lines()
            .map(str::trim)
            .filter(|line| !line.is_empty() && !line.starts_with('#'))
            .map(str::to_lowercase)
            .collect();
        domains.sort();
        domains.dedup();
        domains
    }

    pub fn domains(&self) -> &[String] {
        &self.domains
    }

    pub fn contains(&self, domain: &str) -> bool {
        self.lookup.contains(&domain.to_lowercase())
    }
}

/// Blacklists every domain outside the allowed list, so that fetching, redirects, robots.txt
/// and queueing all refuse them through the same check.
#[derive(Clone)]
pub struct AllowedDomainsBlacklist<T: BlacklistProvider> {
    parent: T,
    allowed_domains: AllowedDomains,
}

impl<T: BlacklistProvider> AllowedDomainsBlacklist<T> {
    pub fn new(parent: T, allowed_domains: AllowedDomains) -> Self {
        Self {
            parent,
            allowed_domains,
        }
    }
}

impl<T: BlacklistProvider> BlacklistProvider for AllowedDomainsBlacklist<T> {
    async fn is_domain_blacklisted(&self, domain: &str) -> bool {
        !self.allowed_domains.contains(domain) || self.parent.is_domain_blacklisted(domain).await
    }

    async fn refresh(&mut self) -> anyhow::Result<()> {
        self.parent.refresh().await
    }
}

#[cfg(test)]
mod tests {
    use mwmbl_core::blacklist_providers::StaticBlacklistProvider;
    use std::collections::HashSet;

    use super::*;

    fn allowed(contents: &str) -> AllowedDomains {
        let domains = AllowedDomains::parse(contents);
        AllowedDomains {
            lookup: Arc::new(domains.iter().cloned().collect()),
            domains: Arc::new(domains),
        }
    }

    #[test]
    fn comments_blank_lines_and_case_are_ignored() {
        let domains =
            allowed("# wiki\nEN.wikipedia.org\n\n  www.wikipedia.org  \nen.wikipedia.org\n");

        assert_eq!(domains.domains(), ["en.wikipedia.org", "www.wikipedia.org"]);
        assert!(domains.contains("WWW.wikipedia.org"));
        assert!(!domains.contains("fr.wikipedia.org"));
    }

    #[tokio::test]
    async fn only_allowed_domains_are_not_blacklisted() {
        let parent = StaticBlacklistProvider::new(HashSet::from(["www.wikipedia.org".to_owned()]));
        let blacklist =
            AllowedDomainsBlacklist::new(parent, allowed("en.wikipedia.org\nwww.wikipedia.org"));

        assert!(!blacklist.is_domain_blacklisted("en.wikipedia.org").await);
        assert!(blacklist.is_domain_blacklisted("www.wikipedia.org").await);
        assert!(blacklist.is_domain_blacklisted("example.com").await);
    }
}
