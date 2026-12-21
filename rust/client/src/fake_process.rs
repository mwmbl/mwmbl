//! A scripted [`ProcessSpawner`]/[`ProcessHandle`] pair for unit tests: no real child
//! process.

use std::cell::{Cell, RefCell};
use std::collections::{HashMap, VecDeque};
use std::path::{Path, PathBuf};
use std::rc::Rc;

use crate::process::{ExitState, ProcessHandle, ProcessSpawner};

/// One recorded call to `spawn`: the program path, its args, and its environment.
pub type SpawnCall = (PathBuf, Vec<String>, HashMap<String, String>);

/// Spawns [`FakeHandle`]s that report a fixed, scripted sequence of poll results rather
/// than running anything.
pub struct FakeSpawner {
    /// What `spawn` should return: `Ok` with the poll sequence the handle plays back, or
    /// an error, in order of calls.
    spawn_results: RefCell<VecDeque<Result<VecDeque<ExitState>, String>>>,
    /// Every call `spawn` received, for assertions.
    pub calls: RefCell<Vec<SpawnCall>>,
    /// How many times any handle this spawner produced has had `stop()` called.
    pub stop_calls: Rc<Cell<u32>>,
}

impl FakeSpawner {
    #[must_use]
    pub fn new(spawn_results: Vec<Result<Vec<ExitState>, String>>) -> Self {
        Self {
            spawn_results: RefCell::new(
                spawn_results
                    .into_iter()
                    .map(|result| result.map(VecDeque::from))
                    .collect(),
            ),
            calls: RefCell::new(Vec::new()),
            stop_calls: Rc::new(Cell::new(0)),
        }
    }
}

impl ProcessSpawner for FakeSpawner {
    type Handle = FakeHandle;

    fn spawn(
        &self,
        program: &Path,
        args: &[&str],
        env: &HashMap<String, String>,
    ) -> anyhow::Result<FakeHandle> {
        self.calls.borrow_mut().push((
            program.to_path_buf(),
            args.iter().map(|arg| (*arg).to_owned()).collect(),
            env.clone(),
        ));
        let Some(result) = self.spawn_results.borrow_mut().pop_front() else {
            panic!("unexpected spawn() call, script is empty");
        };
        result
            .map(|poll_sequence| FakeHandle {
                poll_sequence: RefCell::new(poll_sequence),
                last: Cell::new(ExitState::Running),
                stop_calls: Rc::clone(&self.stop_calls),
            })
            .map_err(|message| anyhow::anyhow!(message))
    }
}

pub struct FakeHandle {
    poll_sequence: RefCell<VecDeque<ExitState>>,
    last: Cell<ExitState>,
    stop_calls: Rc<Cell<u32>>,
}

impl ProcessHandle for FakeHandle {
    fn poll(&mut self) -> anyhow::Result<ExitState> {
        // Once the scripted sequence runs out, keep returning the last state: a test
        // only has to script a transition once and can then poll as many times as it
        // likes.
        if let Some(next) = self.poll_sequence.borrow_mut().pop_front() {
            self.last.set(next);
        }
        Ok(self.last.get())
    }

    fn stop(&mut self) -> anyhow::Result<()> {
        self.stop_calls.set(self.stop_calls.get() + 1);
        Ok(())
    }
}
