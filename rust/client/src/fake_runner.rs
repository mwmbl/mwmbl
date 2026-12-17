//! A scripted [`CommandRunner`] for unit tests: no real `docker` process, no daemon.

use std::cell::RefCell;
use std::collections::VecDeque;
use std::time::Duration;

use crate::runner::{CommandError, CommandOutput, CommandRunner};

/// One expected call and the response to hand back for it.
pub struct ScriptedCall {
    pub program: &'static str,
    pub args: Vec<&'static str>,
    pub response: Result<CommandOutput, CommandError>,
}

impl ScriptedCall {
    #[must_use]
    pub fn new(
        program: &'static str,
        args: Vec<&'static str>,
        response: Result<CommandOutput, CommandError>,
    ) -> Self {
        Self {
            program,
            args,
            response,
        }
    }
}

/// Plays back a fixed sequence of calls, failing the test if the code under test asks for
/// something else, in a different order, or asks for more than was scripted.
pub struct FakeRunner {
    script: RefCell<VecDeque<ScriptedCall>>,
}

impl FakeRunner {
    #[must_use]
    pub fn new(script: Vec<ScriptedCall>) -> Self {
        Self {
            script: RefCell::new(script.into()),
        }
    }

    /// Fails the test unless every scripted call was made.
    pub fn assert_script_exhausted(&self) {
        let remaining = self.script.borrow();
        assert!(
            remaining.is_empty(),
            "{} scripted call(s) were never made",
            remaining.len()
        );
    }
}

impl CommandRunner for FakeRunner {
    fn run(
        &self,
        program: &str,
        args: &[&str],
        _timeout: Duration,
    ) -> Result<CommandOutput, CommandError> {
        let Some(expected) = self.script.borrow_mut().pop_front() else {
            panic!("unexpected call: {program} {args:?}, script is empty");
        };
        assert_eq!(expected.program, program, "unexpected program");
        assert_eq!(expected.args, args, "unexpected args for {program}");
        expected.response
    }
}
