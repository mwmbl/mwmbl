//! Spawning and supervising a long-running child process: the crawler binary, run
//! directly instead of through Docker (see issue #815).

use std::collections::HashMap;
use std::path::Path;
use std::process::{Child, Command, Stdio};

use anyhow::Context;

/// Whether a supervised process is still running.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ExitState {
    Running,
    Exited { code: Option<i32> },
}

/// Launches a child process. The production implementation is [`RealSpawner`]; tests use
/// `fake_process::FakeProcess` to script a child's behaviour without actually running
/// anything.
pub trait ProcessSpawner {
    type Handle: ProcessHandle;

    /// Spawns `program` with `args` and `env`.
    ///
    /// # Errors
    ///
    /// Fails if `program` can't be spawned (not found, not executable, ...).
    fn spawn(
        &self,
        program: &Path,
        args: &[&str],
        env: &HashMap<String, String>,
    ) -> anyhow::Result<Self::Handle>;
}

/// A single running (or exited) child process.
pub trait ProcessHandle {
    /// Checks whether the process has exited, without blocking.
    ///
    /// # Errors
    ///
    /// Fails if the OS call to check the process failed.
    fn poll(&mut self) -> anyhow::Result<ExitState>;

    /// Asks the process to stop and waits for it to exit.
    ///
    /// `crawler_rs` doesn't trap `SIGTERM` to shut down gracefully (and Docker's own
    /// `docker compose down` never gave it the chance to either, bar a few seconds'
    /// grace before the same forced kill), so this is a hard kill rather than a
    /// negotiated stop.
    ///
    /// # Errors
    ///
    /// Fails if the process couldn't be killed or waited on.
    fn stop(&mut self) -> anyhow::Result<()>;
}

/// Spawns with `std::process::Command`, inheriting this process's stdout/stderr so the
/// crawler's own output is still visible when the client is run from a terminal.
#[derive(Debug, Default, Clone, Copy)]
pub struct RealSpawner;

impl ProcessSpawner for RealSpawner {
    type Handle = RealHandle;

    fn spawn(
        &self,
        program: &Path,
        args: &[&str],
        env: &HashMap<String, String>,
    ) -> anyhow::Result<RealHandle> {
        let child = Command::new(program)
            .args(args)
            .envs(env)
            .stdin(Stdio::null())
            .spawn()
            .with_context(|| format!("spawning {}", program.display()))?;
        Ok(RealHandle { child })
    }
}

pub struct RealHandle {
    child: Child,
}

impl ProcessHandle for RealHandle {
    fn poll(&mut self) -> anyhow::Result<ExitState> {
        match self.child.try_wait().context("polling the child process")? {
            Some(status) => Ok(ExitState::Exited {
                code: status.code(),
            }),
            None => Ok(ExitState::Running),
        }
    }

    fn stop(&mut self) -> anyhow::Result<()> {
        self.child.kill().context("killing the child process")?;
        self.child
            .wait()
            .context("waiting for the killed child process")?;
        Ok(())
    }
}

// `RealSpawner`'s tests shell out to `/bin/sh`, which doesn't exist on Windows; the whole
// module is unix-only rather than each test, so the imports aren't left unused elsewhere.
#[cfg(all(test, unix))]
mod tests {
    use super::{ExitState, ProcessHandle, ProcessSpawner, RealSpawner};
    use std::collections::HashMap;
    use std::path::PathBuf;
    use std::thread;
    use std::time::Duration;

    #[test]
    fn a_missing_program_cannot_be_spawned() {
        let spawner = RealSpawner;
        assert!(
            spawner
                .spawn(
                    &PathBuf::from("mwmbl-client-test-program-that-does-not-exist"),
                    &[],
                    &HashMap::new(),
                )
                .is_err()
        );
    }

    #[test]
    fn a_short_lived_process_is_reported_as_exited_with_its_code() {
        let spawner = RealSpawner;
        let mut handle = spawner
            .spawn(
                &PathBuf::from("/bin/sh"),
                &["-c", "exit 7"],
                &HashMap::new(),
            )
            .unwrap();

        for _ in 0..100 {
            if matches!(handle.poll().unwrap(), ExitState::Exited { .. }) {
                break;
            }
            thread::sleep(Duration::from_millis(20));
        }
        assert_eq!(handle.poll().unwrap(), ExitState::Exited { code: Some(7) });
    }

    #[test]
    fn stop_kills_a_still_running_process() {
        let spawner = RealSpawner;
        let mut handle = spawner
            .spawn(
                &PathBuf::from("/bin/sh"),
                &["-c", "sleep 30"],
                &HashMap::new(),
            )
            .unwrap();

        handle.stop().unwrap();

        assert!(matches!(handle.poll().unwrap(), ExitState::Exited { .. }));
    }
}
