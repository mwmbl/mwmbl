//! Reading and writing a compose `.env` file, preserving comments, blank lines and keys
//! the app doesn't know about - important for an adopted project, whose `.env` a
//! volunteer may already have hand-edited.

use std::fs;
use std::path::Path;

use anyhow::Context;

#[cfg(unix)]
use std::io::Write;
#[cfg(unix)]
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};

enum Line {
    /// `KEY=value`, keeping the original key spelling so a round trip without edits is
    /// byte-identical.
    Entry { key: String, value: String },
    /// A comment, blank line, or anything else we don't parse: kept verbatim.
    Other(String),
}

/// An in-memory `.env` file: an ordered list of entries and everything around them.
pub struct EnvFile {
    lines: Vec<Line>,
}

impl EnvFile {
    /// Parses `.env` content. Any line without a bare `KEY=value` shape - comments,
    /// blank lines, `export KEY=value` - is kept as-is and never touched by `set`.
    #[must_use]
    pub fn parse(content: &str) -> Self {
        let lines = content
            .lines()
            .map(|line| match parse_entry(line) {
                Some((key, value)) => Line::Entry { key, value },
                None => Line::Other(line.to_owned()),
            })
            .collect();
        Self { lines }
    }

    /// Reads and parses a `.env` file. An absent file is a fresh install, which is a
    /// normal, expected shape here, not a failure: it returns an empty file rather than
    /// an error.
    ///
    /// # Errors
    ///
    /// Fails if the file exists but can't be read.
    pub fn load(path: &Path) -> anyhow::Result<Self> {
        match fs::read_to_string(path) {
            Ok(content) => Ok(Self::parse(&content)),
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(Self::parse("")),
            Err(err) => Err(err).with_context(|| format!("reading {}", path.display())),
        }
    }

    /// The current value for `key`, if it's set.
    #[must_use]
    pub fn get(&self, key: &str) -> Option<&str> {
        self.lines.iter().find_map(|line| match line {
            Line::Entry { key: k, value } if k == key => Some(value.as_str()),
            _ => None,
        })
    }

    /// Sets `key` to `value`, updating it in place if present, or appending a new entry
    /// at the end otherwise.
    pub fn set(&mut self, key: &str, value: &str) {
        for line in &mut self.lines {
            if let Line::Entry { key: k, value: v } = line
                && k == key
            {
                value.clone_into(v);
                return;
            }
        }
        self.lines.push(Line::Entry {
            key: key.to_owned(),
            value: value.to_owned(),
        });
    }

    /// Renders the file back to text. A line that was never changed should round-trip
    /// unchanged, including comments and formatting this parser doesn't understand.
    #[must_use]
    pub fn render(&self) -> String {
        let mut out = String::new();
        for line in &self.lines {
            match line {
                Line::Entry { key, value } => {
                    out.push_str(key);
                    out.push('=');
                    out.push_str(value);
                }
                Line::Other(raw) => out.push_str(raw),
            }
            out.push('\n');
        }
        out
    }

    /// Writes the file, secrets among its values, so with `0600` permissions on Unix,
    /// set atomically at creation rather than after the fact - so a secret is never
    /// briefly world- or group-readable. There's no equivalent concept to set on
    /// Windows.
    ///
    /// # Errors
    ///
    /// Fails if the file can't be written, or (on Unix) opened with the restrictive mode.
    pub fn save(&self, path: &Path) -> anyhow::Result<()> {
        write_owner_only(path, &self.render())
    }
}

#[cfg(unix)]
fn write_owner_only(path: &Path, content: &str) -> anyhow::Result<()> {
    let mut file = fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(path)
        .with_context(|| format!("opening {}", path.display()))?;
    // `mode` above only restricts permissions when `open` creates the file; an adopted
    // project's pre-existing `.env` keeps whatever permissions it already had unless we
    // set them here too.
    file.set_permissions(fs::Permissions::from_mode(0o600))
        .with_context(|| format!("setting permissions on {}", path.display()))?;
    file.write_all(content.as_bytes())
        .with_context(|| format!("writing {}", path.display()))
}

#[cfg(not(unix))]
fn write_owner_only(path: &Path, content: &str) -> anyhow::Result<()> {
    fs::write(path, content).with_context(|| format!("writing {}", path.display()))
}

/// Splits `KEY=value`. Comments (`#...`), blank lines, and anything without an `=` are
/// not entries.
fn parse_entry(line: &str) -> Option<(String, String)> {
    let trimmed = line.trim_start();
    if trimmed.is_empty() || trimmed.starts_with('#') {
        return None;
    }
    let (key, value) = line.split_once('=')?;
    let key = key.trim();
    if key.is_empty() || !key.chars().all(|c| c.is_ascii_alphanumeric() || c == '_') {
        return None;
    }
    Some((key.to_owned(), value.to_owned()))
}

#[cfg(test)]
mod tests {
    use super::EnvFile;

    #[test]
    fn get_reads_an_existing_key() {
        let env = EnvFile::parse("MWMBL_API_KEY=abc123\nMWMBL_CONTACT_INFO=me@example.com\n");
        assert_eq!(env.get("MWMBL_API_KEY"), Some("abc123"));
        assert_eq!(env.get("MWMBL_CONTACT_INFO"), Some("me@example.com"));
        assert_eq!(env.get("MISSING"), None);
    }

    #[test]
    fn set_updates_an_existing_key_in_place() {
        let mut env = EnvFile::parse("# a comment\nMWMBL_API_KEY=old\nMWMBL_DEVICE_NAME=\n");
        env.set("MWMBL_API_KEY", "new");
        assert_eq!(
            env.render(),
            "# a comment\nMWMBL_API_KEY=new\nMWMBL_DEVICE_NAME=\n"
        );
    }

    #[test]
    fn set_appends_a_new_key() {
        let mut env = EnvFile::parse("MWMBL_API_KEY=abc\n");
        env.set("MWMBL_CONTACT_INFO", "me@example.com");
        assert_eq!(
            env.render(),
            "MWMBL_API_KEY=abc\nMWMBL_CONTACT_INFO=me@example.com\n"
        );
    }

    #[test]
    fn comments_and_blank_lines_round_trip_unchanged() {
        let content = "# header comment\n\nMWMBL_API_KEY=abc\n\n# trailing comment\n";
        let env = EnvFile::parse(content);
        assert_eq!(env.render(), content);
    }

    #[test]
    fn unknown_keys_are_preserved_for_an_adopted_env_file() {
        let content = "SOME_OTHER_TOOLS_VAR=kept\nMWMBL_API_KEY=abc\n";
        let mut env = EnvFile::parse(content);
        env.set("MWMBL_API_KEY", "def");
        assert_eq!(
            env.render(),
            "SOME_OTHER_TOOLS_VAR=kept\nMWMBL_API_KEY=def\n"
        );
    }

    #[cfg(unix)]
    #[test]
    fn save_writes_owner_only_permissions() {
        use std::os::unix::fs::PermissionsExt;

        let path = std::env::temp_dir().join(format!(
            "mwmbl-client-test-env-perms-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        EnvFile::parse("MWMBL_API_KEY=secret\n")
            .save(&path)
            .unwrap();

        let mode = std::fs::metadata(&path).unwrap().permissions().mode();
        assert_eq!(mode & 0o777, 0o600);

        std::fs::remove_file(&path).unwrap();
    }

    #[test]
    fn loading_a_missing_file_is_an_empty_file_not_an_error() {
        let missing = std::path::Path::new("/nonexistent/does-not-exist/.env");
        let env = EnvFile::load(missing).unwrap();
        assert_eq!(env.render(), "");
    }
}
