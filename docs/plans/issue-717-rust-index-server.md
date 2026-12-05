# Issue #717: Rust index server as the single writer to the index

The Rust crawler produces results faster than the Python server can index them, and the
Rust `TinyIndex` can't run on the server because it allocates one `RwLock` per page (~6–8 GB
at 102M pages). Today several Python processes write the index and coordinate with OFD
page locks. When this is finished, `mwmbl_core`'s `TinyIndex` is a lock-free, partitioned
handle: page `p` is only ever read or written by owner thread `p % K`. The crawler uses
that handle on its own index file. On the server, a Rust index server built on it is the
only writer to the main index: an axum HTTP/JSON server on a Unix socket, started as a
child process of the app, with every Python writer of the main index as its client.

Design decisions, from the issue thread and review:
- **We stay on TinyIndex.** Tantivy was tried and abandoned.
- **Rust indexing is the source of truth.** There is no byte-for-byte parity goal with
  Python. A difference is accepted when the Rust behaviour is reasonable; in particular,
  URLs with no domain (IP hosts, unparseable URLs) are dropped.
- **Lock-free partitioning.** Each owner thread is an OS thread fed by a
  `std::sync::mpsc` channel, answering on a `tokio::sync::oneshot`. It handles one
  request at a time: read the page, merge, write, reply. Grouping requests per page was
  benchmarked and gave no gain. Reads go on the same channel, so a read always sees the
  writes queued before it.
- **Writes are operations, never finished pages.** No client does read-modify-write, so
  there is no compare-and-swap. Indexing is one operation; the other is a small `remove`
  (given URLs from given terms), used by purge and widget cleanup.
- **The only lock is one whole-file `flock(LOCK_EX)`,** taken at startup, so two
  processes never own one file (two crawlers sharing a home directory, or old and new
  containers during a deploy).
- **Single writer, so an undecodable page is real damage.** The owner thread resets it
  and logs it.
- **HTTP, not gRPC.** Axum with JSON on a Unix socket, under `/v1/`. Python uses `httpx`
  with `HTTPTransport(uds=...)`.
- **Started as a plain child process from `main.py`,** in the simplest way that works
  alongside gunicorn. The server is an executable of its own (`rust/index_server`,
  `mwmbl-index-server`), not part of `mwmbl_rank`, so it could later serve the API without
  Python. The Dockerfile builds it into `/venv/bin`.
- **Out of scope.** Curations are deprecated and not supported. The external cache stays
  out of the server: only `mwmbl/indexer/external_cache.py` writes that file, so its
  existing locking stays.
- **Python keeps the blacklist check** and filters documents before sending them.
- **No speculative robustness.** No body or concurrency limits, no forward compatibility
  for unknown values or extra tuple elements, no `process::abort`, no lock-wait polling or
  abandon machinery.

## PR 1: Partitioned, lock-free TinyIndex in mwmbl_core (Done)
**Estimated added lines:** ~450
**Files:** rust/mwmbl_core/src/indexer.rs, rust/mwmbl_core/src/partition.rs, rust/crawler/src/crawler.rs, rust/crawler/Cargo.toml

Replace the page locks with `K` owner threads (`K` a constructor argument and a crawler
flag). `index_documents`, `index_pages` and `retrieve` keep their async signatures. Take
the whole-file `flock` in `from_file` for `WRITE` mode. Raise the crawler version.

- Opening a 102M-page index allocates nothing proportional to it.
- Concurrent `index_documents` calls on overlapping pages lose no documents.
- A second `WRITE` open of the same file fails while the first is alive.

## PR 2: Write index pages in Python's array format (Done)
**Estimated added lines:** ~200
**Files:** rust/mwmbl_core/src/indexer.rs, test/…

Rust writes pages as the tuples Python's `as_tuple` writes, trailing `None`s trimmed, and
fixes `find_stored_copies`, which was inverted relative to `mwmbl/indexer/agreement.py`.

- A page Rust writes is read by Python.

## PR 3: Index server crate
**Estimated added lines:** ~400
**Files:** rust/index_server/…, Dockerfile

