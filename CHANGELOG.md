# Changelog

All notable changes to `3xui-deploy` are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [v3.1.0] - 2026-12-16

### Security
- **SSRF validator parity**: the Bash redirect validator now rejects the same classes as `webpanel/probe.py`: URL fragments, IPv6 documentation/multicast/IPv4-mapped and embedded forms, numeric host encodings (octal/hex/short), empty explicit ports, documentation/benchmarking/reserved IPv4 ranges, and additional internal suffixes. Python additionally rejects fragments and empty explicit ports, and rejects malformed boolean strings in probe updates instead of coercing them to `false`.
- **Log redaction parity**: `_sanitize_log_text` in `manage.sh` now redacts YAML/colon DSN forms, generic `password=`/`token=`/`secret=`/`api_key=`/`csrf_token=`/`session_token=` assignments, URL userinfo, `Authorization`/`Bearer`/`Basic`, `Cookie`/`Set-Cookie`, and WebPanel session cookies, matching the Python choke point. The Python redactor also covers `XUI_DB_DSN:`/`POSTGRES_PASSWORD:` YAML forms and `-password :` variants.
- **Bounded auth state**: the failed-login bucket map is capped (`MAX_FAILURE_KEYS`) so rotating IPs/accounts cannot grow memory without limit.
- **Config & systemd hardening**: `save_config` writes atomically and refuses symlinked targets; the WebPanel systemd unit and loopback-only verification `curl` calls ignore proxy environment variables (`--noproxy '*'`).

### Reliability & Backend Logic
- **HTTP semantics**: oversized JSON bodies return `413` instead of `400`; login rejects non-string credentials with `400`; requests with invalid URI/header syntax (`ValueError`) return structured `400` JSON instead of `500`; handlers do not keep unbounded keep-alive connections alive; SSE streams now refresh session activity while open.
- **Job progress integrity**: job line cursors are absolute offsets (`next_index`/`total_lines`), so output stays correct after the per-job line cap trims old lines; history pruning is centralized and only evicts terminal records.
- **Async subprocess timeouts** no longer block forever if a killed child cannot be reaped; long single lines are capped without corrupting the newline state.
- **Probe fallback consistency**: when a state transition cannot sync Caddy, `probe-state.json` is reverted so status never claims a fallback that is not live.
- **Decoy updates**: failed regeneration restores the previous `index.html` along with `probe.conf`; custom HTML is returned by `GET /api/decoy` so the editor can preserve it; `probe.conf` saving validates every field at the CLI boundary (`save_probe_conf`), mirroring the WebPanel validator.
- **Redeploy rollback**: non-interactive redeploy requires `--yes`; a failed `compose up -d` during redeploy restores the pre-redeploy `compose.yaml`/`.env` and restarts the previous stack. `configure_reverse_proxy_cli` loads panel info before validating and rolls back when persisting loopback/domain settings fails.
- **Firewall sync**: `inbounds sync-fw` reports failures, exits non-zero when any rule fails, and reloads firewalld once after applying rules.
- **Smaller fixes**: certificate apply validates its domain/IP argument; panel update parsing rejects non-absolute/control-character cert paths; `/api/overview` metrics add `swap_percent`; `/api/probe` reuses a short-lived protected-path cache.

### UI/UX
- **Design system modernization**: rewrote `webpanel/static/app.css` on one 4px spacing scale, a single type scale, consistent panel surfaces (bordered ruled panels instead of borderless chapter tops), consistent control heights, restrained radii, one motion system, and refined OKLCH palettes for light and dark themes using `color-mix()` for status borders.
- **Component consistency**: unified buttons, inputs, selects, switches, pills, alerts, panels, tables, tabs, dialogs, toasts (now click-to-dismiss and `role=status`/`alert`), empty states, and ledgers across every view; added an inline SVG favicon without external assets.
- **Dashboard clarity**: the KPI strip now reports memory/swap percentage and TCP congestion/BBR state explicitly; Settings & Network surfaces default-credential warnings and BBR status; alerts stay in sync from overview refreshes.
- **Responsive correctness**: fixed narrow-viewport (360px) overflow in long action labels, tightened 640/480/360 breakpoints, hid non-essential topbar controls on phones, and kept 44px coarse-pointer targets.

