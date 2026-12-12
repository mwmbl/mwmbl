import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

from mwmbl.crawler.benchmark import (
    PARAMETERS,
    Benchmark,
    ComposeCrawler,
    Parameter,
    Result,
    choose_value,
    count_crawled_pages,
    format_report,
)

CRAWLER_MAIN = Path(__file__).parent.parent / "rust" / "crawler" / "src" / "main.rs"
EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)


def fake_crawler(rate_of, was_running=True):
    """A crawler whose rate in pages per minute is whatever `rate_of` says of its settings."""
    crawler = MagicMock()
    crawler.is_running.return_value = was_running
    crawler.pages_crawled.side_effect = lambda start, end: round(
        rate_of({name: int(value) for name, value in crawler.start.call_args.args[0].items()})
        * (end - start).total_seconds()
        / 60
    )
    return crawler


def run_benchmark(crawler, parameters=PARAMETERS):
    seconds = [0.0]

    def sleep(duration):
        seconds[0] += duration

    benchmark = Benchmark(
        parameters,
        crawler,
        warmup_seconds=60,
        duration_seconds=300,
        sleep=sleep,
        clock=lambda: seconds[0],
        now=lambda: EPOCH + timedelta(seconds=seconds[0]),
    )
    return benchmark, benchmark.run()


def test_each_setting_is_swept_with_the_others_at_the_best_found_so_far():
    # Tasks peak at 64, threads at 4 and blocking threads at 2, each independent of the others.
    def rate_of(settings):
        return (
            1000
            - abs(settings["CRAWL_MAX_TASKS"] - 64)
            - 100 * abs(settings["CRAWL_THREADS"] - 4)
            - 100 * abs(settings["BLOCKING_THREADS"] - 2)
        )

    crawler = fake_crawler(rate_of)

    benchmark, results = run_benchmark(crawler)

    assert benchmark.recommended == {"CRAWL_MAX_TASKS": 64, "CRAWL_THREADS": 4, "BLOCKING_THREADS": 2}
    # The later sweeps reuse the measurement of the settings the sweep before chose.
    assert len(results) == sum(len(parameter.candidates) for parameter in PARAMETERS) - 2
    assert crawler.start.call_count == len(results)
    crawler.restore.assert_called_once_with(True)


def test_a_value_within_the_tie_tolerance_of_the_best_loses_to_a_smaller_one():
    parameter = Parameter("CRAWL_MAX_TASKS", "--tasks", 16, (16, 32, 64))
    sweep = [Result({"CRAWL_MAX_TASKS": value}, rate) for value, rate in ((16, 960), (32, 1000), (64, 990))]

    assert choose_value(parameter, sweep, current=16) == 16
    assert choose_value(parameter, sweep[1:], current=16) == 32


def test_a_value_that_failed_is_never_chosen_and_the_current_one_stands_if_all_failed():
    parameter = Parameter("CRAWL_THREADS", "--threads", 8, (4, 16))
    failed = Result({"CRAWL_THREADS": 16}, error="FAILED")

    assert choose_value(parameter, [Result({"CRAWL_THREADS": 4}, 500), failed], current=8) == 4
    assert choose_value(parameter, [failed], current=8) == 8


def test_a_run_that_crawls_no_pages_fails_instead_of_scoring_zero():
    crawler = fake_crawler(lambda settings: 0, was_running=False)
    parameters = tuple(Parameter(p.name, p.flag, p.default, (p.default,)) for p in PARAMETERS)

    benchmark, results = run_benchmark(crawler, parameters)

    assert [result.pages_per_minute for result in results] == [None]
    crawler.restore.assert_called_once_with(False)
    assert "nothing to recommend" in format_report(results, benchmark.recommended)


def test_only_the_lines_the_crawler_prints_for_a_kept_page_are_counted():
    logs = "\n".join(
        [
            "speed: 37/s | queue 23 | crawled https://example.com/a",
            "Sending results.",
            "Results sendt.",
            "speed: 37/s | queue 24 | crawled https://example.com/b#c",
            "Error during indexing : timed out",
        ]
    )

    assert count_crawled_pages(logs) == 2


def test_pages_are_counted_from_the_logs_between_the_ends_of_the_window(monkeypatch):
    crawler = ComposeCrawler(Path("docker-compose.yml"))
    calls = []

    def fake_run(*args):
        calls.append(args)
        return "speed: 1/s | queue 1 | crawled https://example.com/\n"

    monkeypatch.setattr(crawler, "_run", fake_run)

    assert crawler.pages_crawled(EPOCH, EPOCH + timedelta(minutes=5)) == 1
    assert calls == [
        (
            "logs",
            "--no-log-prefix",
            "--since",
            "2026-01-01T00:00:00+00:00",
            "--until",
            "2026-01-01T00:05:00+00:00",
            "mwmbl-crawler",
        )
    ]


def test_the_running_crawlers_other_settings_are_kept_for_every_run_and_the_restore(monkeypatch):
    crawler = ComposeCrawler(Path("docker-compose.yml"))
    crawler.environment = {"CRAWL_MAX_TASKS": "", "CRAWL_DELAY_SECONDS": ""}
    started = []

    def fake_run(*args, env=None):
        if args[0] == "up":
            started.append(env)
        return "container"

    environment = json.dumps(["PATH=/bin", "CRAWL_MAX_TASKS=64", "CRAWL_DELAY_SECONDS=0.0"])
    monkeypatch.setattr(crawler, "_run", fake_run)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess([], 0, environment))

    crawler.stop_existing()
    crawler.start({"CRAWL_MAX_TASKS": "8"})
    crawler.restore(was_running=True)

    assert started == [
        {"CRAWL_MAX_TASKS": "8", "CRAWL_DELAY_SECONDS": "0.0"},
        {"CRAWL_MAX_TASKS": "64", "CRAWL_DELAY_SECONDS": "0.0"},
    ]


def test_the_tuned_defaults_are_the_crawlers_own():
    source = CRAWLER_MAIN.read_text()
    for parameter in PARAMETERS:
        declared = re.search(rf'env = "{parameter.name}"[^)]*?default_value = "(\d+)"', source)
        assert declared is not None, parameter.name
        assert int(declared.group(1)) == parameter.default, parameter.name
