//! Reading the crawler's health file the same way `Dockerfile.crawler`'s `HEALTHCHECK`
//! did: healthy if touched recently, `Starting` rather than `Unhealthy` during the grace
//! period right after launch, since the first crawl and submission can take a while.

use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime};

use anyhow::Context;

/// How stale the health file can be before the crawler is considered unhealthy. Matches
/// `Dockerfile.crawler`'s `HEALTHCHECK` staleness check (`-mmin -10`).
const STALE_AFTER: Duration = Duration::from_mins(10);

/// How long after start a missing or stale health file is `Starting` rather than
/// `Unhealthy`. Matches `Dockerfile.crawler`'s `HEALTHCHECK --start-period=10m`.
const START_GRACE_PERIOD: Duration = Duration::from_mins(10);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Health {
    Starting,
    Healthy,
    Unhealthy,
}

/// Where the crawler writes its health file, under the `home` directory passed to it -
/// see `rust/crawler/src/constants.rs`.
#[must_use]
pub fn health_file_path(home: &Path) -> PathBuf {
    home.join(".mwmbl").join("indexing.health")
}

/// Classifies the crawler's health from its health file's modification time and how long
/// ago the process was started. A pure function of its inputs, so it's testable without
/// real files or a real clock.
#[must_use]
pub fn classify(
    health_file_modified: Option<SystemTime>,
    now: SystemTime,
    started_at: SystemTime,
) -> Health {
    let fresh = health_file_modified.is_some_and(|modified| {
        now.duration_since(modified)
            .is_ok_and(|age| age < STALE_AFTER)
    });
    if fresh {
        return Health::Healthy;
    }
    if now
        .duration_since(started_at)
        .is_ok_and(|age| age < START_GRACE_PERIOD)
    {
        return Health::Starting;
    }
    Health::Unhealthy
}

/// Reads the crawler's health file under `home` and classifies its health.
///
/// # Errors
///
/// Fails if the health file exists but its metadata couldn't be read.
pub fn read_health(home: &Path, started_at: SystemTime) -> anyhow::Result<Health> {
    let path = health_file_path(home);
    let modified = match std::fs::metadata(&path) {
        Ok(metadata) => Some(
            metadata
                .modified()
                .with_context(|| format!("reading the modification time of {}", path.display()))?,
        ),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => None,
        Err(err) => return Err(err).with_context(|| format!("reading {}", path.display())),
    };
    Ok(classify(modified, SystemTime::now(), started_at))
}

#[cfg(test)]
mod tests {
    use super::{Health, classify};
    use std::time::{Duration, SystemTime};

    #[test]
    fn a_health_file_touched_recently_is_healthy() {
        let now = SystemTime::now();
        let started_at = now - Duration::from_secs(3600);
        let modified = now - Duration::from_secs(60);
        assert_eq!(classify(Some(modified), now, started_at), Health::Healthy);
    }

    #[test]
    fn a_stale_health_file_is_unhealthy_once_past_the_start_grace_period() {
        let now = SystemTime::now();
        let started_at = now - Duration::from_secs(3600);
        let modified = now - Duration::from_secs(3600);
        assert_eq!(classify(Some(modified), now, started_at), Health::Unhealthy);
    }

    #[test]
    fn no_health_file_yet_just_after_starting_is_only_starting() {
        let now = SystemTime::now();
        let started_at = now - Duration::from_secs(5);
        assert_eq!(classify(None, now, started_at), Health::Starting);
    }

    #[test]
    fn a_stale_health_file_just_after_starting_is_still_only_starting() {
        // A health file left behind by an earlier run, stale, with the crawler only just
        // launched again: Docker's `--start-period` covers exactly this.
        let now = SystemTime::now();
        let started_at = now - Duration::from_secs(5);
        let modified = now - Duration::from_secs(3600);
        assert_eq!(classify(Some(modified), now, started_at), Health::Starting);
    }

    #[test]
    fn no_health_file_once_past_the_start_grace_period_is_unhealthy() {
        let now = SystemTime::now();
        let started_at = now - Duration::from_secs(3600);
        assert_eq!(classify(None, now, started_at), Health::Unhealthy);
    }
}
