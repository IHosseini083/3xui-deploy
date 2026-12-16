---
name: webpanel-development
description: >-
  Guides development of the standalone Python stdlib Web Management Panel in webpanel/
  and its systemd/Caddy integration in manage.sh. Use when adding API endpoints, UI views,
  authentication/session hardening, or manage.sh operational bridges.
---

# Standalone Web Management Panel Development

Use this skill when modifying `webpanel/*.py`, `webpanel/static/*`, or the WebPanel lifecycle functions in `manage.sh`.

## Security & Design Rules

1. **Zero External Dependencies**:
   - Backend uses Python 3.9+ standard library only (`http.server`, `hashlib.scrypt`, `hmac`, `secrets`, `subprocess`, `threading`, `json`, `urllib`, `ipaddress`).
   - Frontend (`webpanel/static/`) uses vanilla HTML/CSS/JS with zero external CDNs, zero inline `<script>`, and zero `on*=` attributes so strict CSP (`script-src 'self'`) holds.
2. **Fail-Closed Access Control & Exclusive Domain Routing**:
   - Bind strictly to `127.0.0.1` (or `::1`) via `WEBPANEL_BIND`.
   - Validate `X-Forwarded-Host` (trusted only from loopback peer) / `Host` against `WEBPANEL_DOMAIN`; return `403` on any mismatch or raw IP request.
   - Caddy mounts `@webpanel` (`WEBPANEL_PATH`, default `/deploy/`) **only** inside the main `PROXY_DOMAIN` site block and **never** on dedicated subscription domains (`SUB_DOMAIN`).
   - Every `/api/*` endpoint except `GET /api/auth/status` and `POST /api/auth/login` requires a valid session cookie (`3xui_deploy_sid`, `Path=<WEBPANEL_PATH>; HttpOnly; Secure; SameSite=Strict`).
   - Every state-changing request (`POST`, `PUT`, `PATCH`, `DELETE` except login) requires matching `Origin` and `X-CSRF-Token` verified with `hmac.compare_digest`.
3. **Subprocess & XSS Safety**:
   - Call `manage.sh` only via fixed allowlisted argument lists in `webpanel/ops.py` with `shell=False` and `self._op_lock`.
   - Never pass passwords via argv; `webpanel.auth` CLI reads passwords from `stdin`.
   - In `webpanel/static/app.js`, render dynamic strings with `.textContent` only (never `.innerHTML`).
   - Keep [API Contract Reference](./references/api-contract.md) updated when adding or changing endpoints.
4. **Backend Contract Discipline**:
   - Errors are structured JSON (`{"error": ...}`) with correct status codes; never drop a connection or report failure as success. Saturation returns `429` (job queue, login budgets) or `503` (sync wait, handler threads).
   - Reject unknown enum values (for example subscription `mode`); never silently coerce input to a default that changes behavior.
   - All operation output passes the redaction choke point (`auth.sanitize_log_text` / `sanitize_output_text`) before return, history, SSE, or logs. Extend that one place; do not add ad-hoc redaction.
   - Probe targets use the resolve-and-pin SSRF validation in `webpanel/probe.py`; never fetch a user-supplied URL by hostname, and never follow redirects.
   - Keep concurrency bounded: handler threads, async job queue, subprocess semaphore, output caps, process-group kill on timeout. SSE streams re-check authentication; session/job lists stay scoped to the caller.
5. **Design System (field manual / signal schematic, modernized)**:
   - One committed direction, documented at the top of `webpanel/static/app.css`. OKLCH tokens only (use `color-mix()` for translucent state borders); ink is the primary action color, the vermilion accent is signal only. Local font stacks only (serif display, humanist sans body, mono annotations); no webfonts, no Inter/Roboto/Arial/system-ui/Space Grotesk.
   - Ruled ledger panels with hairline borders, numbered section headers, one 4px spacing scale, one type scale, one control height stack, and consistent component patterns (buttons, fields, switches, pills, alerts, tabs, dialogs, toasts, empty states) across every view. No gradients, glows, backdrop-blur, filler SaaS copy, decorative icons, or em dashes in user-facing copy. No fake controls or data: the Ctrl+K palette, alerts bell, and profile menu all read real state.
   - Light theme is cool paper, dark is the carbon copy; default follows the OS preference, toggle persists. Responsive 360px to large desktop with zero horizontal overflow, 44px coarse-pointer targets, computed AA contrast in both themes, visible focus, ARIA semantics, modal focus trap, double-submit guards, dirty-form preservation. Toasts are dismissible and use `role=status`/`role=alert`.
   - After UI changes, run an anti-slop review pass (silhouette test, first/second-order cliches, structural bloat, interaction polish; list the AI tells found, then fix them) and verify with real screenshots at desktop, tablet, and mobile widths.

## Verification

1. Run `python3 -m py_compile webpanel/__init__.py webpanel/auth.py webpanel/probe.py webpanel/ops.py webpanel/server.py`.
2. Run `python3 -m unittest discover -s tests -p "test_*.py" -v`.
3. Run `bash tests/test_manage.sh` to verify Caddy `@webpanel` routing and path non-overlap.
4. For frontend changes: `node --check webpanel/static/app.js` when Node is available, confirm zero em dashes in `webpanel/static/`, and screenshot login/dashboard plus one inner view at desktop (1440px), tablet (834px), and mobile (390px and 360px) in both themes; check for horizontal overflow and page errors.
