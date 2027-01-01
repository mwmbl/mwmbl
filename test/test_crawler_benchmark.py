import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from mwmbl.crawler import benchmark as benchmark_module
from mwmbl.crawler.benchmark import (
    PARAMETERS,
    Benchmark,
    ComposeCrawler,
    Parameter,
    Result,
    choose_value,
    count_crawled_pages,
    format_report,
    interrupt,
    main,
    parse_counts,
    parse_duration,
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
        return 1000000 / (
            (100 + abs(settings["CRAWL_MAX_TASKS"] - 64))
            * (1 + abs(settings["CRAWL_THREADS"] - 4))
            * (1 + abs(settings["BLOCKING_THREADS"] - 2))
        )

    crawler = fake_crawler(rate_of)

    benchmark, results = run_benchmark(crawler)

    assert benchmark.recommended == {"CRAWL_MAX_TASKS": 64, "CRAWL_THREADS": 4, "BLOCKING_THREADS": 2}
    # The later sweeps reuse the measurement of the settings the sweep before chose.
    assert len(results) == sum(len(parameter.candidates) for parameter in PARAMETERS) - 2
    assert crawler.start.call_count == len(results)
    crawler.restore.assert_called_once_with(True)

    report = format_report(results, benchmark.recommended)
    assert "RECOMMENDED" in report
    assert "CRAWL_MAX_TASKS=64" in report
    assert "CRAWL_THREADS=4" in report
    assert "BLOCKING_THREADS=2" in report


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


def test_start_never_lets_compose_build_even_for_a_service_that_can(monkeypatch):
    # A deployment's own docker-compose.yml can define `build:` alongside `image:`, for whoever
    # builds it themselves rather than running the published image (mwmbl/mwmbl#805's own report:
    # one did, and --pull never alone was not enough to stop compose from building, and failing,
    # on a host with no buildx).
    crawler = ComposeCrawler(Path("docker-compose.yml"))
    calls = []
    monkeypatch.setattr(crawler, "_run", lambda *args, env=None: calls.append(args))

    crawler.start({"CRAWL_MAX_TASKS": "8"})

    assert calls == [("up", "-d", "--pull", "never", "--no-build", "mwmbl-crawler")]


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


def test_parse_counts_rejects_non_positive_values():
    assert parse_counts("8,16,16,32") == (8, 16, 32)
    with pytest.raises(Exception, match="positive integers"):
        parse_counts("8,0,16")


def test_parse_duration_rejects_an_unrecognised_format():
    assert parse_duration("90s") == 90
    assert parse_duration("5m") == 300
    assert parse_duration("1h") == 3600
    with pytest.raises(Exception, match="like 90s, 5m or 1h"):
        parse_duration("5")


def test_interrupt_raises_keyboard_interrupt_so_a_sigterm_stops_the_sweep_cleanly():
    with pytest.raises(KeyboardInterrupt):
        interrupt(None, None)


def test_validate_raises_when_the_required_variables_are_unset_or_placeholders(monkeypatch):
    crawler = ComposeCrawler(Path("docker-compose.yml"))
    config = json.dumps(
        {"services": {"mwmbl-crawler": {"environment": {"MWMBL_API_KEY": "", "MWMBL_CONTACT_INFO": "me@example.com"}}}}
    )
    monkeypatch.setattr(crawler, "_run", lambda *args: config)

    with pytest.raises(SystemExit, match="MWMBL_API_KEY"):
        crawler.validate()


def test_validate_passes_and_records_the_services_environment(monkeypatch):
    crawler = ComposeCrawler(Path("docker-compose.yml"))
    environment = {"MWMBL_API_KEY": "key", "MWMBL_CONTACT_INFO": "me@example.com", "CRAWL_MAX_TASKS": "16"}
    config = json.dumps({"services": {"mwmbl-crawler": {"environment": environment, "image": "mwmbl/crawler:stable"}}})
    monkeypatch.setattr(crawler, "_run", lambda *args: config)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 0))

    crawler.validate()

    assert crawler.environment == environment


def test_validate_raises_when_the_image_was_never_pulled_or_built(monkeypatch):
    # --pull never and --no-build mean a missing image fails identically on every run of the
    # sweep; catching it once up front, before anything is stopped, gives one clear message.
    crawler = ComposeCrawler(Path("docker-compose.yml"))
    environment = {"MWMBL_API_KEY": "key", "MWMBL_CONTACT_INFO": "me@example.com"}
    config = json.dumps({"services": {"mwmbl-crawler": {"environment": environment, "image": "mwmbl/crawler:stable"}}})
    monkeypatch.setattr(crawler, "_run", lambda *args: config)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 1))

    with pytest.raises(SystemExit, match="No local image for mwmbl/crawler:stable"):
        crawler.validate()


