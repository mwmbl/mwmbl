//! Running `docker compose` against a [`ComposeProject`](crate::project::ComposeProject):
//! up, down, pull, and status.

use std::time::Duration;

use anyhow::Context;
use serde::Deserialize;

use crate::project::ComposeProject;
use crate::runner::CommandRunner;

/// Bringing the project up (an image pull first) can take minutes on a slow connection;
/// everything else is local and should be quick.
const UP_DOWN_TIMEOUT: Duration = Duration::from_mins(10);
const STATUS_TIMEOUT: Duration = Duration::from_secs(10);

fn compose_args(project: &ComposeProject) -> anyhow::Result<Vec<String>> {
    let working_dir = project
        .working_dir
        .to_str()
        .ok_or_else(|| anyhow::anyhow!("project directory isn't valid UTF-8"))?;
    let mut args = vec![
        "compose".to_owned(),
        "--project-directory".to_owned(),
        working_dir.to_owned(),
    ];
    for config_file in &project.config_files {
        let config_file = config_file
            .to_str()
            .ok_or_else(|| anyhow::anyhow!("compose file path isn't valid UTF-8"))?;
        args.push("-f".to_owned());
        args.push(config_file.to_owned());
    }
    Ok(args)
}

fn run_compose(
    runner: &impl CommandRunner,
    project: &ComposeProject,
    subcommand: &[&str],
    timeout: Duration,
) -> anyhow::Result<crate::runner::CommandOutput> {
    let mut args = compose_args(project)?;
    args.extend(subcommand.iter().map(|arg| (*arg).to_owned()));
    let args: Vec<&str> = args.iter().map(String::as_str).collect();

    let output = runner
        .run("docker", &args, timeout)
        .with_context(|| format!("running `docker {}`", args.join(" ")))?;
    anyhow::ensure!(
        output.success,
        "`docker {}` failed: {}",
        args.join(" "),
        output.stderr.trim()
    );
    Ok(output)
}

/// Pulls the images the project's compose file references.
///
/// # Errors
///
/// Fails if `docker compose pull` couldn't be run or exited non-zero - most commonly, no
/// network.
pub fn pull(runner: &impl CommandRunner, project: &ComposeProject) -> anyhow::Result<()> {
    run_compose(runner, project, &["pull"], UP_DOWN_TIMEOUT).map(|_| ())
}

/// Creates and starts the project's containers, recreating any whose config changed.
///
/// # Errors
///
/// Fails if `docker compose up -d` couldn't be run or exited non-zero.
pub fn up(runner: &impl CommandRunner, project: &ComposeProject) -> anyhow::Result<()> {
    run_compose(runner, project, &["up", "-d"], UP_DOWN_TIMEOUT).map(|_| ())
}

/// Stops and removes the project's containers, leaving its volumes alone.
///
/// # Errors
///
/// Fails if `docker compose down` couldn't be run or exited non-zero.
pub fn down(runner: &impl CommandRunner, project: &ComposeProject) -> anyhow::Result<()> {
    run_compose(runner, project, &["down"], UP_DOWN_TIMEOUT).map(|_| ())
}

#[derive(Debug, Deserialize)]
struct ComposePsEntry {
    #[serde(rename = "Service")]
    service: String,
    #[serde(rename = "State")]
    state: String,
    #[serde(rename = "Health")]
    health: String,
}

/// One service's state, as `docker compose ps` reports it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ServiceStatus {
    pub service: String,
    /// `running`, `exited`, ...
    pub state: String,
    /// Empty when the service's image has no `HEALTHCHECK`.
    pub health: String,
}

/// Lists the project's services and their current state.
///
/// # Errors
///
/// Fails if `docker compose ps` couldn't be run, exited non-zero, or printed something
/// that isn't the JSON Lines format `--format json` promises.
pub fn status(
    runner: &impl CommandRunner,
    project: &ComposeProject,
) -> anyhow::Result<Vec<ServiceStatus>> {
    let output = run_compose(runner, project, &["ps", "--format", "json"], STATUS_TIMEOUT)?;
    // `docker compose ps --format json` prints one JSON object per line, not a JSON array.
    output
        .stdout
        .lines()
        .filter(|line| !line.trim().is_empty())
        .map(|line| {
            let entry: ComposePsEntry = serde_json::from_str(line)
                .with_context(|| format!("parsing `docker compose ps` line:\n{line}"))?;
            Ok(ServiceStatus {
                service: entry.service,
                state: entry.state,
                health: entry.health,
            })
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::{pull, status, up};
    use crate::fake_runner::{FakeRunner, ScriptedCall};
    use crate::project::ComposeProject;
    use crate::runner::CommandOutput;
    use std::path::PathBuf;

    fn project() -> ComposeProject {
        ComposeProject {
            working_dir: PathBuf::from("/srv/mwmbl"),
            config_files: vec![PathBuf::from("/srv/mwmbl/docker-compose.yaml")],
        }
    }

    #[test]
    fn up_builds_the_expected_argv() {
        let runner = FakeRunner::new(vec![ScriptedCall::new(
            "docker",
            vec![
                "compose",
                "--project-directory",
                "/srv/mwmbl",
                "-f",
                "/srv/mwmbl/docker-compose.yaml",
                "up",
                "-d",
            ],
            Ok(CommandOutput::success("")),
        )]);

        up(&runner, &project()).unwrap();
        runner.assert_script_exhausted();
    }

    #[test]
    fn pull_failure_is_reported() {
        let runner = FakeRunner::new(vec![ScriptedCall::new(
            "docker",
            vec![
                "compose",
                "--project-directory",
                "/srv/mwmbl",
                "-f",
                "/srv/mwmbl/docker-compose.yaml",
                "pull",
            ],
            Ok(CommandOutput::failure("no such host")),
        )]);

        assert!(pull(&runner, &project()).is_err());
        runner.assert_script_exhausted();
    }

    #[test]
    fn status_parses_json_lines() {
        let stdout = concat!(
            r#"{"Service":"mwmbl-crawler","State":"running","Health":"healthy"}"#,
            "\n"
        );
        let runner = FakeRunner::new(vec![ScriptedCall::new(
            "docker",
            vec![
                "compose",
                "--project-directory",
                "/srv/mwmbl",
                "-f",
                "/srv/mwmbl/docker-compose.yaml",
                "ps",
                "--format",
                "json",
            ],
            Ok(CommandOutput::success(stdout)),
        )]);

        let services = status(&runner, &project()).unwrap();
        assert_eq!(services.len(), 1);
        assert_eq!(services[0].service, "mwmbl-crawler");
        assert_eq!(services[0].state, "running");
        assert_eq!(services[0].health, "healthy");
        runner.assert_script_exhausted();
    }
}