## [v3.0.2] - 2026-12-15

### Fixed
- **SSL cert issuance without an email**: issuing a certificate from the WebPanel with the email field left blank failed instantly with `Unknown option: -`. The backend filled the optional email slot with a bare `-` placeholder, which `manage.sh`'s option parser rejected before the command ever ran. The backend now omits blank optional arguments instead of placeholder-filling them (and its manage.sh runner fails closed if any op builder ever produces a bare `-` or empty positional), `certs issue <domain> [email] [none|caddy|panel]` treats a lone apply mode as "no email", and a bare `-` is parsed as a positional value so the legacy placeholder form keeps working.

## [v3.0.1] - 2026-12-15

### Fixed
- **Sidebar full-height surface**: the app shell is now locked to the viewport height and the content column scrolls independently, so the sidebar (desktop column, tablet index rail, and mobile drawer alike) always spans the full height with the masthead pinned at the top and the operator footer at the bottom, however long the page runs. Previously the document scrolled and the sticky sidebar painted only one viewport of surface, so on long pages its background ended partway down and the footer floated mid-page.
- **Sidebar and whole-panel consistency**: the index column sits on a half-tone of the paper with fixed number columns, one row height, tonal active/hover states, inset focus ring, and the sign-out glyph restored; only the index scrolls on short viewports (masthead and operator footer stay put), and tablet widths (901-1200px) collapse it to a numbered index rail with tooltips instead of jumping straight to a drawer. One motion token system (fast/standard/slow durations, two easings) now drives every transition, with matching fade/rise entrances for palette, modal, popovers, console drawer, toasts, and the mobile drawer (body scroll locked while open, overscroll contained). The refresh loading state is visible at last (a signal rule under the running head, absolutely positioned so nothing shifts; stale freshness turns warn-colored), the staggered view-opening rise plays on entry only and no longer replays on data refresh, scroll position and in-section focus survive refreshes, exact control heights and minimum panel-header/list-row heights stop sibling misalignment and layout shift, a stable scrollbar gutter prevents width jumps, and long values wrap deliberately in alerts, toasts, and ledgers.
- **WebPanel UI precision polish**: browser autofill no longer repaints password fields olive/yellow (theme surface and ink forced in both themes, Chromium and Firefox); operation/session list rows use a fixed actions column so status pill and Inspect button align identically regardless of message length; all topbar controls share one height with a shorter search label; form button rows stretch to equal height and share width instead of leaving orphan buttons (TLS certificate source actions included); checkbox rows, panel headers, KPI numerals (no wrapping, meters aligned), key/value ledger rows (values no longer clip), inline forms, and modal actions aligned to the spacing scale; two-column panel headers now start on the same line; network topology session age no longer renders as "defaultm".
- **Dashboard deployed-state balance**: TLS Certificates is now its own numbered section stacked under Service Containers in the left column, with Exposed Endpoints holding the right column, so a deployed dashboard (2 containers, several certificates) no longer leaves a dead void under the containers; the empty state and stacked tablet/mobile order (containers, endpoints, certificates) stay coherent. KPI ledger columns rebalanced toward Memory/Disk and KPI numerals wrap deliberately instead of truncating with an ellipsis (the Disk Usage value no longer clips); lone status pills in stacked list rows keep their natural width instead of stretching full width on mobile.

## [v3.0.0] - 2026-12-14

