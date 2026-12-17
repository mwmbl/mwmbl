//! Deciding which compose project the app should drive: adopt an existing
//! `mwmbl-crawler` container's project, or set up its own app-owned one.
//!
//! `container_name: mwmbl-crawler` is fixed in the repo's compose file, so two compose
//! projects both naming that container would collide. Adopting the existing project
//! (when the label tells us where it lives) avoids that; a fresh install gets its own
//! directory instead.

use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};

use anyhow::Context;

use crate::container::{ContainerInspect, inspect_container};
use crate::runner::CommandRunner;

/// The container's fixed name, shared with the repo's `docker-compose.yml`.
pub const CONTAINER_NAME: &str = "mwmbl-crawler";

/// The file name the app writes its own compose project under.
pub const COMPOSE_FILE_NAME: &str = "docker-compose.yaml";

/// The file name the app reads and edits settings in.
pub const ENV_FILE_NAME: &str = ".env";

const WORKING_DIR_LABEL: &str = "com.docker.compose.project.working_dir";
const CONFIG_FILES_LABEL: &str = "com.docker.compose.project.config_files";

/// A compose project the app can run `docker compose` commands against.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ComposeProject {
    pub working_dir: PathBuf,
    pub config_files: Vec<PathBuf>,
}

impl ComposeProject {
    /// Reads the project's location back out of the labels compose stamps on every
    /// container it creates.
    ///
    /// # Errors
    ///
    /// Fails if the container exists but is missing either label, which means some other
    /// tool created it - not compose, and not us.
    pub fn from_labels(labels: &BTreeMap<String, String>) -> anyhow::Result<Self> {
        let working_dir = labels
            .get(WORKING_DIR_LABEL)
            .ok_or_else(|| anyhow::anyhow!("container has no `{WORKING_DIR_LABEL}` label"))?;
        let config_files = labels
            .get(CONFIG_FILES_LABEL)
            .ok_or_else(|| anyhow::anyhow!("container has no `{CONFIG_FILES_LABEL}` label"))?;

        Ok(Self {
            working_dir: PathBuf::from(working_dir),
            config_files: config_files.split(',').map(PathBuf::from).collect(),
        })
    }

    /// The app's own project: one compose file, in its own directory.
    #[must_use]
    pub fn owned_by_app(app_dir: &Path) -> Self {
        Self {
            working_dir: app_dir.to_path_buf(),
            config_files: vec![app_dir.join(COMPOSE_FILE_NAME)],
        }
    }

    /// Where this project's `.env` lives.
    #[must_use]
    pub fn env_path(&self) -> PathBuf {
        self.working_dir.join(ENV_FILE_NAME)
    }
}

/// Where the `mwmbl-crawler` container's compose project is, or that there isn't one
/// yet.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ProjectSource {
    /// An existing container, created by compose at this location.
    Adopted(ComposeProject),
    /// No `mwmbl-crawler` container exists: nothing to adopt.
    NotFound,
}

/// Looks for an existing `mwmbl-crawler` container and, if compose created it, where its
/// project lives.
///
/// # Errors
///
/// Fails if `docker inspect` fails for a reason other than "no such container", or the
/// container exists but wasn't created by compose (see [`ComposeProject::from_labels`]).
pub fn discover(runner: &impl CommandRunner) -> anyhow::Result<ProjectSource> {
    match inspect_container(runner, CONTAINER_NAME)? {
        None => Ok(ProjectSource::NotFound),
        Some(ContainerInspect { labels, .. }) => Ok(ProjectSource::Adopted(
            ComposeProject::from_labels(&labels)?,
        )),
    }
}

/// Sets up the app's own compose project directory for a fresh install, writing (or
/// rewriting) the embedded compose file. Never touches an existing `.env`: that's the
/// user's settings, not ours to regenerate.
///
/// # Errors
///
/// Fails if the directory or compose file can't be created.
pub fn ensure_fresh_project(
    app_dir: &Path,
    embedded_compose: &str,
) -> anyhow::Result<ComposeProject> {
    fs::create_dir_all(app_dir).with_context(|| format!("creating {}", app_dir.display()))?;
    let project = ComposeProject::owned_by_app(app_dir);
    let Some(compose_path) = project.config_files.first() else {
        anyhow::bail!("an app-owned project always has exactly one compose file");
    };
    fs::write(compose_path, embedded_compose)
        .with_context(|| format!("writing {}", compose_path.display()))?;
    Ok(project)
}

