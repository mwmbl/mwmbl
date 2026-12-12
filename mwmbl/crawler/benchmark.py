"""Find the crawler settings that crawl the most pages on this machine.

Tunes the three settings that decide how much work the Rust crawler does at once, one after the
other: CRAWL_MAX_TASKS (pages in flight), then CRAWL_THREADS (async runtime threads), then
BLOCKING_THREADS (page parsing threads). Each is swept over a few values with the others held at the
best found so far, starting from the crawler's defaults: a dozen or so runs, where every combination
would be hundreds.

For each value it stops the crawler, starts it with the settings, lets it warm up, then counts the
pages it crawls in a fixed window. The crawler prints a `speed: N/s | queue N | crawled URL` line for
each page it keeps, so the score is those lines in its container logs between two timestamps.

Not tuned: CRAWL_DELAY_SECONDS, which caps how fast fetches start however large CRAWL_MAX_TASKS is
and stays as your running crawler has it (set it to 0 first if it is the limit), and SUBMIT_MAX_TASKS. The
per-site politeness (robots.txt, one request at a time per site) is not configurable at all.

Run as `make optimize`, or `python3 benchmark.py` in the directory with the crawler's
docker-compose.yml. MWMBL_API_KEY and MWMBL_CONTACT_INFO must be set in .env or the environment, as
for the crawler itself. It needs only Docker and the standard library of Python 3.9 or later, so this
file runs on its own, with no checkout or install.
"""

# Annotations like `int | None` would otherwise need Python 3.10, and macOS ships 3.9.
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

COMPOSE_SERVICE = "mwmbl-crawler"
# What the crawler prints for each page it keeps, in rust/crawler/src/crawler.rs.
CRAWLED_PAGE_LINE = re.compile(r"^speed: \d+/s \| queue \d+ \| crawled ", re.MULTILINE)
# The crawler is PID 1 in its container and does not handle SIGTERM, so a longer wait than this is
# only ever spent before it is killed anyway.
CONTAINER_STOP_GRACE_SECONDS = 2
PROGRESS_INTERVAL_SECONDS = 60
# Rates within this fraction of the best are called a tie and the smaller value wins: it costs less
# memory and CPU, and one short run is not precise enough to tell them apart.
TIE_TOLERANCE = 0.05


@dataclass(frozen=True)
class Parameter:
    name: str
    flag: str
    # The crawler's own default, in rust/crawler/src/main.rs.
    default: int
    candidates: tuple[int, ...]


PARAMETERS = (
    Parameter("CRAWL_MAX_TASKS", "--tasks", 16, (8, 16, 32, 64, 128, 256)),
    Parameter("CRAWL_THREADS", "--threads", 8, (2, 4, 8, 16)),
    Parameter("BLOCKING_THREADS", "--blocking-threads", 4, (1, 2, 4, 8)),
)


@dataclass
class Result:
    settings: dict[str, int]
    pages_per_minute: float | None = None
    error: str = ""


def describe(settings: dict[str, int]) -> str:
    return " ".join(f"{name}={value}" for name, value in settings.items())


def parse_counts(text: str) -> tuple[int, ...]:
    counts = [int(part) for part in text.split(",")]
    if any(count < 1 for count in counts):
        raise argparse.ArgumentTypeError(f"expected positive integers separated by commas, got {text!r}")
    return tuple(dict.fromkeys(counts))


def parse_duration(text: str) -> int:
    match = re.fullmatch(r"(\d+)([smh])", text)
    if match is None:
        raise argparse.ArgumentTypeError(f"expected a duration like 90s, 5m or 1h, got {text!r}")
    return int(match.group(1)) * {"s": 1, "m": 60, "h": 3600}[match.group(2)]


def count_crawled_pages(logs: str) -> int:
    return len(CRAWLED_PAGE_LINE.findall(logs))


def choose_value(parameter: Parameter, sweep: list[Result], current: int) -> int:
    """The smallest value whose rate is within TIE_TOLERANCE of the best; the current one if none ran."""
    rates = {result.settings[parameter.name]: result.pages_per_minute for result in sweep if result.pages_per_minute}
    if not rates:
        return current
    best = max(rates.values())
    return min(value for value, rate in rates.items() if rate >= best * (1 - TIE_TOLERANCE))


