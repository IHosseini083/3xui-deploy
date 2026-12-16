"""Standalone HTTPS-proxied HTTP server for the 3xui-deploy Web Management Panel."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import ipaddress
import json
import mimetypes
import os
import posixpath
import signal
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import __version__ as WEBPANEL_VERSION
from . import auth, ops, probe

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
SESSION_COOKIE_NAME = "3xui_deploy_sid"
MAX_JSON_BODY_BYTES = 1024 * 1024  # 1 MiB (allows custom decoy HTML safely)

CSP_HEADER = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
    "object-src 'none'; worker-src 'none'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
MAX_HANDLER_THREADS = 32


@dataclass
class WebPanelConfig:
    install_dir: str
    backup_dir: str
    manage_script: str
    bind_host: str = "127.0.0.1"
    bind_port: int = 2059
    base_path: str = "/deploy/"
    allowed_domain: str = ""
    session_idle_minutes: int = 30
    session_max_hours: int = 12
    monitor_interval_seconds: int = 60
    proxy_port: int = 443

    @classmethod
    def from_install_dir(
        cls, install_dir: str, backup_dir: str = "/opt/3x-ui-backups"
    ) -> "WebPanelConfig":
        wp_conf = ops.read_kv_conf(
            os.path.join(install_dir, "webpanel", "webpanel.conf")
        )
        proxy_conf = ops.read_kv_conf(os.path.join(install_dir, "caddy", "proxy.conf"))

        bind_host = wp_conf.get("WEBPANEL_BIND", "127.0.0.1").strip() or "127.0.0.1"
        if bind_host not in ("127.0.0.1", "::1"):
            raise ValueError(f"Refusing non-loopback WebPanel bind host: {bind_host}")

        try:
            bind_port = int(wp_conf.get("WEBPANEL_PORT", "2059"))
        except ValueError:
            bind_port = 2059
        if not (1 <= bind_port <= 65535):
            raise ValueError(f"Invalid WEBPANEL_PORT: {bind_port}")

        base_path = wp_conf.get("WEBPANEL_PATH", "/deploy/").strip() or "/deploy/"
        if not base_path.startswith("/"):
            base_path = "/" + base_path
        if not base_path.endswith("/"):
            base_path += "/"
        # Fail closed on our own invariants (M11): the base path is the
        # route-isolation boundary and flows into the cookie Path.
        if base_path == "/" or not ops.validate_webpath_value(base_path.rstrip("/")):
            raise ValueError(f"Invalid WEBPANEL_PATH: {base_path!r}")

        allowed_domain = (
            (wp_conf.get("WEBPANEL_DOMAIN") or proxy_conf.get("PROXY_DOMAIN") or "")
            .strip()
            .lower()
        )
        if allowed_domain and not ops.validate_domain_name(allowed_domain):
            raise ValueError(f"Invalid WEBPANEL_DOMAIN: {allowed_domain!r}")
        try:
            proxy_port = int(proxy_conf.get("PROXY_PORT", "443"))
        except ValueError:
            proxy_port = 443
        if not (1 <= proxy_port <= 65535):
            proxy_port = 443
        try:
            idle_min = int(wp_conf.get("WEBPANEL_SESSION_IDLE", "30"))
        except ValueError:
            idle_min = 30

        manage_script = os.path.join(install_dir, "webpanel", "manage.sh")
        if not os.path.isfile(manage_script):
            repo_manage = os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "manage.sh"
            )
            if os.path.isfile(repo_manage):
                manage_script = repo_manage

        return cls(
            install_dir=install_dir,
            backup_dir=backup_dir,
            manage_script=manage_script,
            bind_host=bind_host,
            bind_port=bind_port,
            base_path=base_path,
            allowed_domain=allowed_domain,
            session_idle_minutes=max(5, min(1440, idle_min)),
            proxy_port=proxy_port,
        )


def _extract_hostname(host_header: str) -> str:
    h = (host_header or "").strip().lower()
    if not h:
        return ""
    if h.startswith("["):
        end = h.find("]")
        return h[1:end] if end != -1 else ""
    if ":" in h:
        return h.split(":", 1)[0]
    return h


def _is_loopback_peer(addr: str) -> bool:
    try:
        return ipaddress.ip_address(addr).is_loopback
    except ValueError:
        return False


class DeployHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._handler_semaphore.acquire(blocking=False):
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: 39\r\nConnection: close\r\n\r\n"
                    b'{"error":"Server busy; retry shortly."}'
                )
            except OSError:
                pass
            finally:
                try:
                    request.close()
                except OSError:
                    pass
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._handler_semaphore.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._handler_semaphore.release()

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        config: WebPanelConfig,
        auth_store: auth.AuthStore,
        deploy_ops: ops.DeployOps,
    ) -> None:
        self.config = config
        self.auth_store = auth_store
        self.deploy_ops = deploy_ops
        self._handler_semaphore = threading.BoundedSemaphore(MAX_HANDLER_THREADS)
        # Queued jobs re-validate their actor session before running (M3).
        deploy_ops.session_validator = (
            lambda token_hash: auth_store.validate_session_hash(token_hash) is not None
        )
        self._cfg_lock = threading.Lock()
        self._wp_conf_mtime = self._read_wp_mtime(deploy_ops.webpanel_conf_path)
        super().__init__(server_address, handler_cls)

    @staticmethod
    def _read_wp_mtime(path: str) -> float:
        try:
            return os.path.getmtime(path)
        except OSError:
            return 0.0

    def sync_runtime_config(self) -> None:
        """Reload allowed_domain/base_path if webpanel.conf changed on disk.

        Invalid values are refused (old config kept); a domain/base-path
        change revokes all sessions so cookies cannot outlive the route
        they were issued for (M11).
        """
        wp_path = self.deploy_ops.webpanel_conf_path
        cur_mtime = self._read_wp_mtime(wp_path)
        if cur_mtime <= 0 or cur_mtime == self._wp_conf_mtime:
            return
        with self._cfg_lock:
            cur_mtime = self._read_wp_mtime(wp_path)
            if cur_mtime <= 0 or cur_mtime == self._wp_conf_mtime:
                return
            wp_conf = ops.read_kv_conf(wp_path)
            changed_route = False
            new_dom = wp_conf.get("WEBPANEL_DOMAIN", "").strip().lower()
            if new_dom and ops.validate_domain_name(new_dom):
                if new_dom != self.config.allowed_domain:
                    self.config.allowed_domain = new_dom
                    changed_route = True
            new_bp_raw = wp_conf.get("WEBPANEL_PATH", "").strip()
            if new_bp_raw:
                new_bp = ops.normalize_webpath(new_bp_raw)
                if new_bp != "/" and ops.validate_webpath_value(new_bp.rstrip("/")):
                    if new_bp != self.config.base_path:
                        self.config.base_path = new_bp
                        changed_route = True
            try:
                idle = int(wp_conf.get("WEBPANEL_SESSION_IDLE", str(self.config.session_idle_minutes)))
                self.config.session_idle_minutes = self.auth_store.set_idle_minutes(idle)
            except ValueError:
                pass
            self._wp_conf_mtime = cur_mtime
            if changed_route:
                self.auth_store.revoke_all_sessions("route_config_changed")


class DeployRequestHandler(BaseHTTPRequestHandler):
    server_version = "3xui-deploy-web"
    sys_version = ""
    # Socket timeout: a trickling client cannot pin a handler thread (H4).
    timeout = 30
    _response_started = False

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress default stderr HTTP request logs with unvalidated tokens/headers.
        return

    @property
    def cfg(self) -> WebPanelConfig:
        return self.server.config  # type: ignore[attr-defined]

    @property
    def auth_store(self) -> auth.AuthStore:
        return self.server.auth_store  # type: ignore[attr-defined]

    @property
    def deploy_ops(self) -> ops.DeployOps:
        return self.server.deploy_ops  # type: ignore[attr-defined]

    def _effective_client_ip(self) -> str:
        peer = self.client_address[0] if self.client_address else ""
        if _is_loopback_peer(peer):
            xfwd = (
                self.headers.get("X-Real-IP")
                or self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            )
            if xfwd:
                candidate = xfwd.strip()
                try:
                    # Only accept a syntactically valid IP as the rate-limit
                    # / audit key; garbage falls back to the peer address.
                    return str(ipaddress.ip_address(candidate))
                except ValueError:
                    pass
        return peer or "127.0.0.1"

    def _check_allowed_domain(self) -> bool:
        self.server.sync_runtime_config()  # type: ignore[attr-defined]
        expected = self.cfg.allowed_domain.strip().lower()
        if not expected:
            return False
        peer = self.client_address[0] if self.client_address else ""
        raw_host = ""
        if _is_loopback_peer(peer) and self.headers.get("X-Forwarded-Host"):
            raw_host = self.headers.get("X-Forwarded-Host", "")
        else:
            raw_host = self.headers.get("Host", "")
        host = _extract_hostname(raw_host)
        if not host:
            return False
        return host == expected

    def _check_origin_header(self, require: bool = False) -> bool:
        """Strict Origin check: scheme+host+port must match exactly (M6).

        When Origin is present it must be ``https://<allowed_domain>``
        (with the configured proxy port). Login requires Origin/Referer
        because it has no CSRF token; other mutations additionally require
        the CSRF header, so an absent Origin there is tolerated for
        non-browser API clients.
        """
        origin = self.headers.get("Origin")
        is_referer = False
        if not origin and require:
            origin = self.headers.get("Referer")
            is_referer = bool(origin)
        if not origin:
            return not require
        try:
            parsed = urllib.parse.urlsplit(origin)
            port = parsed.port
        except ValueError:
            return False
        if parsed.username or parsed.password:
            return False
        if not is_referer and parsed.path not in ("", "/"):
            return False
        if (parsed.scheme or "").lower() != "https":
            return False
        if (parsed.hostname or "").lower() != self.cfg.allowed_domain.strip().lower():
            return False
        effective_port = port if port is not None else 443
        return effective_port in (443, self.cfg.proxy_port)

    def _normalized_route(self) -> str | None:
        """Route under the configured base path, or None if outside it.

        The prefix is enforced here, not only by Caddy's routing, so a
        bare /api/... request reaching this loopback server directly is
        not served (M11). The generated Caddyfile strips the prefix and
        sets ``X-Forwarded-Prefix: <base>``; that exact header from the
        loopback peer is the one accepted bare-path form, preserving the
        existing Caddy contract.
        """
        raw_path = urllib.parse.urlsplit(self.path).path or "/"
        base = self.cfg.base_path.rstrip("/")
        if not base:
            return None
        if raw_path == base:
            return "/"
        if raw_path.startswith(base + "/"):
            return raw_path[len(base) :] or "/"
        peer = self.client_address[0] if self.client_address else ""
        forwarded_prefix = (self.headers.get("X-Forwarded-Prefix") or "").strip().rstrip("/")
        if _is_loopback_peer(peer) and forwarded_prefix == base:
            return raw_path
        return None

    def _query_params(self) -> dict[str, str]:
        qs = urllib.parse.parse_qs(
            urllib.parse.urlsplit(self.path).query, keep_blank_values=False
        )
        return {k: v[0] for k, v in qs.items() if v}

    def _get_cookie_token(self) -> str | None:
        raw_cookie = self.headers.get("Cookie")
        if not raw_cookie:
            return None
        jar = cookies.SimpleCookie()
        try:
            jar.load(raw_cookie)
        except cookies.CookieError:
            return None
        morsel = jar.get(SESSION_COOKIE_NAME)
        return morsel.value if morsel else None

    def _format_session_cookie(self, token: str, max_age: int | None = None) -> str:
        path_attr = (
            self.cfg.base_path
            if self.cfg.base_path.endswith("/")
            else self.cfg.base_path + "/"
        )
        parts = [
            f"{SESSION_COOKIE_NAME}={token}",
            f"Path={path_attr}",
            "HttpOnly",
            "Secure",
            "SameSite=Strict",
        ]
        if max_age is not None:
            parts.append(f"Max-Age={max(0, int(max_age))}")
        return "; ".join(parts)

    def _send_common_headers(
        self,
        extra_headers: list[tuple[str, str]] | None = None,
        cache_control: str = "no-store",
    ) -> None:
        self.send_header("Content-Security-Policy", CSP_HEADER)
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        self.send_header("Cache-Control", cache_control)
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        self._response_started = True
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_common_headers(extra_headers)
        self.end_headers()
        self.wfile.write(body)

    def _send_op_result(self, res: dict[str, Any]) -> None:
        status = res.get("status")
        if res.get("accepted"):
            self._send_json(202, res)
        elif isinstance(status, int) and status in (400, 409, 422, 429, 503):
            self._send_json(status, res)
        elif res.get("ok"):
            self._send_json(200, res)
        else:
            self._send_json(400, res)

    def _send_body_error(self, err: str) -> None:
        if err.startswith("Unsupported Content-Type"):
            status = 415
        elif "too large" in err.lower():
            status = 413
        else:
            status = 400
        self._send_json(status, {"error": err})

    def _send_text_error(self, status: int, message: str) -> None:
        self._response_started = True
        body = message.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_common_headers()
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> tuple[bool, dict[str, Any], str]:
        if self.headers.get("Transfer-Encoding"):
            return False, {}, "Unsupported Transfer-Encoding."
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return False, {}, "Invalid Content-Length header."
        if length < 0 or length > MAX_JSON_BODY_BYTES:
            return False, {}, "Request body too large."
        if length == 0:
            return True, {}, ""
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            return False, {}, "Unsupported Content-Type; expected application/json."
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return False, {}, "Malformed JSON body."
        if not isinstance(data, dict):
            return False, {}, "JSON body must be an object."
        return True, data, ""

    _BOOL_FIELDS = (
        "async", "force", "force_compat", "enable", "json_enable", "encrypt",
        "enabled", "randomize_path", "use_panel_cert", "use_sub_cert",
    )

    def _validate_bool_fields(self, body: dict[str, Any]) -> bool:
        """Reject truthy-string coercion like {"async": "false"} (L5)."""
        for field in self._BOOL_FIELDS:
            if field in body and not isinstance(body[field], bool):
                self._send_json(400, {"error": f"Field '{field}' must be a boolean."})
                return False
        return True

    def _require_auth(
        self, require_csrf: bool = False
    ) -> tuple[dict[str, Any] | None, str | None]:
        token = self._get_cookie_token()
        session = self.auth_store.validate_session(token, touch=True)
        if not session:
            self._send_json(401, {"error": "Authentication required."})
            return None, None
        if require_csrf:
            if not self._check_origin_header():
                self._send_json(403, {"error": "Origin header mismatch."})
                return None, None
            csrf_hdr = self.headers.get("X-CSRF-Token")
            if not self.auth_store.verify_csrf(session, csrf_hdr):
                self._send_json(403, {"error": "Invalid or missing CSRF token."})
                return None, None
        if token:
            self._actor_ctx_token = ops.set_actor_context(
                hashlib.sha256(token.encode("utf-8")).hexdigest()
            )
        return session, token

    def _serve_static(self, rel_path: str, is_asset: bool = False) -> None:
        clean = posixpath.normpath("/" + rel_path).lstrip("/")
        if not clean or clean == ".":
            clean = "index.html"
        if ".." in clean.split("/") or clean.startswith("/"):
            self._send_text_error(404, "Not found")
            return
        static_root = os.path.realpath(STATIC_DIR)
        candidate = os.path.realpath(os.path.join(static_root, clean))
        if not candidate.startswith(static_root + os.sep) and candidate != static_root:
            self._send_text_error(403, "Forbidden")
            return
        if not os.path.isfile(candidate):
            self._send_text_error(404, "Not found")
            return

        ctype, _ = mimetypes.guess_type(candidate)
        if candidate.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif candidate.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        elif candidate.endswith(".html"):
            ctype = "text/html; charset=utf-8"
        elif not ctype:
            ctype = "application/octet-stream"

        with open(candidate, "rb") as fh:
            data = fh.read()

        etag = '"' + hashlib.sha256(data).hexdigest()[:16] + '"'
        cache_ctrl = "private, no-cache" if is_asset else "no-store"
        self._response_started = True
        if is_asset and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self._send_common_headers(cache_control=cache_ctrl)
            self.end_headers()
            return

        extra: list[tuple[str, str]] = [("ETag", etag)]
        accept_enc = self.headers.get("Accept-Encoding", "").lower()
        if "gzip" in accept_enc and len(data) > 512:
            data = gzip.compress(data, compresslevel=6)
            extra.append(("Content-Encoding", "gzip"))
            extra.append(("Vary", "Accept-Encoding"))

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self._send_common_headers(extra, cache_control=cache_ctrl)
        self.end_headers()
        self.wfile.write(data)

    def _stream_job_sse(self, job_id: str, actor: str, token: str | None) -> None:
        snap = self.deploy_ops.get_job(job_id, since=0, actor=actor)
        if not snap:
            self._send_json(404, {"error": "Job not found."})
            return

        self._response_started = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self._send_common_headers(cache_control="no-store")
        self.close_connection = True
        self.end_headers()

        def _write_event(ev_name: str, payload: dict[str, Any]) -> None:
            chunk = f"event: {ev_name}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()
            self.wfile.write(chunk)
            self.wfile.flush()

        try:
            _write_event("state", snap)
            cursor = int(snap.get("next_index", 0))
            if snap.get("status") in ("succeeded", "failed"):
                _write_event("done", snap)
                return

            deadline = time.monotonic() + 900  # cap stream lifetime (M4)
            while time.monotonic() < deadline:
                # Re-validate the session every cycle: a revoked/expired
                # session must stop receiving job output (M4). An open SSE
                # stream is operator activity, so idle expiry is refreshed.
                if not self.auth_store.validate_session(token, touch=True):
                    break
                upd = self.deploy_ops.wait_for_job_update(
                    job_id, cursor, timeout=10.0, actor=actor
                )
                if not upd:
                    break
                next_idx = int(upd.get("next_index", cursor))
                if next_idx > cursor or upd.get("status") in ("succeeded", "failed"):
                    _write_event("update", upd)
                    cursor = next_idx
                    if upd.get("status") in ("succeeded", "failed"):
                        _write_event("done", upd)
                        break
                else:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    # -- dispatch with structured errors (M10) ---------------------------
    def _dispatch(self, handler: Any) -> None:
        self._response_started = False
        self._actor_ctx_token = None
        # Do not keep a handler-bound keep-alive connection alive for an
        # unbounded number of requests; bounded threads must be reusable.
        self.close_connection = True
        try:
            handler()
        except ops.JobQueueFull as exc:
            if not self._response_started:
                self._send_json(
                    429,
                    {"error": auth.sanitize_log_text(str(exc))},
                    [("Retry-After", "30")],
                )
        except ops.OpBusy as exc:
            if not self._response_started:
                self._send_json(
                    503,
                    {"error": auth.sanitize_log_text(str(exc))},
                    [("Retry-After", "10")],
                )
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, ValueError):
                if not self._response_started:
                    self._send_json(400, {"error": "Invalid request."})
                return
            try:
                self.auth_store.audit_log(
                    "internal_error", "system", self._effective_client_ip(), str(exc)
                )
            except Exception:  # noqa: BLE001
                pass
            if not self._response_started:
                try:
                    self._send_json(500, {"error": "Internal error."})
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
            else:
                self.close_connection = True
        finally:
            token = getattr(self, "_actor_ctx_token", None)
            if token is not None:
                ops.clear_actor_context(token)
                self._actor_ctx_token = None

    def do_GET(self) -> None:
        self._dispatch(self._handle_get)

    def do_POST(self) -> None:
        self._dispatch(self._handle_post)

    def do_PUT(self) -> None:
        self._dispatch(self._handle_put)

    def _method_not_allowed(self) -> None:
        self._response_started = False
        self._send_json(405, {"error": "Method not allowed."})

    def do_HEAD(self) -> None:
        self._response_started = True
        body = b'{"error":"Method not allowed."}'
        self.send_response(405)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_common_headers()
        self.end_headers()

    do_OPTIONS = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_PATCH = _method_not_allowed

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """Structured JSON errors instead of default HTML pages (M10/L1)."""
        if getattr(self, "_response_started", False):
            self.close_connection = True
            return
        try:
            self._send_json(int(code), {"error": message or "Request error."})
        except (BrokenPipeError, ConnectionResetError, OSError, AttributeError):
            self.close_connection = True

    def _handle_get(self) -> None:
        if not self._check_allowed_domain():
            self._send_text_error(403, "Forbidden: domain mismatch")
            return

        raw_path = urllib.parse.urlsplit(self.path).path or "/"
        base = self.cfg.base_path.rstrip("/")
        if base and raw_path == base:
            self._response_started = True
            self.send_response(308)
            self.send_header("Location", base + "/")
            self.send_header("Content-Length", "0")
            self._send_common_headers()
            self.end_headers()
            return

        route = self._normalized_route()
        if route is None:
            self._send_json(404, {"error": "Endpoint not found."})
            return
        if route in ("/", "/index.html"):
            self._serve_static("index.html", is_asset=False)
            return
        if route.startswith("/assets/"):
            self._serve_static(route[len("/assets/") :], is_asset=True)
            return

        if route == "/api/auth/status":
            tok = self._get_cookie_token()
            sess = self.auth_store.validate_session(tok, touch=False)
            if not sess:
                self._send_json(
                    200,
                    {
                        "authenticated": False,
                        "configured": self.auth_store.has_users(),
                        "domain": self.cfg.allowed_domain,
                        "base_path": self.cfg.base_path,
                        "version": WEBPANEL_VERSION,
                    },
                )
                return
            self._send_json(
                200,
                {
                    "authenticated": True,
                    "username": sess["username"],
                    "csrf_token": sess["csrf_token"],
                    "domain": self.cfg.allowed_domain,
                    "base_path": self.cfg.base_path,
                    "version": WEBPANEL_VERSION,
                },
            )
            return

        if route == "/api/version":
            sess, _ = self._require_auth(require_csrf=False)
            if not sess:
                return
            params = self._query_params()
            check_remote = params.get("check", "").lower() in ("1", "true")
            self._send_json(200, self.deploy_ops.get_version_info(check_remote=check_remote))
            return

        if route == "/api/auth/sessions":
            sess, tok = self._require_auth(require_csrf=False)
            if not sess:
                return
            self._send_json(200, {"sessions": self.auth_store.list_sessions(tok, username=sess["username"])})
            return

        if route == "/api/overview":
            sess, _ = self._require_auth(require_csrf=False)
            if not sess:
                return
            self._send_json(200, self.deploy_ops.get_overview())
            return

        if route == "/api/health":
            sess, _ = self._require_auth(require_csrf=False)
            if not sess:
                return
            self._send_json(200, self.deploy_ops.get_health_diagnostics())
            return

        if route == "/api/xray":
            sess, _ = self._require_auth(require_csrf=False)
            if not sess:
                return
            self._send_json(200, self.deploy_ops.get_xray_status())
            return

        if route == "/api/compat":
            sess, _ = self._require_auth(require_csrf=False)
            if not sess:
                return
            self._send_json(200, self.deploy_ops.get_compatibility())
            return

        if route == "/api/certs":
            sess, _ = self._require_auth(require_csrf=False)
            if not sess:
                return
            self._send_json(200, self.deploy_ops.list_certificates())
            return

        if route == "/api/network":
            sess, _ = self._require_auth(require_csrf=False)
            if not sess:
                return
            self._send_json(200, self.deploy_ops.get_network_config())
            return

        if route == "/api/network/firewall":
            sess, _ = self._require_auth(require_csrf=False)
            if not sess:
                return
            self._send_json(200, self.deploy_ops.get_firewall_status())
            return

        if route == "/api/probe":
            sess, _ = self._require_auth(require_csrf=False)
            if not sess:
                return
            self._send_json(200, self.deploy_ops.get_probe_bundle())
            return

        if route == "/api/decoy":
            sess, _ = self._require_auth(require_csrf=False)
            if not sess:
                return
            self._send_json(200, self.deploy_ops.get_decoy_config())
            return

        if route == "/api/inbounds":
            sess, _ = self._require_auth(require_csrf=False)
            if not sess:
                return
            self._send_json(200, self.deploy_ops.get_inbounds())
            return

        if route == "/api/backups":
            sess, _ = self._require_auth(require_csrf=False)
            if not sess:
                return
            self._send_json(
                200,
                {
                    "backups": self.deploy_ops.list_backups(),
                    "cron": self.deploy_ops.get_backup_cron(),
                },
            )
            return

        if route == "/api/backups/cron":
            sess, _ = self._require_auth(require_csrf=False)
            if not sess:
                return
            self._send_json(200, self.deploy_ops.get_backup_cron())
            return

        if route == "/api/logs":
            sess, _ = self._require_auth(require_csrf=False)
            if not sess:
                return
            params = self._query_params()
            source = params.get("source", "deploy")
            try:
                lines = int(params.get("lines", "150"))
            except ValueError:
                lines = 150
            level = params.get("level", "ALL")
            query = params.get("query", "")
            self._send_json(200, self.deploy_ops.get_logs(source, lines, level, query))
            return

        if route == "/api/jobs":
            sess, _ = self._require_auth(require_csrf=False)
            if not sess:
                return
            params = self._query_params()
            try:
                limit = int(params.get("limit", "50"))
            except ValueError:
                limit = 50
            self._send_json(200, {"jobs": self.deploy_ops.list_jobs(limit, actor=sess["username"])})
            return

        if route.startswith("/api/jobs/"):
            sess, _ = self._require_auth(require_csrf=False)
            if not sess:
                return
            rest = route[len("/api/jobs/") :]
            if rest.endswith("/stream"):
                job_id = rest[: -len("/stream")].strip("/")
                self._stream_job_sse(job_id, sess["username"], self._get_cookie_token())
                return
            job_id = rest.strip("/")
            params = self._query_params()
            try:
                since = int(params.get("since", "0"))
            except ValueError:
                since = 0
            job = self.deploy_ops.get_job(job_id, since=since, actor=sess["username"])
            if not job:
                self._send_json(404, {"error": "Job not found."})
                return
            self._send_json(200, job)
            return

        self._send_json(404, {"error": "Endpoint not found."})

    def _handle_post(self) -> None:
        if not self._check_allowed_domain():
            self._send_text_error(403, "Forbidden: domain mismatch")
            return

        route = self._normalized_route()
        if route is None:
            self._send_json(404, {"error": "Endpoint not found."})
            return
        client_ip = self._effective_client_ip()
        user_agent = self.headers.get("User-Agent", "")

        if route == "/api/auth/login":
            if not self._check_origin_header(require=True):
                self._send_json(403, {"error": "Origin header mismatch."})
                return
            ok_b, body, err_b = self._read_json_body()
            if not ok_b:
                self._send_body_error(err_b)
                return
            raw_user = body.get("username", "")
            raw_pass = body.get("password", "")
            if not isinstance(raw_user, str) or not isinstance(raw_pass, str):
                self._send_json(400, {"error": "Username and password must be strings."})
                return
            username = raw_user.strip()
            password = raw_pass
            ok_a, res = self.auth_store.authenticate(
                username, password, client_ip, user_agent
            )
            if not ok_a:
                extra = []
                if "retry_after" in res:
                    extra.append(("Retry-After", str(res["retry_after"])))
                self._send_json(
                    int(res.get("status", 401)),
                    {"error": res.get("error", "Login failed.")},
                    extra,
                )
                return
            cookie_hdr = self._format_session_cookie(res["session_token"])
            self._send_json(
                200,
                {
                    "authenticated": True,
                    "username": res["username"],
                    "csrf_token": res["csrf_token"],
                    "expires_in": res["expires_in"],
                },
                [("Set-Cookie", cookie_hdr)],
            )
            return

        sess, tok = self._require_auth(require_csrf=True)
        if not sess or not tok:
            return
        actor = sess["username"]

        ok_b, body, err_b = self._read_json_body()
        if not ok_b:
            self._send_body_error(err_b)
            return
        if not self._validate_bool_fields(body):
            return

        if route == "/api/auth/logout":
            self.auth_store.logout(tok, client_ip)
            expired_cookie = self._format_session_cookie("deleted", max_age=0)
            self._send_json(200, {"ok": True}, [("Set-Cookie", expired_cookie)])
            return

        if route == "/api/auth/sessions/revoke-others":
            cnt = self.auth_store.revoke_other_sessions(tok, actor, client_ip)
            self._send_json(200, {"ok": True, "revoked": cnt})
            return

        async_mode = body.get("async", False) is True

        if route == "/api/auth/change-password":
            cur_pw = str(body.get("current_password", ""))
            new_pw = str(body.get("new_password", ""))
            ok_cp, msg_cp, rotated = self.auth_store.change_password(
                actor, cur_pw, new_pw, tok, client_ip, user_agent
            )
            if not ok_cp or not rotated:
                self._send_json(400, {"error": msg_cp})
                return
            cookie_hdr = self._format_session_cookie(rotated["session_token"])
            self._send_json(
                200,
                {"ok": True, "message": msg_cp, "csrf_token": rotated["csrf_token"]},
                [("Set-Cookie", cookie_hdr)],
            )
            return

        if route == "/api/compat/test":
            tag = str(body.get("tag", "")).strip()
            self.auth_store.audit_log("compat_test", actor, client_ip, f"tag={tag}")
            res = self.deploy_ops.run_compat_test(tag, async_mode=async_mode, actor=actor)
            self._send_op_result(res)
            return

        if route == "/api/lifecycle":
            action = str(body.get("action", "")).strip()
            self.auth_store.audit_log("lifecycle", actor, client_ip, f"action={action}")
            res = self.deploy_ops.run_lifecycle(action, async_mode=async_mode, actor=actor)
            self._send_op_result(res)
            return

        if route == "/api/deploy":
            db_type = str(body.get("db_type", "sqlite")).strip().lower()
            pg_user = str(body.get("pg_user", "xui")).strip()
            self.auth_store.audit_log("deploy_stack", actor, client_ip, f"db={db_type}")
            res = self.deploy_ops.run_deploy(
                db_type=db_type, pg_user=pg_user, async_mode=async_mode, actor=actor
            )
            self._send_op_result(res)
            return

        if route == "/api/self-update":
            target = str(body.get("target", "")).strip()
            force = bool(body.get("force", False))
            self.auth_store.audit_log("self_update", actor, client_ip, f"target={target or 'latest'} force={force}")
            res = self.deploy_ops.run_self_update(target=target, force=force, async_mode=async_mode, actor=actor)
            self._send_op_result(res)
            return

        if route == "/api/update":
            tag = body.get("tag")
            force_compat = bool(body.get("force_compat", False))
            self.auth_store.audit_log(
                "xui_update",
                actor,
                client_ip,
                f"tag={tag or 'latest'} force={force_compat}",
            )
            res = self.deploy_ops.run_update(
                str(tag) if tag else None,
                force_compat=force_compat,
                async_mode=async_mode,
                actor=actor,
            )
            self._send_op_result(res)
            return

        if route == "/api/rollback":
            self.auth_store.audit_log("xui_rollback", actor, client_ip, "")
            res = self.deploy_ops.run_rollback(async_mode=async_mode, actor=actor)
            self._send_op_result(res)
            return

        if route == "/api/certs/issue":
            domain = str(body.get("domain", "")).strip()
            email = str(body.get("email", "")).strip()
            apply_mode = str(body.get("apply_mode", "none")).strip()
            self.auth_store.audit_log("cert_issue", actor, client_ip, f"domain={domain} apply={apply_mode}")
            res = self.deploy_ops.issue_certificate(
                domain, email=email, apply_mode=apply_mode, async_mode=async_mode, actor=actor
            )
            self._send_op_result(res)
            return

        if route == "/api/certs/self-signed":
            host = str(body.get("host", "")).strip()
            try:
                days = int(body.get("days", 3650))
            except (TypeError, ValueError):
                self._send_json(400, {"error": "Invalid days value."})
                return
            apply_mode = str(body.get("apply_mode", "none")).strip()
            self.auth_store.audit_log("cert_self_signed", actor, client_ip, f"host={host} days={days}")
            res = self.deploy_ops.generate_self_signed_cert(
                host, days=days, apply_mode=apply_mode, async_mode=async_mode, actor=actor
            )
            self._send_op_result(res)
            return

        if route == "/api/certs/renew":
            domain = str(body.get("domain", "")).strip()
            force = bool(body.get("force", False))
            self.auth_store.audit_log("cert_renew", actor, client_ip, f"domain={domain or 'all'} force={force}")
            res = self.deploy_ops.renew_certificates(
                domain=domain, force=force, async_mode=async_mode, actor=actor
            )
            self._send_op_result(res)
            return

        if route == "/api/certs/revoke":
            domain = str(body.get("domain", "")).strip()
            reason = str(body.get("reason", "unspecified")).strip()
            self.auth_store.audit_log("cert_revoke", actor, client_ip, f"domain={domain} reason={reason}")
            res = self.deploy_ops.revoke_certificate(
                domain=domain, reason=reason, async_mode=async_mode, actor=actor
            )
            self._send_op_result(res)
            return

        if route == "/api/certs/apply":
            domain = str(body.get("domain", "")).strip()
            target = str(body.get("target", "caddy")).strip()
            self.auth_store.audit_log("cert_apply", actor, client_ip, f"domain={domain} target={target}")
            res = self.deploy_ops.apply_certificate(
                domain=domain, target=target, async_mode=async_mode, actor=actor
            )
            self._send_op_result(res)
            return

        if route == "/api/network/proxy/disable":
            self.auth_store.audit_log("proxy_disable", actor, client_ip, "")
            res = self.deploy_ops.disable_proxy(async_mode=async_mode, actor=actor)
            self._send_op_result(res)
            return

        if route == "/api/network/panel/reset-2fa":
            self.auth_store.audit_log("panel_reset_2fa", actor, client_ip, "")
            res = self.deploy_ops.reset_panel_2fa(async_mode=async_mode, actor=actor)
            self._send_op_result(res)
            return

        if route == "/api/network/panel/credentials":
            uname = str(body.get("username", "")).strip()
            pw = str(body.get("password", ""))
            self.auth_store.audit_log("panel_reset_credentials", actor, client_ip, f"username={uname}")
            res = self.deploy_ops.reset_panel_credentials(
                uname, pw, async_mode=async_mode, actor=actor
            )
            self._send_op_result(res)
            return

        if route == "/api/network/dns-check":
            domain = str(body.get("domain", "")).strip()
            res = self.deploy_ops.check_domain_dns(domain)
            self._send_json(200 if res.get("ok") else 400, res)
            return

        if route == "/api/network/bbr":
            self.auth_store.audit_log("bbr_tuning", actor, client_ip, "")
            res = self.deploy_ops.apply_bbr_tuning(async_mode=async_mode, actor=actor)
            self._send_op_result(res)
            return

        if route == "/api/network/firewall":
            action = str(body.get("action", "")).strip()
            port = body.get("port")
            proto = str(body.get("proto", "tcp")).strip()
            self.auth_store.audit_log("firewall_action", actor, client_ip, f"action={action} port={port} proto={proto}")
            res = self.deploy_ops.run_firewall_action(
                action, port=port, proto=proto, async_mode=async_mode, actor=actor
            )
            self._send_op_result(res)
            return

        if route == "/api/audit":
            self.auth_store.audit_log("security_audit", actor, client_ip, "")
            res = self.deploy_ops.run_security_audit(async_mode=async_mode, actor=actor)
            if async_mode:
                self._send_op_result(res)
            else:
                self._send_json(200, res)
            return

        if route == "/api/backups":
            self.auth_store.audit_log("backup_create", actor, client_ip, "")
            res = self.deploy_ops.create_backup(async_mode=async_mode, actor=actor)
            self._send_op_result(res)
            return

        if route == "/api/backups/restore":
            name = str(body.get("name", "")).strip()
            self.auth_store.audit_log("backup_restore", actor, client_ip, f"name={name}")
            res = self.deploy_ops.restore_backup(name, async_mode=async_mode, actor=actor)
            self._send_op_result(res)
            return

        if route == "/api/backups/prune":
            try:
                keep = int(body.get("keep", 7))
            except (TypeError, ValueError):
                self._send_json(400, {"error": "Invalid keep count."})
                return
            self.auth_store.audit_log("backup_prune", actor, client_ip, f"keep={keep}")
            res = self.deploy_ops.prune_backups(keep)
            self._send_json(200 if res["ok"] else 400, res)
            return

        if route == "/api/probe/check":
            target_url = str(body.get("url", "")).strip()
            if target_url:
                norm = probe.normalize_redirect_url(target_url)
                res = probe.check_target_reachability(norm)
                self._send_json(200, {"url": norm, "probe": res})
                return
            self.auth_store.audit_log("probe_health_check", actor, client_ip, "")
            self._send_json(
                200,
                self.deploy_ops.check_and_update_probe_state(sync_caddy_on_change=True),
            )
            return

        if route == "/api/probe/simulate":
            cfg = probe.load_probe_conf(self.deploy_ops.probe_conf_path)
            state = probe.load_probe_state(self.deploy_ops.probe_state_path)
            prot = self.deploy_ops.get_protected_paths()
            sim = probe.simulate_request(
                cfg=cfg,
                state=state,
                protected_paths=prot,
                method=str(body.get("method", "GET")),
                path=str(body.get("path", "/")),
                user_agent=str(body.get("user_agent", "Mozilla/5.0")),
                client_ip=str(body.get("client_ip", "198.51.100.25")),
            )
            self._send_json(200, sim)
            return

        if route == "/api/geo-update":
            scope = str(body.get("scope", "std")).strip()
            self.auth_store.audit_log("geo_update", actor, client_ip, f"scope={scope}")
            res = self.deploy_ops.run_geo_update(scope, async_mode=async_mode, actor=actor)
            self._send_op_result(res)
            return

        self._send_json(404, {"error": "Endpoint not found."})

    def _handle_put(self) -> None:
        if not self._check_allowed_domain():
            self._send_text_error(403, "Forbidden: domain mismatch")
            return
        sess, _ = self._require_auth(require_csrf=True)
        if not sess:
            return
        actor = sess["username"]
        client_ip = self._effective_client_ip()
        route = self._normalized_route()
        if route is None:
            self._send_json(404, {"error": "Endpoint not found."})
            return

        ok_b, body, err_b = self._read_json_body()
        if not ok_b:
            self._send_body_error(err_b)
            return

        if not self._validate_bool_fields(body):
            return
        async_mode = body.get("async", False) is True

        if route == "/api/probe":
            self.auth_store.audit_log(
                "probe_config_update",
                actor,
                client_ip,
                f"enabled={body.get('PROBE_REDIRECT_ENABLED')}",
            )
            ok_u, res = self.deploy_ops.update_probe_config(body)
            self._send_json(200 if ok_u else 400, res)
            return

        if route == "/api/decoy":
            self.auth_store.audit_log(
                "decoy_config_update", actor, client_ip, f"theme={body.get('theme')}"
            )
            ok_d, res = self.deploy_ops.update_decoy_config(body)
            self._send_json(200 if ok_d else 400, res)
            return

        if route == "/api/network/proxy":
            self.auth_store.audit_log(
                "proxy_config_update",
                actor,
                client_ip,
                f"domain={body.get('domain')} port={body.get('port')} sub_mode={body.get('sub_mode')}",
            )
            res = self.deploy_ops.update_proxy_config(body, async_mode=async_mode, actor=actor)
            if not async_mode and res.get("ok"):
                self.server.sync_runtime_config()  # type: ignore[attr-defined]
            self._send_op_result(res)
            return

        if route == "/api/network/panel":
            self.auth_store.audit_log("panel_settings_update", actor, client_ip, "")
            res = self.deploy_ops.update_panel_settings(body, async_mode=async_mode, actor=actor)
            self._send_op_result(res)
            return

        if route == "/api/network/subscription":
            self.auth_store.audit_log(
                "sub_settings_update", actor, client_ip, f"enable={body.get('enable')}"
            )
            res = self.deploy_ops.update_subscription_settings(body, async_mode=async_mode, actor=actor)
            self._send_op_result(res)
            return

        if route == "/api/backups/cron":
            enabled = bool(body.get("enabled", False))
            try:
                hour = int(body.get("hour", 3))
                keep = int(body.get("keep", 7))
            except (TypeError, ValueError):
                self._send_json(400, {"error": "Invalid hour or retention count."})
                return
            self.auth_store.audit_log(
                "backup_cron_update", actor, client_ip, f"enabled={enabled} hour={hour} keep={keep}"
            )
            res = self.deploy_ops.update_backup_cron(enabled, hour=hour, keep=keep)
            self._send_json(200 if res.get("ok") else 400, res)
            return

        if route == "/api/webpanel/settings":
            try:
                idle_min = int(body.get("idle_minutes", 30))
            except (TypeError, ValueError):
                self._send_json(400, {"error": "Invalid idle timeout minutes."})
                return
            self.auth_store.audit_log("webpanel_settings_update", actor, client_ip, f"idle={idle_min}")
            res = self.deploy_ops.update_webpanel_settings(idle_min)
            if res.get("ok"):
                self.cfg.session_idle_minutes = self.auth_store.set_idle_minutes(idle_min)
            self._send_json(200 if res.get("ok") else 400, res)
            return

        self._send_json(404, {"error": "Endpoint not found."})


def start_probe_monitor(
    stop_event: threading.Event,
    deploy_ops: ops.DeployOps,
    auth_store: auth.AuthStore,
) -> threading.Thread:
    """Background watcher evaluating redirect destination health & safe fallback."""

    def _loop() -> None:
        while not stop_event.is_set():
            cfg = probe.load_probe_conf(deploy_ops.probe_conf_path)
            interval = max(15, min(3600, int(cfg.get("PROBE_CHECK_INTERVAL", 60))))
            if cfg.get("PROBE_REDIRECT_ENABLED"):
                try:
                    res = deploy_ops.check_and_update_probe_state(
                        sync_caddy_on_change=True
                    )
                    if res.get("changed"):
                        st = res.get("state", {})
                        auth_store.audit_log(
                            "probe_fallback_transition",
                            "system",
                            "127.0.0.1",
                            f"active_state={st.get('active_state')} reason={st.get('reason')}",
                        )
                except Exception as exc:  # noqa: BLE001
                    auth_store.audit_log(
                        "probe_monitor_error", "system", "127.0.0.1", str(exc)
                    )
            stop_event.wait(interval)

    thread = threading.Thread(target=_loop, name="probe-monitor", daemon=True)
    thread.start()
    return thread


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="3xui-deploy Standalone Web Management Panel"
    )
    parser.add_argument(
        "--install-dir",
        default=os.environ.get("XUI_INSTALL_DIR", "/opt/3x-ui"),
        help="3x-ui installation directory (default: /opt/3x-ui)",
    )
    parser.add_argument(
        "--backup-dir",
        default=os.environ.get("XUI_BACKUP_DIR", "/opt/3x-ui-backups"),
        help="3x-ui backup directory (default: /opt/3x-ui-backups)",
    )
    args = parser.parse_args(argv)

    cfg = WebPanelConfig.from_install_dir(args.install_dir, args.backup_dir)
    if not cfg.allowed_domain:
        print(
            "ERROR: WEBPANEL_DOMAIN / PROXY_DOMAIN is not configured; refusing to start.",
            file=sys.stderr,
        )
        return 1

    auth_file = os.path.join(cfg.install_dir, "webpanel", "auth.json")
    audit_file = os.path.join(cfg.install_dir, "logs", "webpanel-audit.log")
    auth_store = auth.AuthStore(
        auth_file=auth_file,
        audit_log_file=audit_file,
        idle_minutes=cfg.session_idle_minutes,
        max_hours=cfg.session_max_hours,
    )
    deploy_ops = ops.DeployOps(cfg.install_dir, cfg.backup_dir, cfg.manage_script)
    server = DeployHTTPServer(
        (cfg.bind_host, cfg.bind_port),
        DeployRequestHandler,
        cfg,
        auth_store,
        deploy_ops,
    )

    stop_event = threading.Event()
    start_probe_monitor(stop_event, deploy_ops, auth_store)

    def _handle_sig(_signum: int, _frame: Any) -> None:
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    auth_store.audit_log(
        "webpanel_started",
        "system",
        cfg.bind_host,
        f"listen={cfg.bind_host}:{cfg.bind_port} domain={cfg.allowed_domain} path={cfg.base_path}",
    )
    try:
        server.serve_forever()
    finally:
        stop_event.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
