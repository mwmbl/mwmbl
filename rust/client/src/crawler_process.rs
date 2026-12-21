//! Driving a single crawler: starting it from a volunteer's [`Settings`], polling its
//! state, and stopping it. This is what the (future) GUI calls directly; it owns no
//! window itself.

use std::path::PathBuf;
use std::time::SystemTime;

use anyhow::Context;

use crate::health::{self, Health};
use crate::process::{ExitState, ProcessHandle, ProcessSpawner};
use crate::settings::Settings;

/// The crawler's current state, as the UI should render it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RunState {
    /// Not running - either never started, or stopped deliberately.
    Stopped,
    Running {
        health: Health,
    },
    /// Exited on its own since the last `start()`, without `stop()` being called -
    /// surfaced once, the next `status()` call after it, so the UI can say "crashed"
    /// rather than silently going back to `Stopped`.
    Exited {
        code: Option<i32>,
    },
}

/// Owns the one crawler process this client runs: where its binary and data directory
/// are, and (while running) its handle and when it started.
pub struct CrawlerProcess<S: ProcessSpawner> {
    spawner: S,
    crawler_path: PathBuf,
    home: PathBuf,
    handle: Option<S::Handle>,
    started_at: Option<SystemTime>,
}

impl<S: ProcessSpawner> CrawlerProcess<S> {
    #[must_use]
    pub fn new(spawner: S, crawler_path: PathBuf, home: PathBuf) -> Self {
        Self {
            spawner,
            crawler_path,
            home,
            handle: None,
            started_at: None,
        }
    }

    /// Starts the crawler with `settings`, creating its data directory first if this is
    /// a fresh install.
    ///
    /// # Errors
    ///
    /// Fails if the crawler is already running, `settings` doesn't validate, the data
    /// directory can't be created, or the process can't be spawned.
    pub fn start(&mut self, settings: &Settings) -> anyhow::Result<()> {
        anyhow::ensure!(self.handle.is_none(), "the crawler is already running");
        settings.validate()?;
        std::fs::create_dir_all(&self.home)
            .with_context(|| format!("creating {}", self.home.display()))?;
        let env = settings.to_env(&self.home);
        let handle = self
            .spawner
            .spawn(&self.crawler_path, &[], &env)
            .with_context(|| format!("starting {}", self.crawler_path.display()))?;
        self.handle = Some(handle);
        self.started_at = Some(SystemTime::now());
        Ok(())
    }

    /// Stops the running crawler.
    ///
    /// # Errors
    ///
    /// Fails if the crawler isn't running, or couldn't be stopped - in which case it's
    /// left as still running, so a retry can try again.
    pub fn stop(&mut self) -> anyhow::Result<()> {
        let handle = self.handle.as_mut().context("the crawler is not running")?;
        handle.stop().context("stopping the crawler")?;
        self.handle = None;
        self.started_at = None;
        Ok(())
    }

    /// The crawler's current state.
    ///
    /// # Errors
    ///
    /// Fails if the running process couldn't be polled, or its health file couldn't be
    /// read.
    pub fn status(&mut self) -> anyhow::Result<RunState> {
        let Some(handle) = self.handle.as_mut() else {
            return Ok(RunState::Stopped);
        };
        match handle.poll().context("polling the crawler process")? {
            ExitState::Exited { code } => {
                self.handle = None;
                self.started_at = None;
                Ok(RunState::Exited { code })
            }
            ExitState::Running => {
                let started_at = self
                    .started_at
                    .context("a running process always has a start time")?;
                let health = health::read_health(&self.home, started_at)
                    .context("reading the crawler's health")?;
                Ok(RunState::Running { health })
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{CrawlerProcess, RunState};
    use crate::fake_process::FakeSpawner;
    use crate::health::Health;
    use crate::process::ExitState;
    use crate::settings::Settings;
    use std::path::PathBuf;

    fn settings() -> Settings {
        Settings {
            api_key: "key123".to_owned(),
            contact_info: "me@example.com".to_owned(),
            remote_server: "https://api.mwmbl.org".to_owned(),
            device_name: None,
            preset: crate::settings::Preset::Balanced,
        }
    }

    fn process(spawner: FakeSpawner) -> CrawlerProcess<FakeSpawner> {
        CrawlerProcess::new(
            spawner,
            PathBuf::from("/opt/mwmbl-client/mwmbl-crawl"),
            PathBuf::from("/tmp/mwmbl-client-data"),
        )
    }

    #[test]
    fn a_fresh_process_is_stopped() {
        let mut process = process(FakeSpawner::new(vec![]));
        assert_eq!(process.status().unwrap(), RunState::Stopped);
    }

    #[test]
    fn starting_passes_the_crawler_path_and_the_settings_env() {
        let spawner = FakeSpawner::new(vec![Ok(vec![ExitState::Running])]);
        let mut process = process(spawner);

        process.start(&settings()).unwrap();

        let calls = process.spawner.calls.borrow();
        assert_eq!(calls.len(), 1);
        let (program, _args, env) = &calls[0];
        assert_eq!(program, &PathBuf::from("/opt/mwmbl-client/mwmbl-crawl"));
        assert_eq!(env.get("MWMBL_API_KEY").unwrap(), "key123");
        assert_eq!(env.get("HOME").unwrap(), "/tmp/mwmbl-client-data");
    }

    #[test]
    fn starting_twice_without_stopping_is_an_error() {
        let spawner = FakeSpawner::new(vec![Ok(vec![ExitState::Running])]);
        let mut process = process(spawner);
        process.start(&settings()).unwrap();

        assert!(process.start(&settings()).is_err());
        assert_eq!(process.spawner.calls.borrow().len(), 1);
    }

    #[test]
    fn invalid_settings_are_rejected_before_spawning() {
        let mut process = process(FakeSpawner::new(vec![]));
        let mut invalid = settings();
        invalid.api_key = String::new();

        assert!(process.start(&invalid).is_err());
    }

    #[test]
    fn a_just_started_process_with_no_health_file_yet_is_only_starting() {
        let spawner = FakeSpawner::new(vec![Ok(vec![ExitState::Running])]);
        let mut process = process(spawner);
        process.start(&settings()).unwrap();

        assert_eq!(
            process.status().unwrap(),
            RunState::Running {
                health: Health::Starting
            }
        );
    }

    #[test]
    fn a_process_that_exits_on_its_own_is_reported_once_then_goes_back_to_stopped() {
        let spawner = FakeSpawner::new(vec![Ok(vec![
            ExitState::Running,
            ExitState::Exited { code: Some(1) },
        ])]);
        let mut process = process(spawner);
        process.start(&settings()).unwrap();
        assert!(matches!(
            process.status().unwrap(),
            RunState::Running { .. }
        ));

        assert_eq!(
            process.status().unwrap(),
            RunState::Exited { code: Some(1) }
        );
        assert_eq!(process.status().unwrap(), RunState::Stopped);
    }

    #[test]
    fn stopping_an_already_stopped_process_is_an_error() {
        let mut process = process(FakeSpawner::new(vec![]));
        assert!(process.stop().is_err());
    }

    #[test]
    fn stop_calls_through_to_the_handle_and_clears_it() {
        let spawner = FakeSpawner::new(vec![Ok(vec![ExitState::Running])]);
        let stop_calls = std::rc::Rc::clone(&spawner.stop_calls);
        let mut process = process(spawner);
        process.start(&settings()).unwrap();

        process.stop().unwrap();

        assert_eq!(stop_calls.get(), 1);
        assert_eq!(process.status().unwrap(), RunState::Stopped);
    }
}
