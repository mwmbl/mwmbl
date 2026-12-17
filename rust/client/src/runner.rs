//! Running `docker` as argv, never a shell, with a timeout and a result type that tells
//! "the command isn't installed" apart from "it ran and failed".

use std::io::{self, Read};
use std::process::{Child, Command, Stdio};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};

use anyhow::Context;

/// The outcome of a command that launched, whether or not it exited zero. Callers that
/// care why it failed read `stderr`; callers that just need "did it work" read `success`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CommandOutput {
    pub success: bool,
    pub stdout: String,
    pub stderr: String,
}

impl CommandOutput {
    #[must_use]
    pub fn success(stdout: impl Into<String>) -> Self {
        Self {
            success: true,
            stdout: stdout.into(),
            stderr: String::new(),
        }
    }

    #[must_use]
    pub fn failure(stderr: impl Into<String>) -> Self {
        Self {
            success: false,
            stdout: String::new(),
            stderr: stderr.into(),
        }
    }
}

/// Why a command didn't produce a [`CommandOutput`] at all.
#[derive(Debug)]
pub enum CommandError {
    /// The program isn't on `PATH` (or, on Windows, isn't a known command) - there was
    /// never a process to wait on.
    ProgramNotFound,
    /// It launched, but didn't finish within the timeout, so it was killed.
    TimedOut,
    /// Anything else: failed to spawn for another reason, a pipe broke, output wasn't
    /// UTF-8.
    Other(anyhow::Error),
}

impl std::fmt::Display for CommandError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            CommandError::ProgramNotFound => write!(f, "program not found"),
            CommandError::TimedOut => write!(f, "command timed out"),
            CommandError::Other(err) => write!(f, "{err}"),
        }
    }
}

impl std::error::Error for CommandError {}

/// Runs an external command. The production implementation is [`RealRunner`]; tests use
/// `fake_runner::FakeRunner` to script `docker`'s output without a real daemon.
pub trait CommandRunner {
    /// Runs `program` with `args`, killing it if it hasn't exited within `timeout`.
    ///
    /// # Errors
    ///
    /// Fails if `program` isn't found, the command doesn't finish within `timeout`, or it
    /// otherwise couldn't be run to completion.
    fn run(
        &self,
        program: &str,
        args: &[&str],
        timeout: Duration,
    ) -> Result<CommandOutput, CommandError>;
}

/// Runs commands with `std::process::Command`, enforcing the timeout by polling the
/// child and killing it if the deadline passes.
#[derive(Debug, Default, Clone, Copy)]
pub struct RealRunner;

/// How often `RealRunner` polls a running child for exit, between spawning it and the
/// timeout.
const POLL_INTERVAL: Duration = Duration::from_millis(20);

impl CommandRunner for RealRunner {
    fn run(
        &self,
        program: &str,
        args: &[&str],
        timeout: Duration,
    ) -> Result<CommandOutput, CommandError> {
        let mut child = match Command::new(program)
            .args(args)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
        {
            Ok(child) => child,
            Err(err) if err.kind() == io::ErrorKind::NotFound => {
                return Err(CommandError::ProgramNotFound);
            }
            Err(err) => {
                return Err(CommandError::Other(
                    anyhow::Error::new(err).context(format!("spawning `{program}`")),
                ));
            }
        };

        let stdout_reader = spawn_reader(child.stdout.take());
        let stderr_reader = spawn_reader(child.stderr.take());

        match wait_with_timeout(&mut child, timeout) {
            Outcome::Exited(status) => {
                let stdout = join_reader(&stdout_reader).map_err(CommandError::Other)?;
                let stderr = join_reader(&stderr_reader).map_err(CommandError::Other)?;
                Ok(CommandOutput {
                    success: status.success(),
                    stdout,
                    stderr,
                })
            }
            Outcome::TimedOut => {
                if let Err(err) = child.kill() {
                    eprintln!("killing timed-out `{program}`: {err}");
                }
                if let Err(err) = child.wait() {
                    eprintln!("waiting for timed-out `{program}` after kill: {err}");
                }
                // Drain the reader threads so the timeout doesn't leave them blocked
                // sending to a receiver nobody's waiting on; their output is moot once
                // the command has been killed.
                if let Err(err) = join_reader(&stdout_reader) {
                    eprintln!("reading stdout of timed-out `{program}`: {err}");
                }
                if let Err(err) = join_reader(&stderr_reader) {
                    eprintln!("reading stderr of timed-out `{program}`: {err}");
                }
                Err(CommandError::TimedOut)
            }
        }
    }
}

enum Outcome {
    Exited(std::process::ExitStatus),
    TimedOut,
}

fn wait_with_timeout(child: &mut Child, timeout: Duration) -> Outcome {
    let deadline = Instant::now() + timeout;
    loop {
        if let Ok(Some(status)) = child.try_wait() {
            return Outcome::Exited(status);
        }
        if Instant::now() >= deadline {
            return Outcome::TimedOut;
        }
        thread::sleep(POLL_INTERVAL);
    }
}

/// Reads a pipe to completion on its own thread, so a child that fills its stdout and
/// stderr buffers at once can't deadlock us polling `try_wait` on the main thread.
fn spawn_reader<R>(pipe: Option<R>) -> mpsc::Receiver<io::Result<Vec<u8>>>
where
    R: Read + Send + 'static,
{
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let result = pipe.map_or_else(
            || Ok(Vec::new()),
            |mut pipe| {
                let mut buf = Vec::new();
                pipe.read_to_end(&mut buf).map(|_| buf)
            },
        );
        // Every call site eventually joins this thread via `join_reader`, whether the
        // command exited or timed out, so a send failure here means the receiver was
        // dropped early - worth knowing about, not silently losing.
        if tx.send(result).is_err() {
            eprintln!("reader thread for a command's output found no receiver waiting");
        }
    });
    rx
}

fn join_reader(rx: &mpsc::Receiver<io::Result<Vec<u8>>>) -> anyhow::Result<String> {
    let bytes = rx
        .recv()
        .context("reader thread didn't send its output")?
        .context("reading command output")?;
    String::from_utf8(bytes).context("command output wasn't UTF-8")
}
