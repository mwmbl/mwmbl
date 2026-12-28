# Rust crates

- `mwmbl_core`: code shared between the server and the crawler, which `mwmbl_rank` links into
  the server's Python extension. A change to it needs a crawler release, see
  `mwmbl/crawler/release_check.py`.
- `crawler`: the crawler volunteers run, see [its README](crawler/README.md).
- `client`: the start of a standalone client app that runs a volunteer's crawler
  directly instead of through Docker (issue #815); for now just the process-supervision
  core (spawn, stop, health), no window yet. Its checks also run on Windows and macOS,
  see `.github/workflows/client-ci.yml`.

`make rust-core` formats, lints and tests them, and CI requires both to be clippy-clean.

How to write Rust here, for people and agents alike: [AGENTS.md](AGENTS.md).
