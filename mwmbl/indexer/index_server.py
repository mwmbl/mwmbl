"""
The Rust index server (rust/index_server) as a child process: the one mwmbl.main runs on the
main index, or one an offline tool runs on a file of its own (see mwmbl.indexer.index_client.serving).
"""

import os
import signal
import subprocess
from logging import getLogger

logger = getLogger(__name__)


class IndexServer:
    """The Rust index server in a child process: of the gunicorn master, or of an offline tool.

    gunicorn's master reaps any child of its own with waitpid(-1, WNOHANG) when it gets
    SIGCHLD, so the server's exit status may be lost to it. Popen copes: waiting on a
    child that was already reaped returns at once, with a return code of 0.
    """

    def __init__(
        self,
        binary: str,
        socket_path: str,
        index_path: str,
        num_threads: int,
        term_idf_path: str | None = None,
        num_terms: int | None = None,
    ):
        """Given `term_idf_path`, the server files documents under their top `num_terms`
        terms by IDF times field weight, rather than those of tokenize_document."""
        os.makedirs(os.path.dirname(socket_path), exist_ok=True)
        command = [binary, socket_path, index_path, str(num_threads)]
        if term_idf_path is not None:
            command += ["--term-idf", term_idf_path]
        if num_terms is not None:
            command += ["--num-terms", str(num_terms)]
        self.process = subprocess.Popen(command)
        self.stopping = False
        logger.info("Started the index server (pid %d)", self.process.pid)

    def watch(self):
        """Stop gunicorn if the server exits unasked, so the container restarts: without it
        every write would fail. Run in a thread of the master."""
        self.process.wait()
        if not self.stopping:
            logger.error("The index server exited unexpectedly; stopping")
            os.kill(os.getpid(), signal.SIGTERM)

    def stop(self, timeout_seconds: float) -> bool:
        """Send SIGTERM and wait for the server to apply the writes queued for it. Returns
        False if it had already exited, so the writes sent to it since may be lost.
        """
        self.stopping = True
        if self.process.poll() is not None:
            return False
        self.process.terminate()
        try:
            self.process.wait(timeout_seconds)
        except subprocess.TimeoutExpired:
            self.process.kill()
            logger.error("The index server did not stop within %ss; writes queued for it are lost", timeout_seconds)
        return True
