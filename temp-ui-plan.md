What the client has to drive

From docker-compose.yml and Dockerfile.crawler:

- Image: mwmbl/crawler:stable, container mwmbl-crawler, restart policy unless-stopped, volume crawler_data → /home/mwmbl/.mwmbl.
- Required env: MWMBL_API_KEY, MWMBL_CONTACT_INFO.
- Optional env: MWMBL_REMOTE_SERVER (default https://api.mwmbl.org), MWMBL_DEVICE_NAME, and tuning knobs (CRAWL_THREADS, BLOCKING_THREADS, CRAWL_MAX_TASKS, SUBMIT_MAX_TASKS, CRAWL_DELAY_SECONDS).
- Health: the container writes .mwmbl/indexing.health; the image's HEALTHCHECK considers it healthy if touched in the last 10 minutes. docker inspect exposes that as State.Health.Status — a natural "is it working?" indicator for the GUI.
- Updates: docker compose pull && docker compose up -d (recreate only when the pulled digest changed).

One important correction to the mental model: you can't change env vars on an existing container. "Setting" them means writing them to config (.env / compose) and recreating the container. The GUI should read live values from docker inspect (truth) but write changes to the project's .env, then docker compose up -d (or --force-recreate) and wait for healthy. That also means the config survives app restarts and is the same mechanism the CLI docs describe.

The big constraint: Docker itself

A no-installer, no-dependency app can't make Docker a non-dependency on Windows/macOS without bundling a VM (huge, admin rights). So the realistic position:

- Linux: Docker Engine (user in docker group or rootless Docker/Podman socket), or Docker Desktop.
- Windows/macOS: Docker Desktop (or OrbStack/Colima; any configured docker context works). Docker Desktop must be running; its named pipe needs no admin for the logged-in user.
- Permissions: don't ask for elevation ever. The app inherits whatever docker CLI rights the user has. On failure, detect the specific case and show the exact fix (e.g. sudo usermod -aG docker $USER, then log out/in; or "Start Docker Desktop"). This is the BOINC-like "first-run diagnostics" screen, and it's where most of the UX work actually lives.
- Windows reality check: Docker Desktop is a heavy prerequisite for a non-technical user, and is licensed restrictively for large companies. Acceptable for v1 if we guide installation; worth noting as a risk and potentially revisiting a native crawler build later on Windows/macOS.

Talking to Docker: use the docker CLI via argv (never a shell), with docker compose in v2 JSON output where available and docker inspect as the stable data source. That automatically supports Docker Desktop, rootless Docker, OrbStack, and Podman's docker shim; talking to the raw socket API would lock out contexts and hand-roll auth.

Existing installs: because container_name: mwmbl-crawler is fixed, two compose projects would collide. On startup, inspect the existing container's compose labels (com.docker.compose.project.working_dir, ...config_files). If found, adopt that project directory and edit its .env; if not found, create an app-managed directory with a compose file the app embeds and owns. Keep that embedded compose in sync with the repo's (a CI check can guard against drift).

Recommended architecture

Go, single static binary per OS, embedded web UI opened in the default browser (with an optional tray icon and --background mode).

Why this fits your constraints best:

- One binary, zero runtime dependencies on all three OSes — no WebView2/WebKitGTK to be missing, no Electron, no Python.
- Cross-compiles from CI to Linux/Windows/macOS without cgo. "Installer-less" is literally a downloadable file; uninstall = stop and delete.
- HTML UI is trivial to make BOINC-like (big status card, Start/Stop, log tail, a settings form) and matches the project's existing front-end skills.
- Backend has a clean Go interface for the Docker runner, so status/update logic is unit-testable with a fake runner.

Trade-offs and alternatives to consider:

- Web UI means a background process + browser tab rather than a native window; needs a tray/background mode so users can close the tab and stay crawling.
- If you want a genuine native window with no browser, egui (Rust) or Fyne (Go) are the alternatives. egui matches the repo's Rust familiarity but macOS cross-compilation from Linux needs a macOS CI runner; Fyne needs cgo (also awkward for macOS cross-builds). Tauri is a hard no for "no dependencies" because of Linux WebKitGTK and Windows WebView2.

Mode & updates (replaces the systemd assumption):

- The app is the update scheduler: on launch and every N hours, compare the local image digest with the registry's for mwmbl/crawler:stable; if changed, docker compose pull + up -d, then wait for health. restart: unless-stopped keeps the container alive while the app is closed.
- Optional "start at login" per user, no admin: Startup folder/HKCU Run (Windows), LaunchAgent (macOS), ~/.config/autostart or systemd --user (Linux). The app can still document the existing Linux systemd path for headless servers; the two don't conflict as long as the app doesn't recreate the container while systemd owns it (or the app detects systemd and goes read-only/update-only). Flag this as a design point.

Storage: portable config directory next to the binary (or per-user if the dir isn't writable), containing .env, docker-compose.yml (only for fresh installs), a client.json for non-crawler settings (update interval, autostart), and the API key file with 0600 permissions. Never put secrets in argv.

Security/trust notes: Docker access is root-equivalent on Linux, so the app is only as privileged as the user already is — say so in the README. Validate inputs (contact info non-empty, URLs parse, thread counts are positive ints); render log lines as text; no shell interpolation.

---

Plan based on user's good choices. Updated plan around Rust + egui:

Stack notes for egui

- New crate rust/client/ using eframe/egui, edition 2024, following rust/AGENTS.md (strict Clippy lints, anyhow errors). Single binary release artifact per OS, built in CI: Linux x86_64, Windows x86_64 (GUI subsystem, no console window), macOS x86_64/aarch64 (zipped .app bundle — still no installer, just drag out). Keep the Docker/system logic in a library module separate from the eframe::App so it can be tested without opening a window.
- No blocking the UI thread. All docker calls run on a worker thread; results come back over a channel and trigger ctx.request_repaint(). The app is an explicit state machine: DockerMissing, DaemonNotRunning, PermissionDenied, NoContainer, Starting, Healthy, Unhealthy, Updating, Stopped, Error — the UI is essentially a rendering of that state, which keeps it rudimentary and predictable.
- Docker calls: std::process::Command with argv only (no shell), commands with timeouts. docker inspect --format '{{json .}}' <container> parsed with serde is the source of truth for state, health and live env; docker compose ... --format json for project status. Adopted projects run compose from their original working directory/config files; fresh installs get an app-owned directory containing an embedded compose.yaml (a test asserts its image/container/volume/env names stay in sync with the root docker-compose.yml).
- Writing settings: the form edits .env in the project directory (preserving comments and unknown keys for adopted projects), then docker compose pull/up -d to recreate. Read-back from docker inspect after recreation; env never goes in argv.
- Config location: portable directory beside the binary when writable, otherwise the per-user platform config dir; API key file permissions 0600.
- Tray/background: tray-icon optional; on Linux the binary links the usual desktop libs (X11/Wayland/GL) — that's the only "dependency", and every desktop has them.

Phases

1. Spike — rust/client crate, headless Docker layer (detect CLI/daemon/permissions/context, adopt-or-create project, up/down/status/logs, .env edit + recreate) with unit tests against a fake runner; CI cross-build for all three OSes.
2. Core UI — egui status screen + start/stop + update-now + log tail; settings form for API key, contact info, device name, advanced env vars.
3. Onboarding — first-run wizard with platform-specific Docker diagnostics and the "get an API key" link, then wait-for-healthy verification.
4. Background & updates — tray/hide-on-close, periodic registry digest check and recreate, per-user autostart (HKCU Run / LaunchAgent / XDG autostart), and a toggle to disable app-driven updates if a Linux systemd timer already exists.
5. Release & docs — GitHub release build matrix, checksums, book page for non-technical volunteers.