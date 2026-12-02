import logging
import multiprocessing
import os
import signal
import subprocess
import sys
import threading
from time import sleep
from typing import Callable, Optional

import django
from django.core.management import call_command
from gunicorn.app.base import BaseApplication

logger = logging.getLogger(__name__)

# How long to wait before restarting the task queue if it ever exits. With --duration 0
# process_tasks loops forever and, on Linux, does not even handle SIGTERM (its
# SignalManager only binds that on Windows), so returning at all means something went
# wrong - a database outage propagating out of run_next_task, say. Restarting matters
# because the alternative is the queue silently stopping, which is how every periodic
# task came to be months out of date in the first place.
TASK_QUEUE_RESTART_SECONDS = 10


def run_background_tasks():
    """Run the django-background-tasks queue. Entry point for the child process.

    Started with the 'spawn' method, so this gets a fresh interpreter and has to set
    Django up itself. That is the point: a forked child would inherit the parent's
    Postgres and Redis sockets, and two processes reading from one connection corrupts
    both. Spawning costs a few seconds of startup, once per container.
    """
    django.setup()

    # Importing the module is what registers the @background functions - the decorator
    # runs at import time, and process_tasks' own autodiscover() only looks for
    # <app>/tasks.py, which mwmbl does not have. test_process_tasks_worker.py guards this.
    from mwmbl import background  # noqa: F401

    while True:
        call_command("process_tasks")
        logger.error("Background task queue exited; restarting in %ds", TASK_QUEUE_RESTART_SECONDS)
        sleep(TASK_QUEUE_RESTART_SECONDS)


def run_seed_crawls():
    """Run queued seed crawls - see mwmbl.indexer.seed_crawl. Entry point for the child process.

    A process of its own, rather than a task on the queue above, so that crawls lasting
    minutes never hold up the periodic tasks. Spawned for the same reason that is.
    """
    django.setup()

    from mwmbl.indexer.seed_crawl import run_seed_crawl_worker

    while True:
        try:
            run_seed_crawl_worker()
        except Exception:
            # A crawl's own failure is recorded and survived inside the worker, so this is
            # Redis or the database going away.
            logger.exception("Seed crawl worker failed; restarting in %ds", TASK_QUEUE_RESTART_SECONDS)
        sleep(TASK_QUEUE_RESTART_SECONDS)


class IndexServer:
    """The Rust index server, in a child process of the gunicorn master.

    gunicorn's master reaps any child of its own with waitpid(-1, WNOHANG) when it gets
    SIGCHLD, so the server's exit status may be lost to it. Popen copes: waiting on a
    child that was already reaped returns at once, with a return code of 0.
    """

    def __init__(self, socket_path: str, index_path: str, num_threads: int):
        os.makedirs(os.path.dirname(socket_path), exist_ok=True)
        self.process = subprocess.Popen(
            [sys.executable, "-m", "mwmbl.indexer.index_server", socket_path, index_path, str(num_threads)]
        )
        self.stopping = False
        logger.info("Started the index server (pid %d)", self.process.pid)

    def watch(self):
        """Stop gunicorn if the server exits unasked, so the container restarts: without it
        every write would fail. Run in a thread of the master."""
        self.process.wait()
        if not self.stopping:
            logger.error("The index server exited unexpectedly; stopping")
            os.kill(os.getpid(), signal.SIGTERM)

    def stop(self, timeout_seconds: float):
        """Send SIGTERM and wait for the server to apply the writes queued for it.

        Exits with status 1 if the server had already exited, so the container restarts.
        """
        self.stopping = True
        if self.process.poll() is not None:
            sys.exit(1)
        self.process.terminate()
        try:
            self.process.wait(timeout_seconds)
        except subprocess.TimeoutExpired:
            self.process.kill()
            logger.error("The index server did not stop within %ss; writes queued for it are lost", timeout_seconds)


def run_gunicorn(workers: int, on_exit: Optional[Callable[[object], None]]):
    class GunicornApp(BaseApplication):
        def load_config(self):
            self.cfg.set("bind", "0.0.0.0:5000")
            self.cfg.set("workers", workers)
            self.cfg.set("worker_class", "uvicorn.workers.UvicornWorker")
            self.cfg.set("loglevel", "warning")
            self.cfg.set("timeout", 120)
            # Explicit, since the container's stop timeout must cover it and
            # INDEX_SERVER_STOP_SECONDS - see settings_common.
            self.cfg.set("graceful_timeout", 30)
            if on_exit is not None:
                # Runs in the master alone, once the workers have stopped.
                self.cfg.set("on_exit", on_exit)

        def load(self):
            from mwmbl.asgi import application

            return application

    GunicornApp().run()


def run():
    django.setup()

    from django.conf import settings

    from mwmbl import background

    if settings.STATIC_ROOT:
        call_command("collectstatic", "--clear", "--noinput")

    call_command("migrate")

    # DEPRECATED: copy_indexes is no longer deployed. "server" is the only app that runs,
    # and it now also runs the background task queue (see below). It is kept here rather
    # than deleted because the code it calls is still reachable from the management
    # commands and the standalone crawler; treat it as unmaintained.
    mwmbl_app = os.environ["MWMBL_APP"]
    if mwmbl_app == "copy_indexes":
        background.copy_indexes_continuously()
    elif mwmbl_app == "process_tasks":
        # The task queue on its own, for running it in a container of its own rather than
        # alongside the server. Not currently deployed - RUN_BACKGROUND_TASKS on the
        # server app is how it runs - but it is the way to isolate the queue if the tasks
        # ever outgrow sharing a container with the web workers.
        run_background_tasks()
    elif mwmbl_app == "server":
        if settings.RUN_BACKGROUND_TASKS:
            # Before gunicorn forks, so there is one queue process per container rather
            # than one per worker. daemon=True ties its lifetime to this process, so it
            # goes away when the container stops.
            #
            # Without this, the @background functions in mwmbl.background only ever get
            # *scheduled*: apps.ready() writes a Task row and nothing executes it. Every
            # periodic task in production had been pending, unattempted, for months.
            process = multiprocessing.get_context("spawn").Process(
                target=run_background_tasks, name="background-tasks", daemon=True
            )
            process.start()
            logger.info("Started the background task queue (pid %d)", process.pid)

            seed_crawl_process = multiprocessing.get_context("spawn").Process(
                target=run_seed_crawls, name="seed-crawls", daemon=True
            )
            seed_crawl_process.start()
            logger.info("Started the seed crawl worker (pid %d)", seed_crawl_process.pid)

        on_exit = None
        if settings.RUN_INDEX_SERVER:
            # Before gunicorn forks, like the task queue, and stopped once the workers have
            # finished the requests that write through it.
            index_server = IndexServer(
                settings.INDEX_SERVER_SOCKET,
                f"{settings.DATA_PATH}/{settings.INDEX_NAME}",
                settings.INDEX_SERVER_THREADS,
            )
            threading.Thread(target=index_server.watch, name="index-server-watch", daemon=True).start()
            on_exit = lambda arbiter: index_server.stop(settings.INDEX_SERVER_STOP_SECONDS)  # noqa: E731
        run_gunicorn(multiprocessing.cpu_count() * 2 + 1, on_exit)
    else:
        raise ValueError(f"Unknown MWMBL_APP: {mwmbl_app}")


if __name__ == "__main__":
    run()
