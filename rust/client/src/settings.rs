//! What a volunteer configures: their API key, contact info, optional device name, and
//! how hard to crawl - persisted as TOML so a volunteer's `.env` from the Docker-based
//! setup has an equally plain-text equivalent here.

use std::collections::HashMap;
use std::path::Path;

use anyhow::Context;
use serde::{Deserialize, Serialize};

/// How hard the crawler should run, instead of asking for raw thread/task counts - see
/// `rust/crawler/README.md`'s "Configuration" section for what each knob does.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum Preset {
    Low,
    #[default]
    Balanced,
    Max,
}

/// The crawler's own tuning knobs a [`Preset`] resolves to.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Tuning {
    pub crawl_threads: u32,
    pub blocking_threads: u32,
    pub crawl_max_tasks: u32,
    pub submit_max_tasks: u32,
    pub crawl_delay_seconds: f32,
}

impl Preset {
    /// `Balanced` matches `crawler_rs`'s own defaults; `Low` and `Max` are starting
    /// points either side of it - a volunteer chasing the best setting for their machine
    /// still wants `make optimize` (`mwmbl/crawler/benchmark.py`).
    #[must_use]
    pub fn tuning(self) -> Tuning {
        match self {
            Preset::Low => Tuning {
                crawl_threads: 2,
                blocking_threads: 2,
                crawl_max_tasks: 4,
                submit_max_tasks: 2,
                crawl_delay_seconds: 0.2,
            },
            Preset::Balanced => Tuning {
                crawl_threads: 8,
                blocking_threads: 4,
                crawl_max_tasks: 16,
                submit_max_tasks: 4,
                crawl_delay_seconds: 0.05,
            },
            Preset::Max => Tuning {
                crawl_threads: 16,
                blocking_threads: 8,
                crawl_max_tasks: 32,
                submit_max_tasks: 8,
                crawl_delay_seconds: 0.0,
            },
        }
    }
}

fn default_remote_server() -> String {
    "https://api.mwmbl.org".to_owned()
}

/// A volunteer's crawler settings, persisted as `client.toml` in the app's config
/// directory.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Settings {
    pub api_key: String,
    pub contact_info: String,
    #[serde(default = "default_remote_server")]
    pub remote_server: String,
    #[serde(default)]
    pub device_name: Option<String>,
    #[serde(default)]
    pub preset: Preset,
}

impl Settings {
    /// Checks the fields `crawler_rs` requires aren't blank, before trying to start it
    /// with them.
    ///
    /// # Errors
    ///
    /// Fails if `api_key` or `contact_info` is empty or all whitespace.
    pub fn validate(&self) -> anyhow::Result<()> {
        anyhow::ensure!(!self.api_key.trim().is_empty(), "an API key is required");
        anyhow::ensure!(
            !self.contact_info.trim().is_empty(),
            "contact info is required"
        );
        Ok(())
    }

    /// The environment `crawler_rs` reads its configuration from (see
    /// `rust/crawler/src/main.rs`'s `Cli`), including `HOME` so the crawler's data
    /// directory is `home` regardless of this process's own environment.
    #[must_use]
    pub fn to_env(&self, home: &Path) -> HashMap<String, String> {
        let tuning = self.preset.tuning();
        let mut env = HashMap::from([
            ("MWMBL_API_KEY".to_owned(), self.api_key.clone()),
            ("MWMBL_CONTACT_INFO".to_owned(), self.contact_info.clone()),
            ("MWMBL_REMOTE_SERVER".to_owned(), self.remote_server.clone()),
            ("CRAWL_THREADS".to_owned(), tuning.crawl_threads.to_string()),
            (
                "BLOCKING_THREADS".to_owned(),
                tuning.blocking_threads.to_string(),
            ),
            (
                "CRAWL_MAX_TASKS".to_owned(),
                tuning.crawl_max_tasks.to_string(),
            ),
            (
                "SUBMIT_MAX_TASKS".to_owned(),
                tuning.submit_max_tasks.to_string(),
            ),
            (
                "CRAWL_DELAY_SECONDS".to_owned(),
                tuning.crawl_delay_seconds.to_string(),
            ),
            ("HOME".to_owned(), home.to_string_lossy().into_owned()),
        ]);
        if let Some(device_name) = &self.device_name
            && !device_name.is_empty()
        {
            env.insert("MWMBL_DEVICE_NAME".to_owned(), device_name.clone());
        }
        env
    }

    /// Reads and parses `client.toml`. A missing file is a fresh install, not a failure.
    ///
    /// # Errors
    ///
    /// Fails if the file exists but can't be read or doesn't parse as `Settings`.
    pub fn load(path: &Path) -> anyhow::Result<Option<Self>> {
        match std::fs::read_to_string(path) {
            Ok(content) => Ok(Some(
                toml::from_str(&content).with_context(|| format!("parsing {}", path.display()))?,
            )),
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(None),
            Err(err) => Err(err).with_context(|| format!("reading {}", path.display())),
        }
    }

