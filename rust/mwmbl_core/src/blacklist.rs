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

/// The domain without a leading `www.` label.
#[must_use]
pub fn domain_no_www(domain: &str) -> &str {
    domain.strip_prefix("www.").unwrap_or(domain)
}

#[cfg(test)]
mod tests {
    use super::domain_no_www;

    #[test]
    fn only_a_leading_www_label_is_stripped() {
        assert_eq!(domain_no_www("www.example.com"), "example.com");
        assert_eq!(domain_no_www("example.com"), "example.com");
        assert_eq!(domain_no_www("wwwexample.com"), "wwwexample.com");
        assert_eq!(
            domain_no_www("blog.www.example.com"),
            "blog.www.example.com"
        );
    }
}