#[cfg(test)]
mod tests {
    use super::{ComposeProject, ENV_FILE_NAME, ProjectSource, discover, ensure_fresh_project};
    use crate::fake_runner::{FakeRunner, ScriptedCall};
    use crate::runner::CommandOutput;
    use std::path::{Path, PathBuf};
    use std::sync::atomic::{AtomicU32, Ordering};

    #[test]
    fn missing_container_has_no_project_to_adopt() {
        let runner = FakeRunner::new(vec![ScriptedCall::new(
            "docker",
            vec!["inspect", "--format", "{{json .}}", "mwmbl-crawler"],
            Ok(CommandOutput::failure(
                "Error: No such object: mwmbl-crawler",
            )),
        )]);

        assert_eq!(discover(&runner).unwrap(), ProjectSource::NotFound);
        runner.assert_script_exhausted();
    }

    #[test]
    fn existing_container_is_adopted_from_its_labels() {
        let json = r#"{
            "State": {"Status": "running", "Health": null},
            "Config": {"Labels": {
                "com.docker.compose.project.working_dir": "/srv/mwmbl",
                "com.docker.compose.project.config_files": "/srv/mwmbl/docker-compose.yml"
            }}
        }"#;
        let runner = FakeRunner::new(vec![ScriptedCall::new(
            "docker",
            vec!["inspect", "--format", "{{json .}}", "mwmbl-crawler"],
            Ok(CommandOutput::success(json)),
        )]);

        assert_eq!(
            discover(&runner).unwrap(),
            ProjectSource::Adopted(ComposeProject {
                working_dir: PathBuf::from("/srv/mwmbl"),
                config_files: vec![PathBuf::from("/srv/mwmbl/docker-compose.yml")],
            })
        );
        runner.assert_script_exhausted();
    }

    #[test]
    fn container_without_compose_labels_is_an_error() {
        let json = r#"{"State": {"Status": "running", "Health": null}, "Config": {"Labels": {}}}"#;
        let runner = FakeRunner::new(vec![ScriptedCall::new(
            "docker",
            vec!["inspect", "--format", "{{json .}}", "mwmbl-crawler"],
            Ok(CommandOutput::success(json)),
        )]);

        assert!(discover(&runner).is_err());
        runner.assert_script_exhausted();
    }

    #[test]
    fn fresh_project_writes_compose_but_not_env() {
        let tmp = TempDir::new();
        let project = ensure_fresh_project(tmp.path(), "services: {}\n").unwrap();

        let compose_path = project.config_files.first().unwrap();
        assert_eq!(
            std::fs::read_to_string(compose_path).unwrap(),
            "services: {}\n"
        );
        assert!(!project.env_path().exists());
        assert_eq!(project.env_path(), tmp.path().join(ENV_FILE_NAME));
    }

    #[test]
    fn fresh_project_does_not_clobber_an_existing_env_file() {
        let tmp = TempDir::new();
        std::fs::create_dir_all(tmp.path()).unwrap();
        std::fs::write(tmp.path().join(ENV_FILE_NAME), "MWMBL_API_KEY=secret\n").unwrap();

        ensure_fresh_project(tmp.path(), "services: {}\n").unwrap();

        assert_eq!(
            std::fs::read_to_string(tmp.path().join(ENV_FILE_NAME)).unwrap(),
            "MWMBL_API_KEY=secret\n"
        );
    }

    /// A process-and-call-unique scratch directory under the system temp dir, removed
    /// when dropped.
    struct TempDir(PathBuf);

    impl TempDir {
        fn new() -> Self {
            static COUNTER: AtomicU32 = AtomicU32::new(0);
            let path = std::env::temp_dir().join(format!(
                "mwmbl-client-test-{}-{}",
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
