use anyhow::Context;
use murmur3::murmur3_x64_128;

pub enum BlacklistUrls {
    HageziUrlLight,
    HageziUrlNormal,
    HageziUrlPro,
    HageziUrlUltimate,
    HageziUrlTif,
    HageziUrlTifMedium,
    HageziUrlTifMini,
    AdultContent,
}

impl BlacklistUrls {
    #[must_use]
    pub fn as_str(&self) -> &'static str {
        match self {
            BlacklistUrls::HageziUrlLight => {
                "https://raw.githubusercontent.com/hagezi/dns-blocklists/main/wildcard/light-onlydomains.txt"
            }
            BlacklistUrls::HageziUrlNormal => {
                "https://raw.githubusercontent.com/hagezi/dns-blocklists/main/wildcard/multi-onlydomains.txt"
            }
            BlacklistUrls::HageziUrlPro => {
                "https://raw.githubusercontent.com/hagezi/dns-blocklists/main/wildcard/pro-onlydomains.txt"
            }
            BlacklistUrls::HageziUrlUltimate => {
                "https://raw.githubusercontent.com/hagezi/dns-blocklists/main/wildcard/ultimate-onlydomains.txt"
            }
            BlacklistUrls::HageziUrlTif => {
                "https://raw.githubusercontent.com/hagezi/dns-blocklists/main/wildcard/tif-onlydomains.txt"
            }
            BlacklistUrls::HageziUrlTifMedium => {
                "https://raw.githubusercontent.com/hagezi/dns-blocklists/main/wildcard/tif.medium-onlydomains.txt"
            }
            BlacklistUrls::HageziUrlTifMini => {
                "https://raw.githubusercontent.com/hagezi/dns-blocklists/main/wildcard/tif.mini-onlydomains.txt"
            }
            BlacklistUrls::AdultContent => {
                "https://raw.githubusercontent.com/blocklistproject/Lists/master/porn.txt"
            }
        }
    }
}

#[must_use]
pub fn domain_and_parents(domain: &str) -> Vec<String> {
    let mut res: Vec<String> = Vec::default();
    let split: Vec<_> = domain.split_inclusive('.').collect();
    let mut iter = split.into_iter().rev();
    if let Some(current) = iter.next() {
        let mut current: String = current.to_owned();
        for part in iter {
            current = part.to_owned() + &current;
            res.push(current.clone());
        }
    }
    res
}

/// The hash the server publishes a blocked URL under, from `GET /api/v1/crawler/blocked-urls`:
/// the first 64 bits of `MurmurHash3` `x64_128` of `url:` and the URL's block key, as
/// `mwmbl.indexer.blacklist_snapshot` makes it.
///
/// The key is the URL without its fragment. The server keys a Wikimedia Commons file by the
/// canonical URL of its file page; this doesn't, so a file blocked under one spelling is only
/// matched here under that spelling.
///
/// # Errors
/// Only if hashing the in-memory string fails, which it doesn't.
pub fn url_block_hash(url: &str) -> anyhow::Result<u64> {
    let key = url.split_once('#').map_or(url, |(key, _fragment)| key);
    let input = format!("url:{key}");
    let hash = murmur3_x64_128(&mut input.as_bytes(), 0).context("hashing a URL")?;
    // The low 64 bits are the first of the two halves Python's mmh3.hash64 returns.
    #[allow(
        clippy::cast_possible_truncation,
        reason = "taking the low half on purpose"
    )]
    Ok(hash as u64)
}

#[must_use]
pub fn domain_no_www(domain: &str) -> String {
    domain.strip_prefix("domain").unwrap_or(domain).to_string()
}

#[cfg(test)]
mod tests {
    use super::url_block_hash;

    #[test]
    fn a_url_hashes_as_the_server_publishes_it() {
        // The vector in test/test_crawler_blocked_urls.py.
        assert_eq!(
            format!(
                "{:016x}",
                url_block_hash("https://example.com/page").unwrap()
            ),
            "81d2145f764d2e43"
        );
    }

    #[test]
    fn a_fragment_is_not_part_of_the_key() {
        assert_eq!(
            url_block_hash("https://example.com/page#top").unwrap(),
            url_block_hash("https://example.com/page").unwrap()
        );
    }
}