### Changed
- **WebPanel UI redesign (field manual / signal schematic)**: one committed design direction replacing the generic dashboard: cool paper with subtle grain, ink-black editorial serif headlines and numerals, humanist sans body, mono annotations, OKLCH palette with ink as the primary action color and a single vermilion signal accent, numbered index sidebar (01-08), running-head topbar with double rule and underlined search line, ruled ledger KPI strip and manual-chapter sections with numbered headers instead of shadowed cards, square status tags, stamped uppercase buttons, underline tabs, asymmetric login title page with numbered index, and one staggered view-opening motion moment (reduced-motion respected). Dark theme is the same manual as a carbon copy; the default follows the OS preference and the toggle persists. Fully responsive (360px to large desktop, drawer + ruled bottom nav on mobile, 44px coarse-pointer targets), AA contrast computed in both themes, hash routing, modal focus trap, ARIA tabs, double-submit guards, and dirty-form preservation. Zero-dependency vanilla frontend, no webfonts or CDN, CSP and backend contracts preserved.
- **WebPanel topbar**: functional Ctrl+K command palette (filters all 8 sections by name/keywords, plus real actions: refresh, operation console, theme toggle, backup, sign out; arrow keys + Enter + Esc), alerts bell with live badge fed by health/certificate state from `GET /api/overview`, and an operator profile menu (domain, version, settings, theme, sign out). No placeholder controls.

### Security
- **Caddyfile injection (B-01)**: `generate_caddyfile` validates all 12 parameters at its boundary and fails closed; panel/subscription paths, domains, and ports read from the database/`setting` output are validated before use.
- **Restore safety (B-02)**: restored `compose.yaml` is screened for `privileged: true`, host namespaces, dangerous host bind mounts/`docker.sock`, broad `cap_add`, and devices, requiring explicit confirmation; extraction always uses `--no-same-owner --no-same-permissions` (unsafe fallback removed); a failed pre-restore snapshot aborts the restore; validation happens before containers are stopped.
- **Self-update integrity (B-04)**: release updates require `SHA256SUMS.txt` verification (missing sums abort unless `--force`), downloaded version must match the requested ref, script targets are replaced atomically, and all targets plus the WebPanel tree roll back on partial failure.
- **Headless deploy (B-05)**: deploy exits non-zero when panel verification fails or default `admin / admin` credentials remain (explicit opt-out: `--allow-default-credentials` / `XUI_ALLOW_DEFAULT_CREDENTIALS=1`); redeploy backs up `compose.yaml`/`.env` and preserves existing Postgres credentials when `pgdata/` exists; unsupported latest 3x-ui versions are refused without `--force-compat`.
- **Validator overflow (B-20)**: numeric validators length-check before arithmetic; tag length cap, SSH leading-dash rejection, and numeric-TLD domain rejection added.
- **WebPanel backend hardening**: probe-target SSRF validation now rejects numeric-IP encodings (octal/hex/short forms), CGNAT and all non-global ranges, resolves hostnames at validation and probe time, and pins probe connections to a validated IP (Host/SNI preserved, proxy environment ignored); all operation output is secret-redacted at a single choke point (including `Password :`, bare DSNs, `password=`/`token=`/`api_key=`, Authorization/Cookie/CSRF values) before return, history, SSE, or logs; login throttling adds per-account and global budgets with scrypt outside the auth lock and versioned scrypt parameters (`n=65536`, legacy hashes verify and rehash on login); strict Origin (scheme+host+port, required on login) and `application/json` Content-Type enforcement; base-path prefix enforced server-side (Caddy `X-Forwarded-Prefix` contract preserved); session/job lists scoped to the caller; external `auth.json` resets revoke live sessions.

