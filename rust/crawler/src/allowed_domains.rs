use std::{collections::HashSet, io::ErrorKind, path::Path, sync::Arc};

use anyhow::{Context, bail};
use mwmbl_core::blacklist_providers::BlacklistProvider;

/// The only domains the crawler may fetch, search for URLs on, or queue.
#[derive(Clone)]
pub struct AllowedDomains {
    domains: Arc<Vec<String>>,
    lookup: Arc<HashSet<String>>,
}

impl AllowedDomains {
    /// Reads one domain per line, ignoring blank lines and `#` comments. Returns `None` when
    /// there is no file, which leaves the crawler unrestricted.
    ///
    /// # Errors
    ///
    /// Fails if the file exists but can't be read, or lists no domains.
    pub fn load(path: &Path) -> anyhow::Result<Option<AllowedDomains>> {
        let contents = match std::fs::read_to_string(path) {
            Ok(contents) => contents,
            Err(err) if err.kind() == ErrorKind::NotFound => return Ok(None),
            Err(err) => {
                return Err(err).with_context(|| format!("could not read {}", path.display()));
            }
        };
        let domains = Self::parse(&contents);
        if domains.is_empty() {
            bail!("{} lists no domains", path.display());
        }
        Ok(Some(AllowedDomains {
            lookup: Arc::new(domains.iter().cloned().collect()),
            domains: Arc::new(domains),
        }))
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
/// and queueing all refuse them through the same check. Without a list it defers to its parent.
#[derive(Clone)]
pub struct AllowedDomainsBlacklist<T: BlacklistProvider> {
    parent: T,
    allowed_domains: Option<AllowedDomains>,
}

impl<T: BlacklistProvider> AllowedDomainsBlacklist<T> {
    pub fn new(parent: T, allowed_domains: Option<AllowedDomains>) -> Self {
        Self {
            parent,
            allowed_domains,
        }
    }
}

impl<T: BlacklistProvider> BlacklistProvider for AllowedDomainsBlacklist<T> {
    async fn is_domain_blacklisted(&self, domain: &str) -> bool {
        let outside_allowed_domains = self
            .allowed_domains
            .as_ref()
            .is_some_and(|allowed_domains| !allowed_domains.contains(domain));
        outside_allowed_domains || self.parent.is_domain_blacklisted(domain).await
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
    async fn without_a_list_the_parent_decides() {
        let parent = StaticBlacklistProvider::new(HashSet::from(["bad.example".to_owned()]));
        let blacklist = AllowedDomainsBlacklist::new(parent, None);

        assert!(!blacklist.is_domain_blacklisted("example.com").await);
        assert!(blacklist.is_domain_blacklisted("bad.example").await);
    }

    #[test]
    fn a_missing_file_leaves_the_crawler_unrestricted() {
        let path = std::env::temp_dir().join("mwmbl-no-such-domains.txt");

        assert!(AllowedDomains::load(&path).unwrap().is_none());
    }

    #[tokio::test]
    async fn only_allowed_domains_are_not_blacklisted() {
        let parent = StaticBlacklistProvider::new(HashSet::from(["www.wikipedia.org".to_owned()]));
        let blacklist = AllowedDomainsBlacklist::new(
            parent,
            Some(allowed("en.wikipedia.org\nwww.wikipedia.org")),
        );

        assert!(!blacklist.is_domain_blacklisted("en.wikipedia.org").await);
        assert!(blacklist.is_domain_blacklisted("www.wikipedia.org").await);
        assert!(blacklist.is_domain_blacklisted("example.com").await);
    }
}
