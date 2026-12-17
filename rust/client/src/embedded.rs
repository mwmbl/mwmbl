//! The compose file the app embeds for a fresh install (see
//! [`crate::project::ensure_fresh_project`]).

/// The app's own compose project, for when there's no existing container to adopt.
pub const COMPOSE_YAML: &str = include_str!("../assets/docker-compose.yaml");

#[cfg(test)]
mod tests {
    use serde::Deserialize;
    use std::collections::{BTreeMap, BTreeSet};
    use std::path::Path;

    #[derive(Debug, Deserialize)]
    struct Compose {
        services: BTreeMap<String, Service>,
        volumes: BTreeMap<String, serde_yaml::Value>,
    }

    #[derive(Debug, Deserialize)]
    struct Service {
        image: String,
        container_name: String,
        environment: Vec<String>,
    }

    /// The crawler's dedicated compose file isn't shipped in the client app, which has no
    /// build context to offer it, but its runtime shape - image, container, volume, and
    /// which environment variables exist - must still match so an adopted install and a
    /// fresh one behave the same way.
    #[test]
    fn embedded_compose_stays_in_sync_with_repo_compose() {
        let repo_compose_path =
            Path::new(env!("CARGO_MANIFEST_DIR")).join("../../docker-compose.yml");
        let repo_compose_text = std::fs::read_to_string(&repo_compose_path)
            .unwrap_or_else(|err| panic!("reading {}: {err}", repo_compose_path.display()));

        let repo: Compose = serde_yaml::from_str(&repo_compose_text).unwrap();
        let embedded: Compose = serde_yaml::from_str(super::COMPOSE_YAML).unwrap();

        let (repo_name, repo_service) = repo.services.iter().next().unwrap();
        let (embedded_name, embedded_service) = embedded.services.iter().next().unwrap();
        assert_eq!(repo_name, embedded_name, "service name");
        assert_eq!(repo_service.image, embedded_service.image, "image");
        assert_eq!(
            repo_service.container_name, embedded_service.container_name,
            "container_name"
        );
        assert_eq!(
            env_var_names(&repo_service.environment),
            env_var_names(&embedded_service.environment),
            "environment variable names"
        );
        assert_eq!(
            repo.volumes.keys().collect::<BTreeSet<_>>(),
            embedded.volumes.keys().collect::<BTreeSet<_>>(),
            "volume names"
        );
    }

    /// `environment` entries look like `KEY=value` or `KEY=${KEY:-default}`; only the
    /// name on the left of `=` has to match between the two files.
    fn env_var_names(entries: &[String]) -> BTreeSet<&str> {
        entries
            .iter()
            .map(|entry| entry.split_once('=').map_or(entry.as_str(), |(key, _)| key))
            .collect()
    }
}