### Fixed
- **Subscription mode validation**: an unknown subscription `mode` sent to the WebPanel API is now rejected with a validation error instead of being silently coerced to `dedicated`, which could misconfigure the subscription server.
- **Backup integrity (B-03)**: failed SQLite `.backup`/`pg_dump` now fails the backup with no archive kept and no pruning; WAL is never deleted after a failed online backup; archives are uniquely named and verified before success is reported; cron pruning only follows a verified archive.
- **`cert_revoke` without Docker**: inputs are validated first and local cert deletion plus Caddyfile regeneration no longer require Docker/Compose; partial failures (DB clear, Caddy sync, restart) are reported with a non-zero exit.
- **Operation locking (B-06)**: mutating local CLI operations take an exclusive `flock` (`$INSTALL_DIR/.manage.lock`, `XUI_DISABLE_OP_LOCK=1` to disable; remote mode unlocked by design) and temp/backup files use unique names.
- **WebPanel reliability bounds**: fixed a `_probe_lock`/`_op_lock` lock-order-inversion deadlock (single ordering, transactional probe/decoy updates with rollback); socket timeouts and bounded handler threads, bounded async job queue (`429` when full, queued jobs expire and re-validate their session), synchronous-operation wait bound (`503`), subprocess timeouts kill the whole process group, bounded output/log-tail reads, SSE auth re-checks with stale history jobs marked failed on restart, and structured JSON errors instead of dropped connections.

## [v2.0.0] - 2026-11-20

### Added
- **Semantic Versioning & Release-Aware Upgrades**:
  - Added canonical `VERSION`, `DEPLOY_VERSION`, `webpanel.__version__`, `--version` / `version` CLI commands, and WebPanel version visibility.
  - Upgraded `self-update` to track the latest GitHub Release tag (`vX.Y.Z`) with automatic fallback to `main`, explicit `<tag|main>`, `--check`, `--force`, optional `SHA256SUMS.txt` verification, synchronized full-stack WebPanel file updates, and clean service restart handoff.
  - Added `GET /api/version` (`?check=1`) and upgraded `POST /api/self-update` with target/force selection and reload coordination.
  - Added GitHub Actions CI version-sync enforcement and automated tagged Release publishing (`SHA256SUMS.txt` + changelog notes).
- **Mobile-First WebPanel v2 Control Plane**:
  - Rebuilt `webpanel/static/{index.html,app.css,app.js}` as a responsive 8-view console (`overview`, `certs`, `network`, `probe`, `inbounds`, `deploy`, `operations`, `settings`) with mobile drawer + bottom navigation bar, horizontal sub-tabs, dark/light theme, and strict CSP/XSS compliance.
  - Added Live Operation Console Drawer powered by Server-Sent Events (`GET /api/jobs/<id>/stream`) with automatic incremental polling fallback (`GET /api/jobs/<id>?since=N`) and redacted persistent operation history (`logs/webpanel-ops-history.json`).
  - Added severity-badged confirmation dialogs (including typed confirmation phrases for high-risk actions).
- **Expanded CLI & WebPanel Operations**:
  - Full SSL/TLS certificate lifecycle: inspect (`cert/` + Caddy ACME certs), issue Let's Encrypt standalone, generate ECDSA P-256 self-signed, renew, apply (`caddy`/`panel`), and revoke (`certbot revoke` + DB/Caddy cleanup).
  - Non-interactive `manage.sh` subcommands & WebPanel endpoints for `deploy`, `settings`, `proxy configure`, `dns`, `firewall` (with SSH & active proxy port lockout protection), `xray-status`, `backup cron-*`, and `webpanel update-settings`.
  - Backend performance & runtime sync: gzip + ETag/304 caching on `/assets/*` and hot-reload of `webpanel.conf` settings.

## [v1.0.0] - 2026-06-01

### Added
- Zero-dependency Bash TUI & CLI manager (`manage.sh`) for local and multiplexed SSH remote deployments of `mhsanaei/3x-ui` (SQLite & PostgreSQL).
- Forward-compatibility guardrails (`compat`), DB schema probing, preflight container checks, redacted diagnostic logging, and transactional rollback.
- Hardened Caddy v2 reverse proxy (`3xui_caddy`), multi-page decoy websites, SSRF-safe probe redirection with automatic health fallback, and standalone Python stdlib WebPanel (`/deploy/`).
- Security compliance audit, multi-protocol inbound proxy/firewall syncing, online backups, BBR tuning, and GeoIP/GeoSite updaters.
