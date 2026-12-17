//! Detecting whether `docker` is usable at all: installed, daemon reachable, and the
//! current user has permission to talk to it.
//!
//! This is the first thing the app checks, before it ever looks for the crawler
//! container - the three states here cover the "first-run diagnostics" screen the plan
//! calls for.

use std::time::Duration;

use anyhow::Context;

use crate::runner::{CommandError, CommandRunner};

/// What stopped `docker info` from succeeding.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DaemonUnreachableReason {
    /// The user can't talk to the Docker socket (the fix is usually `usermod -aG docker`,
    /// or Docker Desktop's permission prompt).
    PermissionDenied,
    /// The CLI is there but no daemon is listening (Docker Desktop isn't running, or the
    /// Linux service is stopped).
    NotRunning,
    /// Some other failure; `docker info`'s stderr, so the UI has something to show.
    Unknown(String),
}

/// The result of probing for a usable `docker`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DockerStatus {
    /// There's no `docker` on `PATH`.
    CliMissing,
    /// `docker` runs, but can't reach a daemon.
    DaemonUnreachable(DaemonUnreachableReason),
    /// `docker info` succeeded: a daemon is reachable, and the active context's name.
    Ready { context: String },
}

/// How long the detection probes wait before treating `docker` as stuck.
const PROBE_TIMEOUT: Duration = Duration::from_secs(10);

/// Probes `docker info` and classifies the result.
///
/// # Errors
///
/// Fails if `docker info` ran but its output couldn't be read, or if reading the active
/// context afterwards fails for a reason other than the daemon being unreachable.
pub fn detect(runner: &impl CommandRunner) -> anyhow::Result<DockerStatus> {
    match runner.run("docker", &["info", "--format", "{{json .}}"], PROBE_TIMEOUT) {
        Err(CommandError::ProgramNotFound) => Ok(DockerStatus::CliMissing),
        Err(CommandError::TimedOut) => Ok(DockerStatus::DaemonUnreachable(
            DaemonUnreachableReason::Unknown("`docker info` timed out".to_owned()),
        )),
        Err(CommandError::Other(err)) => Err(err.context("running `docker info`")),
        Ok(output) if !output.success => Ok(DockerStatus::DaemonUnreachable(
            classify_daemon_error(&output.stderr),
        )),
        Ok(_) => {
            let context = current_context(runner)?;
            Ok(DockerStatus::Ready { context })
        }
    }
}

fn classify_daemon_error(stderr: &str) -> DaemonUnreachableReason {
    let lower = stderr.to_lowercase();
    if lower.contains("permission denied") {
        DaemonUnreachableReason::PermissionDenied
    } else if lower.contains("cannot connect to the docker daemon") {
        DaemonUnreachableReason::NotRunning
    } else {
        DaemonUnreachableReason::Unknown(stderr.trim().to_owned())
    }
}

fn current_context(runner: &impl CommandRunner) -> anyhow::Result<String> {
    let output = runner
        .run("docker", &["context", "show"], PROBE_TIMEOUT)
        .context("running `docker context show`")?;
    anyhow::ensure!(
        output.success,
        "`docker context show` failed: {}",
        output.stderr.trim()
    );
    Ok(output.stdout.trim().to_owned())
}

#[cfg(test)]
mod tests {
    use super::{DaemonUnreachableReason, DockerStatus, detect};
    use crate::fake_runner::{FakeRunner, ScriptedCall};
    use crate::runner::{CommandError, CommandOutput};

    #[test]
    fn cli_missing_when_docker_cannot_be_spawned() {
        let runner = FakeRunner::new(vec![ScriptedCall::new(
            "docker",
            vec!["info", "--format", "{{json .}}"],
            Err(CommandError::ProgramNotFound),
        )]);

        assert_eq!(detect(&runner).unwrap(), DockerStatus::CliMissing);
        runner.assert_script_exhausted();
    }

    #[test]
    fn permission_denied_is_recognised() {
        let runner = FakeRunner::new(vec![ScriptedCall::new(
            "docker",
            vec!["info", "--format", "{{json .}}"],
            Ok(CommandOutput::failure(
                "permission denied while trying to connect to the Docker daemon socket",
            )),
        )]);

        assert_eq!(
            detect(&runner).unwrap(),
            DockerStatus::DaemonUnreachable(DaemonUnreachableReason::PermissionDenied)
        );
        runner.assert_script_exhausted();
    }

    #[test]
    fn daemon_not_running_is_recognised() {
        let runner = FakeRunner::new(vec![ScriptedCall::new(
            "docker",
            vec!["info", "--format", "{{json .}}"],
            Ok(CommandOutput::failure(
                "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?",
            )),
        )]);

        assert_eq!(
            detect(&runner).unwrap(),
            DockerStatus::DaemonUnreachable(DaemonUnreachableReason::NotRunning)
        );
        runner.assert_script_exhausted();
    }

    #[test]
    fn unknown_daemon_error_keeps_the_message() {
        let runner = FakeRunner::new(vec![ScriptedCall::new(
            "docker",
            vec!["info", "--format", "{{json .}}"],
            Ok(CommandOutput::failure("something unexpected happened")),
        )]);

        assert_eq!(
            detect(&runner).unwrap(),
            DockerStatus::DaemonUnreachable(DaemonUnreachableReason::Unknown(
                "something unexpected happened".to_owned()
            ))
        );
        runner.assert_script_exhausted();
    }

    #[test]
    fn ready_reads_the_active_context() {
        let runner = FakeRunner::new(vec![
            ScriptedCall::new(
                "docker",
                vec!["info", "--format", "{{json .}}"],
                Ok(CommandOutput::success("{}")),
            ),
            ScriptedCall::new(
                "docker",
                vec!["context", "show"],
                Ok(CommandOutput::success("desktop-linux\n")),
            ),
        ]);

        assert_eq!(
            detect(&runner).unwrap(),
            DockerStatus::Ready {
                context: "desktop-linux".to_owned()
            }
        );
        runner.assert_script_exhausted();
    }

    #[test]
    fn timed_out_probe_is_reported_as_unreachable() {
        let runner = FakeRunner::new(vec![ScriptedCall::new(
            "docker",
            vec!["info", "--format", "{{json .}}"],
            Err(CommandError::TimedOut),
        )]);

        assert_eq!(
            detect(&runner).unwrap(),
            DockerStatus::DaemonUnreachable(DaemonUnreachableReason::Unknown(
                "`docker info` timed out".to_owned()
            ))
        );
        runner.assert_script_exhausted();
    }
}
