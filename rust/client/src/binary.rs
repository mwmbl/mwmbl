//! Locating the crawler binary the client runs.

use std::path::{Path, PathBuf};

use anyhow::Context;

/// The crawler binary's file name, as `Dockerfile.crawler` installs it (`mwmbl-crawl`,
/// not the `crawler_rs` crate/package name).
#[cfg(windows)]
pub const CRAWLER_BINARY_NAME: &str = "mwmbl-crawl.exe";
#[cfg(not(windows))]
pub const CRAWLER_BINARY_NAME: &str = "mwmbl-crawl";

/// Finds the crawler binary: next to the client's own executable first (so a release
/// archive containing both binaries works with no configuration), then on `PATH`.
///
/// # Errors
///
/// Fails if the client's own executable path couldn't be determined, or the crawler
/// binary isn't in either place.
pub fn locate() -> anyhow::Result<PathBuf> {
    let client_exe = std::env::current_exe().context("finding the client's own executable path")?;
    let client_dir = client_exe
        .parent()
        .context("the client executable has no parent directory")?;
    let path_var = std::env::var_os("PATH").unwrap_or_default();

    find_in(client_dir, std::env::split_paths(&path_var)).with_context(|| {
        format!(
            "`{CRAWLER_BINARY_NAME}` was not found next to the client ({}) or on PATH",
            client_dir.display()
        )
    })
}

/// The lookup itself, as a pure function of the directories to search, so it's testable
/// without touching the real `PATH` or `current_exe()`.
fn find_in(client_dir: &Path, path_dirs: impl Iterator<Item = PathBuf>) -> Option<PathBuf> {
    let next_to_client = client_dir.join(CRAWLER_BINARY_NAME);
    if next_to_client.is_file() {
        return Some(next_to_client);
    }
    path_dirs
        .map(|dir| dir.join(CRAWLER_BINARY_NAME))
        .find(|candidate| candidate.is_file())
}

#[cfg(test)]
mod tests {
    use super::{CRAWLER_BINARY_NAME, find_in};
    use std::path::{Path, PathBuf};
    use std::sync::atomic::{AtomicU32, Ordering};

    #[test]
    fn missing_everywhere_is_none() {
        let empty = TempDir::new("binary-empty");
        std::fs::create_dir_all(empty.path()).unwrap();

        assert_eq!(find_in(empty.path(), std::iter::empty()), None);
    }

    #[test]
    fn found_next_to_the_client_takes_priority_over_path() {
        let client_dir = TempDir::new("binary-client-dir");
        let path_dir = TempDir::new("binary-path-dir");
        std::fs::create_dir_all(client_dir.path()).unwrap();
        std::fs::create_dir_all(path_dir.path()).unwrap();
        let next_to_client = client_dir.path().join(CRAWLER_BINARY_NAME);
        std::fs::write(&next_to_client, b"").unwrap();
        std::fs::write(path_dir.path().join(CRAWLER_BINARY_NAME), b"").unwrap();

        let found = find_in(
            client_dir.path(),
            std::iter::once(path_dir.path().to_path_buf()),
        );

        assert_eq!(found, Some(next_to_client));
    }

    #[test]
    fn found_on_path_when_not_next_to_the_client() {
        let client_dir = TempDir::new("binary-client-dir-2");
        let path_dir = TempDir::new("binary-path-dir-2");
        std::fs::create_dir_all(client_dir.path()).unwrap();
        std::fs::create_dir_all(path_dir.path()).unwrap();
        let on_path = path_dir.path().join(CRAWLER_BINARY_NAME);
        std::fs::write(&on_path, b"").unwrap();

        let found = find_in(
            client_dir.path(),
            std::iter::once(path_dir.path().to_path_buf()),
        );

        assert_eq!(found, Some(on_path));
    }

    /// A process-and-call-unique scratch directory under the system temp dir, removed
    /// when dropped.
    struct TempDir(PathBuf);

    impl TempDir {
        fn new(label: &str) -> Self {
            static COUNTER: AtomicU32 = AtomicU32::new(0);
            let path = std::env::temp_dir().join(format!(
                "mwmbl-client-test-{label}-{}-{}",
                std::process::id(),
                COUNTER.fetch_add(1, Ordering::Relaxed)
            ));
            Self(path)
        }

        fn path(&self) -> &Path {
            &self.0
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }
}