def test_ensure_running_raises_when_the_container_has_stopped(monkeypatch):
    crawler = ComposeCrawler(Path("docker-compose.yml"))
    monkeypatch.setattr(crawler, "is_running", lambda: False)

    with pytest.raises(RuntimeError, match="the crawler container stopped"):
        crawler.ensure_running()


def test_an_interrupted_sweep_still_restores_the_crawler_and_keeps_what_it_measured():
    crawler = fake_crawler(lambda settings: 600)

    def sleep(duration):
        raise KeyboardInterrupt

    benchmark = Benchmark(PARAMETERS, crawler, warmup_seconds=60, duration_seconds=300, sleep=sleep)
    results = benchmark.run()

    assert results == []
    crawler.stop.assert_called()
    crawler.restore.assert_called_once_with(True)


def test_a_crawler_that_fails_to_start_is_reported_as_failed_and_the_sweep_continues():
    crawler = fake_crawler(lambda settings: 600)
    calls = {"n": 0}

    def start_side_effect(env):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("container would not start")

    crawler.start.side_effect = start_side_effect
    seconds = [0.0]

    def sleep(duration):
        seconds[0] += duration

    benchmark = Benchmark(
        PARAMETERS,
        crawler,
        warmup_seconds=60,
        duration_seconds=300,
        sleep=sleep,
        clock=lambda: seconds[0],
        now=lambda: EPOCH + timedelta(seconds=seconds[0]),
    )
    results = benchmark.run()

    assert "FAILED: OSError: container would not start" in results[0].error
    assert results[0].pages_per_minute is None
    # The next value is still tried, and succeeds: one failure does not end the sweep.
    assert len(results) > 1
    assert any(result.pages_per_minute for result in results[1:])


def test_a_called_process_error_reports_docker_s_stderr_not_just_its_exit_code():
    # str(CalledProcessError) is just "Command '...' returned non-zero exit status 1." - the
    # actual reason docker gave is in .stderr, which is what a user needs to fix the failure.
    crawler = fake_crawler(lambda settings: 600)
    crawler.start.side_effect = subprocess.CalledProcessError(
        1, ["docker", "compose", "up"], output="", stderr="Error: container name already in use\n"
    )

    benchmark, results = run_benchmark(crawler)

    assert results[0].error == "FAILED: CalledProcessError: Error: container name already in use"


def test_main_refuses_when_there_is_no_compose_file_here(tmp_path):
    with pytest.raises(SystemExit, match="There is no"):
        main(["--compose-file", str(tmp_path / "docker-compose.yml")])


def test_main_runs_the_sweep_end_to_end_against_a_fake_compose_crawler(tmp_path, monkeypatch, capsys):
    compose_file = tmp_path / "docker-compose.yml"
    compose_file.touch()
    started = []
    ps_calls = {"n": 0}

    def fake_run(self, *args, env=None):
        if args[0] == "config":
            environment = {"MWMBL_API_KEY": "key", "MWMBL_CONTACT_INFO": "me@example.com"}
            service = {"environment": environment, "image": "mwmbl/crawler:stable"}
            return json.dumps({"services": {"mwmbl-crawler": service}})
        if args[0] == "ps":
            # Not running when the sweep starts, so stop_existing() (and its docker inspect
            # call, which this fake does not cover) is skipped; running once the sweep starts
            # its own container, so ensure_running() during warmup and measurement passes.
            ps_calls["n"] += 1
            return "" if ps_calls["n"] == 1 else "container-id"
        if args[0] == "up":
            started.append(env)
            return ""
        if args[0] == "logs":
            return "\n".join(f"speed: 1/s | queue {i} | crawled https://example.com/{i}" for i in range(5))
        return ""

    monkeypatch.setattr(benchmark_module.ComposeCrawler, "_run", fake_run)
    # The only real subprocess.run left is validate()'s "does the image exist" check.
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 0))

    # Single values matching the crawler's defaults, so one run measures all three at once.
    status = main(
        [
            "--tasks",
            "28",
            "--threads",
            "21",
            "--blocking-threads",
            "12",
            "--warmup",
            "0s",
            "--duration",
            "1s",
            "--compose-file",
            str(compose_file),
        ]
    )

    assert status == 0
    assert started == [{"CRAWL_MAX_TASKS": "28", "CRAWL_THREADS": "21", "BLOCKING_THREADS": "12"}]
    output = capsys.readouterr().out
    assert "RECOMMENDED" in output
    assert "CRAWL_MAX_TASKS=28" in output


def test_the_tuned_defaults_are_the_crawlers_own():
    source = CRAWLER_MAIN.read_text()
    for parameter in PARAMETERS:
        declared = re.search(rf'env = "{parameter.name}"[^)]*?default_value = "(\d+)"', source)
        assert declared is not None, parameter.name
        assert int(declared.group(1)) == parameter.default, parameter.name