class ComposeCrawler:
    """The crawler as the compose service in docker-compose.yml.

    The settings go to compose through the environment of the commands run here, which take
    precedence over .env, so no file of the user's is ever written. Restoring starts the service
    with the settings the container it replaced was running with. `--pull never` throughout, since
    the service's `pull_policy: always` would otherwise swap the crawler version under a run.
    """

    def __init__(self, compose_file: Path):
        self.command = ["docker", "compose", "-f", str(compose_file)]
        self.original_env: dict[str, str] = {}
        self.environment: dict[str, str] = {}

    def _run(self, *args: str, env: dict[str, str] | None = None) -> str:
        completed = subprocess.run(
            [*self.command, *args], env={**os.environ, **(env or {})}, check=True, capture_output=True, text=True
        )
        return completed.stdout

    def is_running(self) -> bool:
        return bool(self._run("ps", "--status", "running", "-q", COMPOSE_SERVICE).strip())

    def validate(self) -> None:
        config = json.loads(self._run("config", "--format", "json", COMPOSE_SERVICE))
        service = config["services"][COMPOSE_SERVICE]
        self.environment = service.get("environment", {})
        unset = [
            name
            for name in ("MWMBL_API_KEY", "MWMBL_CONTACT_INFO")
            if self.environment.get(name, "").strip() in ("", "CREATE_ME", "CHANGE_ME@example.com")
        ]
        if unset:
            raise SystemExit(f"Set {', '.join(unset)} in your environment or .env before benchmarking the crawler.")
        image = service["image"]
        # The benchmark only ever reuses an image already here: it runs with --pull never and
        # --no-build, so a missing one would otherwise fail identically on every single run of
        # the sweep rather than once, with a message that says nothing about the image at all.
        if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode != 0:
            pull = shlex.join([*self.command, "pull", COMPOSE_SERVICE])
            raise SystemExit(f"No local image for {image}. Run `{pull}` or start your crawler once, then benchmark it.")

    def stop_existing(self) -> None:
        """Stop the user's crawler, first noting the settings it runs with: they may have come from
        the shell that started it, and then nothing in .env or here would bring them back."""
        container = self._run("ps", "-q", COMPOSE_SERVICE).strip()
        inspected = subprocess.run(
            ["docker", "inspect", "--format", "{{json .Config.Env}}", container],
            check=True,
            capture_output=True,
            text=True,
        )
        assignments = [line.split("=", 1) for line in json.loads(inspected.stdout)]
        # Everything the compose file reads from the environment, not only what is tuned, so the
        # runs and the restored crawler keep the rest of the settings it was started with.
        self.original_env = {name: value for name, value in assignments if name in self.environment}
        self.stop()

    def start(self, env: dict[str, str]) -> None:
        # --no-build: a service can define a `build:` as well as `image:`, for anyone who builds
        # their own deployment rather than running the published image. That build is for them to
        # run, never for a benchmark, which only changes environment variables on a container
        # already running the image it is going to keep running.
        self._run("up", "-d", "--pull", "never", "--no-build", COMPOSE_SERVICE, env={**self.original_env, **env})

    def ensure_running(self) -> None:
        if not self.is_running():
            logs = shlex.join([*self.command, "logs", "--tail", "100", COMPOSE_SERVICE])
            raise RuntimeError(f"the crawler container stopped; inspect its logs with: {logs}")

    def pages_crawled(self, start: datetime, end: datetime) -> int:
        logs = self._run(
            "logs", "--no-log-prefix", "--since", start.isoformat(), "--until", end.isoformat(), COMPOSE_SERVICE
        )
        return count_crawled_pages(logs)

    def stop(self) -> None:
        self._run("stop", "--timeout", str(CONTAINER_STOP_GRACE_SECONDS), COMPOSE_SERVICE)

    def restore(self, was_running: bool) -> None:
        if was_running:
            self.start(self.original_env)