    /// Validates and writes `client.toml`, owner-only on Unix since it holds an API key.
    ///
    /// # Errors
    ///
    /// Fails if `api_key` or `contact_info` is blank, or the file can't be written.
    pub fn save(&self, path: &Path) -> anyhow::Result<()> {
        self.validate()?;
        let content = toml::to_string_pretty(self).context("serialising settings")?;
        write_owner_only(path, &content)
    }
}

#[cfg(unix)]
fn write_owner_only(path: &Path, content: &str) -> anyhow::Result<()> {
    use std::io::Write;
    use std::os::unix::fs::OpenOptionsExt;

    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(path)
        .with_context(|| format!("opening {}", path.display()))?;
    file.write_all(content.as_bytes())
        .with_context(|| format!("writing {}", path.display()))
}

#[cfg(not(unix))]
fn write_owner_only(path: &Path, content: &str) -> anyhow::Result<()> {
    std::fs::write(path, content).with_context(|| format!("writing {}", path.display()))
}

#[cfg(test)]
mod tests {
    use super::{Preset, Settings};
    use std::path::{Path, PathBuf};
    use std::sync::atomic::{AtomicU32, Ordering};

    fn settings() -> Settings {
        Settings {
            api_key: "key123".to_owned(),
            contact_info: "me@example.com".to_owned(),
            remote_server: "https://api.mwmbl.org".to_owned(),
            device_name: None,
            preset: Preset::Balanced,
        }
    }

    #[test]
    fn blank_api_key_fails_validation() {
        let mut invalid = settings();
        invalid.api_key = "  ".to_owned();
        assert!(invalid.validate().is_err());
    }

    #[test]
    fn blank_contact_info_fails_validation() {
        let mut invalid = settings();
        invalid.contact_info = String::new();
        assert!(invalid.validate().is_err());
    }

    #[test]
    fn to_env_carries_the_required_fields_and_the_preset_s_tuning() {
        let env = settings().to_env(Path::new("/home/alice/.local/share/mwmbl-client"));
        assert_eq!(env.get("MWMBL_API_KEY").unwrap(), "key123");
        assert_eq!(env.get("MWMBL_CONTACT_INFO").unwrap(), "me@example.com");
        assert_eq!(env.get("CRAWL_THREADS").unwrap(), "8");
        assert_eq!(
            env.get("HOME").unwrap(),
            "/home/alice/.local/share/mwmbl-client"
        );
        assert_eq!(env.get("MWMBL_DEVICE_NAME"), None);
    }

    #[test]
    fn to_env_includes_a_chosen_device_name() {
        let mut with_name = settings();
        with_name.device_name = Some("blue-heron".to_owned());
        let env = with_name.to_env(Path::new("/home/alice"));
        assert_eq!(env.get("MWMBL_DEVICE_NAME").unwrap(), "blue-heron");
    }

    #[test]
    fn loading_a_missing_file_is_none_not_an_error() {
        let missing = Path::new("/nonexistent/does-not-exist/client.toml");
        assert!(Settings::load(missing).unwrap().is_none());
    }

    #[test]
    fn settings_round_trip_through_save_and_load() {
        let tmp = TempDir::new();
        std::fs::create_dir_all(tmp.path()).unwrap();
        let path = tmp.path().join("client.toml");

        settings().save(&path).unwrap();
        let loaded = Settings::load(&path).unwrap().unwrap();

        assert_eq!(loaded, settings());
    }

    #[test]
    fn save_rejects_invalid_settings_without_writing_the_file() {
        let tmp = TempDir::new();
        std::fs::create_dir_all(tmp.path()).unwrap();
        let path = tmp.path().join("client.toml");
        let mut invalid = settings();
        invalid.api_key = String::new();

        assert!(invalid.save(&path).is_err());
        assert!(!path.exists());
    }

    #[cfg(unix)]
    #[test]
    fn save_writes_owner_only_permissions() {
        use std::os::unix::fs::PermissionsExt;

        let tmp = TempDir::new();
        std::fs::create_dir_all(tmp.path()).unwrap();
        let path = tmp.path().join("client.toml");

        settings().save(&path).unwrap();

        let mode = std::fs::metadata(&path).unwrap().permissions().mode();
        assert_eq!(mode & 0o777, 0o600);
    }

    /// A process-and-call-unique scratch directory under the system temp dir, removed
    /// when dropped.
    struct TempDir(PathBuf);

    impl TempDir {
        fn new() -> Self {
            static COUNTER: AtomicU32 = AtomicU32::new(0);
            let path = std::env::temp_dir().join(format!(
                "mwmbl-client-test-settings-{}-{}",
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
