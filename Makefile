# Mwmbl development Makefile
#
# Prerequisites:
# - uv (https://github.com/astral-sh/uv)
# - PostgreSQL
# - Redis running on the configured REDIS_URL (default: 127.0.0.1:6379)
#
# Quick start:
#   Set DATABASE_URL to a PostgreSQL database you can use for development.
#   The PostgreSQL user must have CREATEDB so Django can create the test database.
#
#   If PostgreSQL is running in Docker but Mwmbl is running directly on the host,
#	use 127.0.0.1 (or localhost) and the published port. The Docker container name
#	is only resolvable from containers on the same Docker network.
#
#   make install			# one-time setup for dev/test DBs
#   make migrate			# apply all migrations
#   make test				# run the full test suite
#   make run				# start the dev server

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Override these via environment or make invocation, e.g.:
#   DATABASE_URL="postgres://user:pass@host/db" make test
# These have no defaults — you must set them in your environment or on the command line.
DATABASE_URL   ?=
REDIS_URL      ?= redis://127.0.0.1:6379
# A Redis database the tests flush, so keep it apart from REDIS_URL's.
TEST_REDIS_URL ?= redis://127.0.0.1:6379/15
# Python tests that cross into the mwmbl_rank extension, run against the instrumented build.
RUST_COVERAGE_TESTS ?= test/test_mwmbl_rank_golden.py test/test_rust_features.py test/test_rust_pipeline.py test/test_indexer.py \
	test/test_index_page_api.py test/test_index_page_writes.py test/test_copy_index.py test/test_index_server.py
CARGO_HOME     ?= $(HOME)/.cargo

DJANGO_SETTINGS_MODULE ?= mwmbl.settings_dev

# ---------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------

SODIR := .venv/lib/python3.11/site-packages/mwmbl_rank
XGB_SO := mwmbl_rank/target/release/deps/libxgboost.so

.PHONY: help install install-hooks create-index patch-xgboost migrate test test-file rust-core rust-rank rust-rank-fmt rust-rank-clippy coverage coverage-python coverage-rust \
        coverage-quick run run-background run-index-server optimize \
        check fix format format-check lint lint-fix typecheck typecheck-all locked

help:
	@echo "Available targets:"
	@echo "  install        Install all dependencies with uv"
	@echo "  migrate        Apply Django migrations"
	@echo "  create-index   Create the search index for DJANGO_SETTINGS_MODULE (run by install)"
	@echo "  test           Run the full test suite (set DATABASE_URL to a PostgreSQL database)"
	@echo "  test-file FILE Run a specific test file, e.g. make test-file FILE=test/test_search_api_key.py"
	@echo "  rust-core      Format-check, lint and test the crates under rust/, the crawler among them"
	@echo "  rust-rank      Format-check and lint mwmbl_rank (needs the venv, for pyo3's Python)"
	@echo "  coverage       Run Python and Rust coverage and print a combined line-weighted total"
	@echo "  coverage-python Run Python tests with terminal, XML, and HTML coverage reports"
	@echo "  coverage-rust  Run Rust unit tests and write an LCOV report (needs cargo-llvm-cov)"
	@echo "  coverage-quick Run tests with coverage report (terminal only, faster)"
	@echo "  run            Start the Django development server"
	@echo "  run-background Start the background task processor"
	@echo "  run-index-server Start the index server on the dev index; run and run-background write through it"
	@echo "  optimize       Find the best CRAWL_MAX_TASKS, CRAWL_THREADS and BLOCKING_THREADS for your Compose crawler"
	@echo "                 (about 100 minutes). Extra flags: make optimize ARGS='--tasks 16,32,64 --duration 3m'"
	@echo ""
	@echo "  check          Run every check CI runs: locked, format-check, lint, typecheck"
	@echo "  fix            Auto-fix what can be auto-fixed: format + lint --fix"
	@echo "  format         Reformat the code with ruff"
	@echo "  format-check   Check formatting without writing (CI gate)"
	@echo "  lint           Run ruff lint checks"
	@echo "  lint-fix       Run ruff lint checks, applying safe fixes"
	@echo "  typecheck      Run ty, failing only on error-level diagnostics (CI gate)"
	@echo "  typecheck-all  Run ty showing the full warning backlog, never fails"
	@echo "  locked         Check uv.lock is up to date with pyproject.toml (CI gate)"
	@echo "  install-hooks  Install the pre-commit hooks into .git/hooks"

