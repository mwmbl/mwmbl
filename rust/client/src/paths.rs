//! Where the client keeps its settings and the crawler's data, without the user ever
//! needing to pick a folder.
//!
//! The crawler always runs with a `HOME` the client chooses (see
//! [`crate::settings::Settings::to_env`]), rather than the OS's own home directory -
//! partly so a Windows build doesn't depend on `HOME` being set (it normally isn't), and
//! partly so uninstalling is just deleting this one directory.

use std::path::PathBuf;

use anyhow::Context;

/// The directories the client owns: `config_dir` for `client.toml`, `data_dir` for the
/// crawler's `HOME` (its `.mwmbl` subdirectory - the bloom filter and health file).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AppDirs {
    pub config_dir: PathBuf,
    pub data_dir: PathBuf,
}

const APP_DIR_NAME: &str = "mwmbl-client";

/// The environment variables each platform's convention reads from, passed in explicitly
/// so resolution is a pure function of its inputs and testable without mutating the real
/// process environment.
#[derive(Debug, Clone, Copy, Default)]
pub struct Env<'a> {
    pub home: Option<&'a str>,
    pub xdg_config_home: Option<&'a str>,
    pub xdg_data_home: Option<&'a str>,
    pub appdata: Option<&'a str>,
    pub local_appdata: Option<&'a str>,
}

/// Resolves the app's directories from the environment variables convention would read,
/// without touching the real process environment.
///
/// # Errors
///
/// Fails if the variable the current platform's convention relies on isn't set.
pub fn resolve(env: Env) -> anyhow::Result<AppDirs> {
    if cfg!(target_os = "windows") {
        let roaming = env.appdata.context("%APPDATA% is not set")?;
        let local = env.local_appdata.unwrap_or(roaming);
        Ok(AppDirs {
            config_dir: PathBuf::from(roaming).join(APP_DIR_NAME),
            data_dir: PathBuf::from(local).join(APP_DIR_NAME),
        })
    } else if cfg!(target_os = "macos") {
        let home = env.home.context("$HOME is not set")?;
        let support = PathBuf::from(home).join("Library/Application Support");
        Ok(AppDirs {
            config_dir: support.join(APP_DIR_NAME),
            data_dir: support.join(APP_DIR_NAME),
        })
    } else {
        let home = env.home.context("$HOME is not set")?;
        let config_base = env
            .xdg_config_home
            .map_or_else(|| PathBuf::from(home).join(".config"), PathBuf::from);
        let data_base = env
            .xdg_data_home
            .map_or_else(|| PathBuf::from(home).join(".local/share"), PathBuf::from);
        Ok(AppDirs {
            config_dir: config_base.join(APP_DIR_NAME),
            data_dir: data_base.join(APP_DIR_NAME),
        })
    }
}

/// Resolves the app's directories from the real environment this process is running in.
///
/// # Errors
///
/// Fails if the variable the current platform's convention relies on isn't set.
pub fn app_dirs() -> anyhow::Result<AppDirs> {
    resolve(Env {
        home: std::env::var("HOME").ok().as_deref(),
        xdg_config_home: std::env::var("XDG_CONFIG_HOME").ok().as_deref(),
        xdg_data_home: std::env::var("XDG_DATA_HOME").ok().as_deref(),
        appdata: std::env::var("APPDATA").ok().as_deref(),
        local_appdata: std::env::var("LOCALAPPDATA").ok().as_deref(),
    })
}

#[cfg(test)]
mod tests {
    use super::{Env, resolve};

    #[cfg(target_os = "linux")]
    #[test]
    fn linux_defaults_to_dot_config_and_dot_local_share() {
        let dirs = resolve(Env {
            home: Some("/home/alice"),
            ..Env::default()
        })
        .unwrap();
        assert_eq!(
            dirs.config_dir,
            std::path::PathBuf::from("/home/alice/.config/mwmbl-client")
        );
        assert_eq!(
            dirs.data_dir,
            std::path::PathBuf::from("/home/alice/.local/share/mwmbl-client")
        );
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn linux_honours_xdg_overrides() {
        let dirs = resolve(Env {
            home: Some("/home/alice"),
            xdg_config_home: Some("/mnt/config"),
            xdg_data_home: Some("/mnt/data"),
            ..Env::default()
        })
        .unwrap();
        assert_eq!(
            dirs.config_dir,
            std::path::PathBuf::from("/mnt/config/mwmbl-client")
        );
        assert_eq!(
            dirs.data_dir,
            std::path::PathBuf::from("/mnt/data/mwmbl-client")
        );
    }

    #[cfg(target_os = "windows")]
    #[test]
    fn windows_uses_appdata_and_localappdata() {
        let dirs = resolve(Env {
            appdata: Some(r"C:\Users\alice\AppData\Roaming"),
            local_appdata: Some(r"C:\Users\alice\AppData\Local"),
            ..Env::default()
        })
        .unwrap();
        assert_eq!(
            dirs.config_dir,
            std::path::PathBuf::from(r"C:\Users\alice\AppData\Roaming\mwmbl-client")
        );
        assert_eq!(
            dirs.data_dir,
            std::path::PathBuf::from(r"C:\Users\alice\AppData\Local\mwmbl-client")
        );
    }

    #[cfg(target_os = "windows")]
    #[test]
    fn windows_without_localappdata_falls_back_to_appdata() {
        let dirs = resolve(Env {
            appdata: Some(r"C:\Users\alice\AppData\Roaming"),
            ..Env::default()
        })
        .unwrap();
        assert_eq!(
            dirs.data_dir,
            std::path::PathBuf::from(r"C:\Users\alice\AppData\Roaming\mwmbl-client")
        );
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn macos_uses_application_support() {
        let dirs = resolve(Env {
            home: Some("/Users/alice"),
            ..Env::default()
        })
        .unwrap();
        assert_eq!(
            dirs.config_dir,
            std::path::PathBuf::from("/Users/alice/Library/Application Support/mwmbl-client")
        );
        assert_eq!(
            dirs.data_dir,
            std::path::PathBuf::from("/Users/alice/Library/Application Support/mwmbl-client")
        );
    }

    #[test]
    fn missing_required_variable_is_an_error() {
        assert!(resolve(Env::default()).is_err());
    }
}
