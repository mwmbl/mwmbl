# Rust crates

- `mwmbl_core`: code shared between the server and the crawler, which `mwmbl_rank` links into
  the server's Python extension. A change to it needs a crawler release, see
  `mwmbl/crawler/release_check.py`.
- `crawler`: the crawler volunteers run, see [its README](crawler/README.md).
- `mwmbl_index`: the tantivy search index replacing the `TinyIndex` pages (issue #717), and
  `index-tool`, which builds one from an index dump. See the binary's doc comment for the
  pipeline.

`make rust-core` formats, lints and tests them, and CI requires all of them to be clippy-clean.

How to write Rust here, for people and agents alike: [AGENTS.md](AGENTS.md).
