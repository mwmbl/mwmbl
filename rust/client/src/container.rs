//! Parsing `docker inspect`, the "stable data source" the plan asks for: live env,
//! health and the compose project that created the container, if any.

use std::collections::BTreeMap;
use std::time::Duration;

use anyhow::Context;
use serde::Deserialize;

use crate::runner::CommandRunner;

/// How long `docker inspect` gets before it's treated as stuck.
const INSPECT_TIMEOUT: Duration = Duration::from_secs(10);

#[derive(Debug, Deserialize)]
struct InspectState {
    #[serde(rename = "Status")]
    status: String,
    #[serde(rename = "Health")]
    health: Option<InspectHealth>,
}

#[derive(Debug, Deserialize)]
struct InspectHealth {
    #[serde(rename = "Status")]
    status: String,
}

#[derive(Debug, Deserialize)]
struct InspectConfig {
    #[serde(rename = "Labels")]
    labels: BTreeMap<String, String>,
}

#[derive(Debug, Deserialize)]
struct InspectOutput {
    #[serde(rename = "State")]
    state: InspectState,
    #[serde(rename = "Config")]
    config: InspectConfig,
}

/// The health docker reports for a running container, when it has a `HEALTHCHECK`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Health {
    Starting,
    Healthy,
    Unhealthy,
}

/// What `docker inspect <container>` says about it right now.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ContainerInspect {
    /// Docker's `State.Status`: `running`, `exited`, `created`, ...
    pub status: String,
    /// `None` when the image has no `HEALTHCHECK`.
    pub health: Option<Health>,
    /// Compose stamps every container it creates with these; their absence means a
    /// container exists under this name but compose didn't create it.
    pub labels: BTreeMap<String, String>,
}

impl ContainerInspect {
    fn from_output(output: InspectOutput) -> Self {
        Self {
            status: output.state.status,
            health: output
                .state
                .health
                .map(|health| match health.status.as_str() {
                    "healthy" => Health::Healthy,
                    "unhealthy" => Health::Unhealthy,
                    _ => Health::Starting,
                }),
            labels: output.config.labels,
        }
    }
}

/// Looks up a container by name.
///
/// Returns `Ok(None)` for the one case that's a normal, expected outcome here: no
/// container by that name exists yet, because this is a fresh install. Any other
/// failure - permission denied, a daemon that's gone away, output that isn't the JSON we
/// expect - is a real error and is returned as one.
///
/// # Errors
///
/// Fails if `docker inspect` couldn't be run, failed for a reason other than "no such
/// container", or its output didn't parse as the shape we expect.
pub fn inspect_container(
    runner: &impl CommandRunner,
    name: &str,
) -> anyhow::Result<Option<ContainerInspect>> {
    let output = runner
        .run(
            "docker",
            &["inspect", "--format", "{{json .}}", name],
            INSPECT_TIMEOUT,
        )
        .with_context(|| format!("running `docker inspect {name}`"))?;

    if !output.success {
        let stderr = output.stderr.to_lowercase();
        if stderr.contains("no such object") || stderr.contains("no such container") {
            return Ok(None);
        }
        anyhow::bail!("`docker inspect {name}` failed: {}", output.stderr.trim());
    }

    let parsed: InspectOutput = serde_json::from_str(&output.stdout)
        .with_context(|| format!("parsing `docker inspect {name}` output:\n{}", output.stdout))?;
    Ok(Some(ContainerInspect::from_output(parsed)))
}

#[cfg(test)]
mod tests {
    use super::{Health, inspect_container};
    use crate::fake_runner::{FakeRunner, ScriptedCall};
    use crate::runner::CommandOutput;

    #[test]
    fn missing_container_is_none() {
        let runner = FakeRunner::new(vec![ScriptedCall::new(
            "docker",
            vec!["inspect", "--format", "{{json .}}", "mwmbl-crawler"],
            Ok(CommandOutput::failure(
                "Error: No such object: mwmbl-crawler",
            )),
        )]);

        assert_eq!(inspect_container(&runner, "mwmbl-crawler").unwrap(), None);
        runner.assert_script_exhausted();
    }

    #[test]
    fn other_failure_is_an_error() {
        let runner = FakeRunner::new(vec![ScriptedCall::new(
            "docker",
            vec!["inspect", "--format", "{{json .}}", "mwmbl-crawler"],
            Ok(CommandOutput::failure("permission denied")),
        )]);

        assert!(inspect_container(&runner, "mwmbl-crawler").is_err());
        runner.assert_script_exhausted();
    }

    #[test]
    fn healthy_container_parses_state_health_and_labels() {
        let json = r#"{
            "State": {"Status": "running", "Health": {"Status": "healthy"}},
            "Config": {"Labels": {
                "com.docker.compose.project.working_dir": "/home/alice/mwmbl-client",
                "com.docker.compose.project.config_files": "/home/alice/mwmbl-client/docker-compose.yaml"
            }}
        }"#;
        let runner = FakeRunner::new(vec![ScriptedCall::new(
            "docker",
            vec!["inspect", "--format", "{{json .}}", "mwmbl-crawler"],
            Ok(CommandOutput::success(json)),
        )]);

        let inspect = inspect_container(&runner, "mwmbl-crawler")
            .unwrap()
            .unwrap();
        assert_eq!(inspect.status, "running");
        assert_eq!(inspect.health, Some(Health::Healthy));
        assert_eq!(
            inspect.labels.get("com.docker.compose.project.working_dir"),
            Some(&"/home/alice/mwmbl-client".to_owned())
        );
        runner.assert_script_exhausted();
    }

    #[test]
    fn container_without_a_healthcheck_has_no_health() {
        let json = r#"{"State": {"Status": "running", "Health": null}, "Config": {"Labels": {}}}"#;
        let runner = FakeRunner::new(vec![ScriptedCall::new(
            "docker",
            vec!["inspect", "--format", "{{json .}}", "mwmbl-crawler"],
            Ok(CommandOutput::success(json)),
        )]);

        let inspect = inspect_container(&runner, "mwmbl-crawler")
            .unwrap()
            .unwrap();
        assert_eq!(inspect.health, None);
        runner.assert_script_exhausted();
    }
}