Axum on a Unix socket: `POST /v1/documents` (`index_documents`, returning stored URLs,
new URLs, page counts and agreements), `POST /v1/pages`, `POST /v1/retrieve` and
`GET /v1/health`. Run as `mwmbl-index-server SOCKET_PATH INDEX_PATH NUM_THREADS`. The server binds at once and queues writes until it holds the `flock`, so
during a deploy the new container accepts requests while the old one finishes; Dokku's
wait-to-retire (~60 s) is longer than the clients' retry budget, so they must not have to
wait to connect. On SIGTERM it drains its queues and exits.

- Tests drive the router with `tower::ServiceExt::oneshot`.

## PR 4: Remove operation
**Estimated added lines:** ~150
**Files:** rust/mwmbl_core/src/indexer.rs, rust/mwmbl_core/src/partition.rs, rust/index_server/src/api.rs, rust/crawler/Cargo.toml

`POST /v1/remove` takes `{term, url}` pairs and removes each URL from the documents its
term retrieves (those filed under the term, or under no term), through the page's owner
thread. It returns how many distinct URLs were removed. Purge sends a pair for each of a
document's tokens and its own term; widget cleanup sends its stale (key, URL) pairs, so it
never touches a crawled document with the same URL. Raise the crawler version.

## PR 5: Python client and server startup (Done)
**Estimated added lines:** ~250
**Files:** mwmbl/indexer/index_client.py, mwmbl/main.py, mwmbl/settings_common.py, test/conftest.py, test/test_index_client.py, test/test_index_server.py

`IndexClient` wraps the endpoints, including `remove`. Requests retry on connection errors
and 503s for up to 40 s and time out after 40 s, each inside gunicorn's 120 s worker
timeout, then raise. A retried write can apply twice. `main.py` starts the server's
executable, `INDEX_SERVER_BINARY`, with `subprocess.Popen` before gunicorn when `RUN_INDEX_SERVER` is set, on the socket
`INDEX_SERVER_SOCKET`, and gunicorn's `on_exit` sends it SIGTERM and waits for it to
drain. gunicorn's master reaps any child with `waitpid(-1)`, which `Popen` survives. A
thread stops gunicorn if the server dies, and the master then exits with status 1 so the
container restarts. It defaults off and stays off in production until PR 8: until then
Python still writes the same file under OFD locks the owner threads don't take. A pytest
fixture starts the server as `main.py` does.

## PR 6: Indexing fixes (Done)
**Estimated added lines:** ~200
**Files:** rust/mwmbl_core/src/indexer.rs, rust/mwmbl_core/src/agreement.rs, rust/mwmbl_core/src/constants.rs, rust/mwmbl_core/tests/…

Real fixes to Rust indexing, each with a test:
- The kept copy's author is last in `user_ids` (agreements rely on it; `MAX_USER_IDS=2`).
- Title dedup does not merge ids.
- Trigram similarity works on short strings.
- Re-storing a widget replaces it in place.
- Only terms with incoming documents are re-ranked.

## PR 7: Batch indexing through the server (Done)
**Estimated added lines:** ~300
**Files:** mwmbl/indexer/index_batches.py, mwmbl/indexer/index_client.py, mwmbl/crawler/app.py, test/…

With `RUN_INDEX_SERVER` on, `index_documents` and `index_pages` call the client; the
blacklist filter and text cleaning stay in Python. A write to any file but the main index
fails loudly. Each process has one client, cleared on fork. POST /crawler/results answers
503 when the server is unavailable.

- A test indexes fixture batches through the server and checks properties: the expected
  URLs are stored, blacklisted and domainless URLs are dropped, and agreements name the
  last author.
- Known gaps: the volunteer crawler doesn't retry a 503, so it loses that batch's
  submission during a long deploy handover; and management commands in `dokku run`
  can't reach the container-local socket, so they fail with the setting on.

## PR 8: Purge and widgets through the server (Done)
**Estimated added lines:** ~200
**Files:** mwmbl/indexer/purge_blacklisted.py, mwmbl/management/commands/index_widgets.py, test/…

Purge and widget cleanup use `remove`; widget storing uses `index_pages`. Nothing on the
server opens the main index in `"w"` mode any more, except offline tools.

## PR 9: Cleanup
**Estimated added lines:** ~50 (mostly deletions)
**Files:** mwmbl/tinysearchengine/indexer.py, mwmbl/indexer/index_batches.py, test/…

Delete the Python indexing path (`combine_documents`, `_store_pages`) and any page
locking only the main index used; the external cache keeps its own. Deletes this plan
and says `Closes #717`.
