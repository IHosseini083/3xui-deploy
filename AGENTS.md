# 3xui-deploy Engineering Guide (`AGENTS.md`)

Repository guidelines for human engineers and AI coding agents working on `3xui-deploy`.

## Architecture Map

- **`manage.sh`**: zero-dependency Bash TUI & CLI suite managing Docker Compose (`3xui_app`, `3xui_postgres`, `3xui_caddy`), 3x-ui compatibility adapters, TLS/certs, multi-page decoy site generation, Caddy reverse-proxy & probe redirection rules, backups/restores, host tuning, and WebPanel lifecycle.
- **`webpanel/`**: standalone zero-dependency Python 3.9+ stdlib Web Management Panel:
  - `webpanel/auth.py`: versioned scrypt password hashing (`scrypt$v2$`, `n=65536`; legacy hashes verify and rehash on login), server-side sessions, CSRF protection, per-IP/per-account/global login budgets (scrypt runs outside the auth lock, bounded concurrency), the single secret-redaction choke point (`sanitize_log_text` / `sanitize_output_text`), and secret-redacted audit logging.
  - `webpanel/probe.py`: `caddy/probe.conf` & `caddy/probe-state.json` persistence, SSRF-safe URL validation (numeric-IP encodings rejected, hostnames resolved at validation and probe time, every resolved address must be global, probe connections pinned to a validated IP with Host/SNI preserved and proxy environment ignored), target health probing, safe fallback state evaluation, and request simulation.
  - `webpanel/ops.py`: thread-safe allowlisted CLI bridge (`subprocess.run(..., shell=False)`) invoking `manage.sh` + safe host/container metrics inspection. Bounded async job queue, subprocess concurrency, output capture, and timeouts that kill the whole process group; all operation output is redacted before return, history, SSE, or logs.
  - `webpanel/server.py`: loopback-bound `ThreadingHTTPServer` with bounded handler threads, strict domain-only `Host`/`X-Forwarded-Host` validation, server-side base-path prefix enforcement (Caddy `X-Forwarded-Prefix` contract preserved), strict Origin (scheme+host+port, required on login) and `application/json` Content-Type enforcement, structured JSON errors (`{"error": ...}` with correct status codes, never dropped connections), security headers, and background redirect-target health monitor.
  - `webpanel/static/{index.html,app.css,app.js}`: responsive vanilla frontend with strict CSP compliance (no inline `<script>` or `on*=` attributes), Ctrl+K command palette, live alerts bell, operator profile menu, hash routing, and the field-manual design system described in invariant 8.
- **`tests/`**: automated test suites (`tests/test_manage.sh`, `tests/test_compat.sh`, `tests/test_webpanel.py`).
- **`.agents/skills/`**: modular agent runbooks for 3x-ui compatibility, decoy/probe engineering, webpanel development, and testing/release verification.

## Non-Negotiable Invariants

1. **Unix LF (`\n`) Line Endings Always**: Every `.sh`, `.py`, `.html`, `.css`, `.js`, `.json`, `.yml`, and `.md` file must use LF (`\n`). CI fails on any `\r`.
2. **Never Patch 3x-ui Core Internals**: Do not modify source files or templates inside `ghcr.io/mhsanaei/3x-ui`. Interact solely via documented CLI flags (`setting`), env vars (`XUI_DB_TYPE`, `XUI_DB_DSN`, `XUI_DB_FOLDER`, `XUI_BIN_FOLDER`), and the `settings`/`inbounds` schema through adapter functions in `manage.sh`.
3. **Zero External Runtime Dependencies**: `manage.sh` uses standard POSIX/Bash utilities; `webpanel/` uses Python 3.9+ stdlib only; `webpanel/static/` and `caddy/site/` use vanilla HTML/CSS/JS with zero CDN calls.
4. **Shell Quoting & Secret Hygiene**:
   - Escape all variables passed to `run`, `run_out`, `run_q`, or `ssh_cmd` with `quote_sh`.
   - Never pass passwords in CLI argv or `compose.yaml`. Use stdin (`_xui_set_credentials_stdin`, `python3 -m webpanel.auth`) and `0600` `.env` / `auth.json` files.
   - Never log raw passwords, `XUI_DB_DSN`, or session/CSRF tokens. Keep `_sanitize_log_text` and `auth.sanitize_log_text` updated.