install:
	uv sync
	$(MAKE) patch-xgboost
	$(MAKE) create-index

# The server does not create its search index on startup, so a new checkout needs this once.
create-index:
	DATABASE_URL="$(DATABASE_URL)" REDIS_URL="$(REDIS_URL)" \
		uv run python manage.py create_index --settings=$(DJANGO_SETTINGS_MODULE)

# Copy libxgboost.so into the mwmbl_rank package dir and set RPATH to $ORIGIN,
# matching the Dockerfile post-build step so the extension is self-contained.
patch-xgboost:
	@if [ -f "$(XGB_SO)" ]; then \
		cp "$(XGB_SO)" "$(SODIR)/"; \
		.venv/bin/patchelf --set-rpath '$$ORIGIN' "$(SODIR)/mwmbl_rank.cpython-311-x86_64-linux-gnu.so"; \
		echo "Patched RPATH and copied libxgboost.so to $(SODIR)"; \
	else \
		echo "$(XGB_SO) not found — run 'uv run maturin develop' first"; \
	fi

migrate:
	DATABASE_URL="$(DATABASE_URL)" REDIS_URL="$(REDIS_URL)" \
		uv run python manage.py migrate --settings=$(DJANGO_SETTINGS_MODULE)

test:
	DATABASE_URL="$(DATABASE_URL)" REDIS_URL="$(REDIS_URL)" TEST_REDIS_URL="$(TEST_REDIS_URL)" \
		uv run pytest $(PYTEST_ARGS)

test-file:
	DATABASE_URL="$(DATABASE_URL)" REDIS_URL="$(REDIS_URL)" TEST_REDIS_URL="$(TEST_REDIS_URL)" \
		uv run pytest $(FILE) -v $(PYTEST_ARGS)

# The Rust crates under rust/: mwmbl_core, which mwmbl_rank links into the server, the
# index server, which mwmbl_rank links too, the crawler volunteers run, and the client
# app that will drive that crawler's Docker container. Their tests are Rust ones, so they
# run here rather than through pytest.
rust-core:
	cargo fmt --manifest-path rust/mwmbl_core/Cargo.toml --check
	cargo fmt --manifest-path rust/crawler/Cargo.toml --check
	cargo fmt --manifest-path rust/index_server/Cargo.toml --check
	cargo fmt --manifest-path rust/client/Cargo.toml --check
	cargo clippy --manifest-path rust/mwmbl_core/Cargo.toml --all-targets --locked -- -D warnings
	cargo clippy --manifest-path rust/crawler/Cargo.toml --all-targets --locked -- -D warnings
	cargo clippy --manifest-path rust/index_server/Cargo.toml --all-targets --locked -- -D warnings
	cargo clippy --manifest-path rust/client/Cargo.toml --all-targets --locked -- -D warnings
	cargo test --manifest-path rust/mwmbl_core/Cargo.toml --locked
	cargo test --manifest-path rust/crawler/Cargo.toml --locked
	cargo test --manifest-path rust/index_server/Cargo.toml --locked
	cargo test --manifest-path rust/client/Cargo.toml --locked

# The server's Python extension. pyo3 needs a Python to build against, so this runs after
# the venv exists; its tests cross into Python and run under coverage-rust and pytest.
rust-rank: rust-rank-fmt rust-rank-clippy

rust-rank-fmt:
	cargo fmt --manifest-path mwmbl_rank/Cargo.toml --check

rust-rank-clippy:
	PYO3_PYTHON="$(CURDIR)/.venv/bin/python" \
		cargo clippy --manifest-path mwmbl_rank/Cargo.toml --all-targets --locked -- -D warnings

coverage: coverage-python coverage-rust
	uv run python scripts/combine_coverage.py coverage/python.xml coverage/rust.lcov

coverage-python:
	@mkdir -p coverage
	DATABASE_URL="$(DATABASE_URL)" REDIS_URL="$(REDIS_URL)" TEST_REDIS_URL="$(TEST_REDIS_URL)" \
		uv run pytest --cov=mwmbl --cov-report=term-missing --cov-report=xml:coverage/python.xml \
		--cov-report=html:coverage/python-html --ignore=mwmbl_rank/vendor $(PYTEST_ARGS)