class Benchmark:
    def __init__(
        self,
        parameters: tuple[Parameter, ...],
        crawler: ComposeCrawler,
        warmup_seconds: int,
        duration_seconds: int,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self.parameters = parameters
        self.crawler = crawler
        self.warmup_seconds = warmup_seconds
        self.duration_seconds = duration_seconds
        self.sleep = sleep
        self.clock = clock
        self.now = now
        self.recommended = {parameter.name: parameter.default for parameter in parameters}

    def run(self) -> list[Result]:
        was_running = self.crawler.is_running()
        results: list[Result] = []
        try:
            if was_running:
                self.crawler.stop_existing()
            for parameter in self.parameters:
                print(f"\n== {parameter.name}", flush=True)
                sweep = []
                for value in parameter.candidates:
                    settings = {**self.recommended, parameter.name: value}
                    # The settings the previous sweep chose were already measured as part of it.
                    result = next((done for done in results if done.settings == settings), None)
                    if result is None:
                        print(f"\n[{len(results) + 1}] {describe(settings)}", flush=True)
                        result = self.measure(settings)
                        results.append(result)
                        print(f"  {result.error or f'{result.pages_per_minute:.0f} pages/min'}")
                    sweep.append(result)
                self.recommended[parameter.name] = choose_value(parameter, sweep, self.recommended[parameter.name])
                print(f"  -> {parameter.name}={self.recommended[parameter.name]}")
        except KeyboardInterrupt:
            print("\ninterrupted", flush=True)
        finally:
            try:
                self.crawler.stop()
            finally:
                self.crawler.restore(was_running)
            if was_running:
                print("\nRestored the original crawler.", flush=True)
        return results

    def measure(self, settings: dict[str, int]) -> Result:
        env = {name: str(value) for name, value in settings.items()}
        try:
            self.crawler.stop()
            self.crawler.start(env)
            self.wait(self.warmup_seconds, "warming up")
            window_start = self.now()
            self.wait(self.duration_seconds, "measuring")
            window_end = self.now()
            pages = self.crawler.pages_crawled(window_start, window_end)
            if pages == 0:
                return Result(settings, error="FAILED: crawled no pages; check the crawler's logs")
            return Result(settings, pages / (window_end - window_start).total_seconds() * 60)
        except (RuntimeError, subprocess.CalledProcessError, OSError) as error:
            # One configuration failing must not cost the results of the rest. str(error) omits
            # stderr for a CalledProcessError, which is exactly where docker says what went wrong.
            detail = (
                error.stderr.strip()
                if isinstance(error, subprocess.CalledProcessError) and error.stderr
                else str(error)
            )
            return Result(settings, error=f"FAILED: {type(error).__name__}: {detail}")
        finally:
            self.crawler.stop()

    def wait(self, seconds: int, label: str) -> None:
        deadline = self.clock() + seconds
        while (remaining := deadline - self.clock()) > 0:
            self.crawler.ensure_running()
            self.sleep(min(remaining, PROGRESS_INTERVAL_SECONDS))
            print(f"  {label}: {max(round(remaining - PROGRESS_INTERVAL_SECONDS), 0)}s left", flush=True)
        # A crash in the last interval would otherwise be scored as a slow configuration.
        self.crawler.ensure_running()


def format_report(results: list[Result], recommended: dict[str, int]) -> str:
    ranked = sorted((result for result in results if result.pages_per_minute), key=lambda r: -(r.pages_per_minute or 0))
    lines = ["Mwmbl Crawler Benchmark", ""]
    lines += [f"{result.pages_per_minute:>6.0f} pages/min  {describe(result.settings)}" for result in ranked]
    lines += [
        f"FAILED  {describe(result.settings)}: {result.error}" for result in results if not result.pages_per_minute
    ]
    # An interrupted run has not settled on every setting, so the best it measured stands in.
    chosen = next((result for result in ranked if result.settings == recommended), ranked[0] if ranked else None)
    if chosen is None:
        lines += ["", "No configuration completed, so there is nothing to recommend."]
    else:
        lines += ["", "RECOMMENDED", *(f"{name}={value}" for name, value in chosen.settings.items())]
    lines += [
        "",
        "Each setting was swept once with the others held at the best found so far, and a value within 5%",
        "of the best rate loses to a smaller one. One short run per value is noisy, so differences under",
        "about 10% mean little. If the largest value tried won, try larger ones with the flags in --help.",
    ]
    return "\n".join(lines)


def interrupt(signum, frame):
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    for parameter in PARAMETERS:
        candidates = ",".join(map(str, parameter.candidates))
        help_text = f"Values of {parameter.name} to try (default: {candidates})"
        parser.add_argument(parameter.flag, type=parse_counts, default=parameter.candidates, help=help_text)
    parser.add_argument("--warmup", type=parse_duration, default=120, metavar="DURATION", help="default: 2m")
    parser.add_argument("--duration", type=parse_duration, default=300, metavar="DURATION", help="default: 5m")
    parser.add_argument("--compose-file", type=Path, default=Path("docker-compose.yml"))
    args = parser.parse_args(argv)

    if not args.compose_file.exists():
        raise SystemExit(
            f"There is no {args.compose_file} here. Run the benchmark from the directory you start your "
            "crawler from, or pass --compose-file."
        )
    crawler = ComposeCrawler(args.compose_file)
    crawler.validate()

    candidates = [args.tasks, args.threads, args.blocking_threads]
    parameters = tuple(
        Parameter(parameter.name, parameter.flag, parameter.default, values)
        for parameter, values in zip(PARAMETERS, candidates)
    )
    benchmark = Benchmark(parameters, crawler, args.warmup, args.duration)
    runs = sum(len(values) for values in candidates)
    each = args.warmup + args.duration
    print(f"Up to {runs} runs of {each // 60}m {each % 60}s each: about {runs * each // 60} minutes at most.")
    print("CRAWL_DELAY_SECONDS and SUBMIT_MAX_TASKS stay as your crawler has them: neither is tuned.")

    signal.signal(signal.SIGTERM, interrupt)
    results = benchmark.run()
    print("\n" + format_report(results, benchmark.recommended))
    return 0 if any(result.pages_per_minute for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