5. **Preserve Mock & Caddy Contracts**:
   - Preserve `b=/app/x-ui; [ -x "$b" ] || b=/usr/local/x-ui/x-ui` inside `_xui_set_credentials_stdin` so `tests/test_manage.sh` mock sed hook matches.
   - Keep `generate_caddyfile` backward-compatible with its 12 positional parameters.
   - In Caddy v2 Caddyfiles, define `@named` matchers at the site-block level (never inside `handle { ... }`) and use `not header User-Agent *` (never `header !User-Agent`).
6. **Route Non-Interference & Decoy Stealth**:
   - Mount `@webpanel` (`/deploy/` or exclusive non-overlapping path) only on the main `PROXY_DOMAIN` vhost, never on dedicated subscription vhosts (`SUB_DOMAIN`), and never overlapping `PANEL_PATH`, `SUB_PATH`, `SUB_JSON_PATH`, or `@inbound_*`.
   - Generated decoy site files under `caddy/site/` must never contain `3x-ui`, `3xui`, `xray`, or VPN terminology.
7. **Transactional Rollback**: Mutating operations (`apply_version`, `_sync_caddy_if_active`, `manage_geo_assets`, `update_probe_config`) must validate/pull/snapshot before applying and automatically roll back on failure.
8. **WebPanel Design System (field manual / signal schematic)**: One committed direction, stated at the top of `webpanel/static/app.css`; do not blend in generic SaaS dashboard defaults. OKLCH custom properties only; ink is the primary action color and the single vermilion accent is signal only (active index tick, focus, running state), never decoration. Typography from local stacks only, no webfonts and no CDN: serif display stack (Iowan/Palatino/Georgia/Noto Serif) for headlines and numerals, humanist sans (Trebuchet/Lucida/Segoe UI/Noto Sans) for body, mono (Cascadia/Consolas/SF Mono/Menlo) for annotations, labels, and data. No Inter, Roboto, Arial, system-ui, or Space Grotesk. Hairline rules, numbered index sections, and ruled ledgers instead of shadowed floating cards, card-in-card nesting, gradients, glows, or backdrop-blur. Motion budget: one staggered view-opening rise plus crisp state transitions, reduced-motion respected. No filler SaaS copy, no decorative icons, no em dashes in user-facing copy, and no fake controls or data: every element maps to real backend behavior. Light theme is cool paper, dark theme is the same manual as a carbon copy; default follows the OS preference and the toggle persists. Fully responsive (360px to large desktop, zero horizontal overflow, 44px coarse-pointer targets), AA contrast computed in both themes, visible focus states, ARIA semantics, modal focus trap, double-submit guards, and dirty-form preservation. After UI changes, run an anti-slop review pass (silhouette test, first/second-order cliches, structural bloat, interaction polish) and verify with real screenshots at desktop, tablet, and mobile widths before claiming done.
9. **Backend Contract Discipline**: Every API error is structured JSON with a correct status code; validation errors, authorization errors, operational failures, and internal errors stay distinguishable, and failures are never reported as success. Enum inputs are rejected when unknown, never silently coerced (for example subscription `mode`). All operation output passes the redaction choke point in `webpanel/auth.py` before it is returned, persisted, streamed, or logged; extend that one place instead of adding ad-hoc redaction. Probe targets go through the resolve-and-pin SSRF validation in `webpanel/probe.py`; never fetch a user-supplied URL by hostname. Concurrency stays bounded (handler threads, job queue, subprocess semaphore, output caps) with `429`/`503` on saturation. Keep `.agents/skills/webpanel-development/references/api-contract.md` in sync with any endpoint change.
10. **Fail-Closed Operations**: `generate_caddyfile` validates all parameters at its boundary; database-supplied paths/domains/ports are validated before use. Backup success requires a verified archive; a failed dump keeps no archive and prunes nothing. Restores validate and screen the archive (including `compose.yaml` host-access checks) before stopping containers, and a failed pre-restore snapshot aborts. Release self-updates require `SHA256SUMS.txt` verification and roll back all targets on partial failure. Headless deploy exits non-zero on verification failure or remaining default credentials. Mutating local CLI operations hold the `flock` operation lock.

## Verification Commands

- Line endings: ensure no `\r` in modified files.
- Bash checks:
  - `bash -n manage.sh tests/test_manage.sh tests/test_compat.sh`
  - `bash tests/test_manage.sh`
  - `bash tests/test_compat.sh`
- Python checks:
  - `python3 -m py_compile webpanel/__init__.py webpanel/auth.py webpanel/probe.py webpanel/ops.py webpanel/server.py tests/test_webpanel.py`
  - `python3 -m unittest discover -s tests -p "test_*.py" -v`
- CLI smoke: `./manage.sh --help`