coverage-rust:
	@PATH="$(CARGO_HOME)/bin:$(PATH)" cargo llvm-cov --version >/dev/null 2>&1 || { \
		echo "cargo-llvm-cov is required: rustup component add llvm-tools-preview && cargo install cargo-llvm-cov --locked"; \
		exit 1; \
	}
	@mkdir -p coverage
	@set -eu; \
		PATH="$(CARGO_HOME)/bin:$(PATH)"; \
		export PATH PYO3_PYTHON="$(CURDIR)/.venv/bin/python"; \
		eval "$$(cd mwmbl_rank && cargo llvm-cov show-env --sh)"; \
		cargo llvm-cov clean --manifest-path mwmbl_rank/Cargo.toml --workspace; \
		cargo test --manifest-path mwmbl_rank/Cargo.toml --lib; \
		uv run --no-sync maturin develop; \
		DATABASE_URL="$(DATABASE_URL)" REDIS_URL="$(REDIS_URL)" TEST_REDIS_URL="$(TEST_REDIS_URL)" \
			uv run --no-sync pytest $(RUST_COVERAGE_TESTS); \
		cargo llvm-cov report \
			--manifest-path mwmbl_rank/Cargo.toml \
			--lcov \
			--output-path "$(CURDIR)/coverage/rust.lcov" \
			--ignore-filename-regex '(/vendor/|/.cargo/registry/)'

coverage-quick:
	DATABASE_URL="$(DATABASE_URL)" REDIS_URL="$(REDIS_URL)" TEST_REDIS_URL="$(TEST_REDIS_URL)" \
		uv run pytest --cov=mwmbl --cov-report=term-missing --ignore=mwmbl_rank/vendor $(PYTEST_ARGS)

run:
	DATABASE_URL="$(DATABASE_URL)" REDIS_URL="$(REDIS_URL)" \
		uv run python manage.py runserver --settings=$(DJANGO_SETTINGS_MODULE)

run-background:
	DATABASE_URL="$(DATABASE_URL)" REDIS_URL="$(REDIS_URL)" \
		uv run python manage.py process_tasks --settings=$(DJANGO_SETTINGS_MODULE)

# Every index write goes through the index server, which mwmbl.main starts in production. The
# socket and index are the settings' defaults for settings_dev.
run-index-server:
	mkdir -p /tmp/mwmbl-index-server
	cargo run --release --manifest-path rust/index_server/Cargo.toml -- \
		/tmp/mwmbl-index-server/index.sock devdata/index-v2.tinysearch 2

# Stops your Compose crawler, tries settings on it for 7 minutes each, and starts it again as it was.
# .env is read from beside docker-compose.yml, so there is nothing to export first.
# The system python3 and not uv: the benchmark needs only the standard library, so nothing is built.
optimize:
	python3 mwmbl/crawler/benchmark.py $(ARGS)

# ---------------------------------------------------------------------------
# Checks
#
# `make check` is exactly what CI and the pre-commit hook run. Keep the three
# targets below in sync with .pre-commit-config.yaml and .github/workflows/ci.yml.
# ---------------------------------------------------------------------------

# `locked` comes first on purpose: every other target below shells out to `uv run`,
# which relocks uv.lock in place when pyproject.toml has moved on, and a lockfile that
# has just been rewritten always passes `uv lock --check`.
check: locked format-check lint typecheck

fix: format lint-fix

format:
	uv run ruff format

format-check:
	uv run ruff format --check

lint:
	uv run ruff check

lint-fix:
	uv run ruff check --fix

# Most rules are downgraded to "warn" in pyproject.toml (see [tool.ty.rules]) because
# they have a large pre-existing baseline - notably Django's `Model.objects`, which ty
# cannot see. Print the error-level diagnostics only, and fail on those alone, so the
# warning backlog does not bury a real regression.
typecheck:
	@output=$$(uv run ty check --exit-zero-on-warning --output-format concise 2>&1); \
		status=$$?; \
		echo "$$output" | grep -E ' error\[' || true; \
		echo "$$output" | tail -n 1; \
		exit $$status

# The full backlog, warnings included. Advisory: never fails the build.
typecheck-all:
	uv run ty check --exit-zero-on-warning

# The Docker images install with `uv sync --frozen`, which takes uv.lock exactly as
# committed, so a pyproject.toml edited without relocking would leave them building the
# old dependency set while CI and the tests run the new one.
locked:
	uv lock --check

install-hooks:
	uv run pre-commit install
