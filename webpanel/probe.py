"""Decoy site configuration, probe redirection validation, health probing, and request simulator."""

from __future__ import annotations

import datetime as dt
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import tempfile
import time
import urllib.parse
from typing import Any

DOMAIN_RE = re.compile(
    r"^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+$"
)
EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")
FORBIDDEN_URL_CHARS = re.compile(r"[\x00-\x1f\x7f\s\"'<>`{}\[\];\\#]")

DECOY_THEMES = ("cloud", "studio", "docs")
REDIRECT_STATUSES = ("301", "302", "307")
FALLBACK_MODES = ("decoy", "secondary_url", "not_found")

SCANNER_UA_PATTERNS = (
    "nikto",
    "sqlmap",
    "nmap",
    "masscan",
    "zgrab",
    "gobuster",
    "dirbuster",
    "nuclei",
    "ffuf",
    "wpscan",
    "acunetix",
    "nessus",
    "openvas",
    "censys",
    "shodan",
    "httpx",
    "feroxbuster",
    "wfuzz",
    "hydra",
    "jaeles",
)

CRAWLER_UA_PATTERNS = (
    "ahrefsbot",
    "semrushbot",
    "mj12bot",
    "dotbot",
    "petalbot",
    "bytespider",
    "gptbot",
    "ccbot",
    "claudebot",
    "yandexbot",
    "bingbot",
    "googlebot",
    "baiduspider",
)

CLI_UA_PATTERNS = (
    "curl/",
    "wget/",
    "python-requests",
    "python-urllib",
    "aiohttp",
    "go-http-client",
    "libwww-perl",
    "httpie",
    "okhttp",
    "axios/",
    "java/",
)

SUSPICIOUS_PATHS = (
    "/.env",
    "/.env.*",
    "/.git",
    "/.git/*",
    "/.svn/*",
    "/wp-admin",
    "/wp-admin/*",
    "/wp-login.php",
    "/xmlrpc.php",
    "/phpmyadmin",
    "/phpmyadmin/*",
    "/admin.php",
    "/config.php",
    "/cgi-bin/*",
    "/actuator",
    "/actuator/*",
    "/server-status",
    "/vendor/phpunit/*",
    "/boaform/*",
    "/HNAP1",
    "/shell",
    "/sdk",
)

DEFAULT_PROBE_CONFIG: dict[str, Any] = {
    "DECOY_THEME": "cloud",
    "DECOY_SITE_NAME": "Meridian Cloud Systems",
    "DECOY_SITE_TAGLINE": "Managed Edge Infrastructure & Reliability Engineering",
    "DECOY_CONTACT_EMAIL": "hello@meridiancloud.example",
    "PROBE_REDIRECT_ENABLED": False,
    "PROBE_REDIRECT_TARGET": "https://www.cloudflare.com",
    "PROBE_REDIRECT_STATUS": "302",
    "PROBE_FALLBACK_MODE": "decoy",
    "PROBE_FALLBACK_URL": "",
    "PROBE_CHECK_INTERVAL": 60,
    "PROBE_DETECT_SCANNERS": True,
    "PROBE_DETECT_CRAWLERS": False,
    "PROBE_DETECT_CLI": True,
    "PROBE_DETECT_EMPTY_UA": True,
    "PROBE_DETECT_BAD_METHODS": True,
    "PROBE_DETECT_PATHS": True,
    "PROBE_CUSTOM_UA": "",
    "PROBE_CUSTOM_PATHS": "",
    "PROBE_BLOCK_CIDRS": "",
    "PROBE_ALLOW_CIDRS": "",
}

BOOL_KEYS = frozenset(
    {
        "PROBE_REDIRECT_ENABLED",
        "PROBE_DETECT_SCANNERS",
        "PROBE_DETECT_CRAWLERS",
        "PROBE_DETECT_CLI",
        "PROBE_DETECT_EMPTY_UA",
        "PROBE_DETECT_BAD_METHODS",
        "PROBE_DETECT_PATHS",
    }
)


def _strip_quotes(val: str) -> str:
    if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
        return val[1:-1]
    return val


def normalize_redirect_url(raw: str) -> str:
    """Normalize user input like 'www.cloudflare.com' into 'https://www.cloudflare.com'."""
    text = (raw or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    return text


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True unless the address is a globally routable unicast address.

    ``is_global`` is the primary check: it rejects CGNAT 100.64/10,
    documentation/benchmarking ranges and other special registries that
    ``is_private`` misses. Embedded IPv4 forms (mapped/6to4/Teredo) are
    unwrapped and checked too, since DNS can return them.
    """
    if isinstance(ip_obj, ipaddress.IPv6Address):
        for embedded in (ip_obj.ipv4_mapped, ip_obj.sixtofour, ip_obj.teredo):
            if embedded is not None:
                # teredo is a (server, client) tuple; check both ends.
                candidates = embedded if isinstance(embedded, tuple) else (embedded,)
                if any(_is_disallowed_ip(c) for c in candidates):
                    return True
                # A mapped/6to4 form of a public IPv4 is still not a plain
                # global target we are willing to connect to.
                return True
    return bool(
        not ip_obj.is_global
        or ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


_INTERNAL_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
    ".corp",
    ".home",
    ".lan",
    ".intranet",
    ".private",
)
_NUMERIC_LABEL_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)$")


def _looks_like_numeric_ip(host: str) -> bool:
    """Detect inet_aton-style numeric IP encodings (H1).

    Resolvers accept 0177.0.0.1 (octal), 127.000.0.1, 0x7f.0.0.1 (hex) and
    127.1 (short form). Any host whose final label is numeric/hex is not a
    legitimate public DNS name (real TLDs contain a letter), so reject it
    unless it already parsed as a canonical IP literal.
    """
    labels = host.split(".")
    if not labels:
        return True
    if all(_NUMERIC_LABEL_RE.fullmatch(label) for label in labels):
        return True
    return bool(_NUMERIC_LABEL_RE.fullmatch(labels[-1]))


def resolve_public_host(host: str, port: int) -> tuple[bool, list[str], str]:
    """Resolve ``host`` and require every result to be a global IP (H1).

    Rejecting when *any* A/AAAA result is non-global defeats DNS-rebinding
    answers that mix public and private addresses. Returns validated IP
    strings the caller must connect to directly (pinning), so a second
    resolution at connect time cannot substitute a different address.
    """
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError) as exc:
        return False, [], f"Redirect hostname does not resolve: {host} ({exc})"
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0]).split("%", 1)[0]  # strip any zone id
        try:
            ip_obj = ipaddress.ip_address(raw_ip)
        except ValueError:
            return False, [], f"Redirect hostname resolved to an invalid address: {host}"
        if _is_disallowed_ip(ip_obj):
            return False, [], (
                "Redirect hostname resolves to a private, loopback, "
                "link-local, CGNAT, or otherwise non-global address."
            )
        if raw_ip not in ips:
            ips.append(raw_ip)
    if not ips:
        return False, [], f"Redirect hostname does not resolve: {host}"
    return True, ips, ""


def validate_redirect_url(url: str, resolve_dns: bool = True) -> tuple[bool, str]:
    """Validate an external HTTP/HTTPS redirect destination against SSRF & injection.

    With ``resolve_dns`` (the default) hostnames are resolved and every
    resolved address must be global; this runs at configuration-validation
    time and again at probe time, where the connection is pinned to a
    validated address (see ``check_target_reachability``).
    """
    if not url or not isinstance(url, str):
        return False, "Redirect URL cannot be empty."
    if len(url) > 512:
        return False, "Redirect URL is too long (max 512 chars)."
    if FORBIDDEN_URL_CHARS.search(url):
        return False, "Redirect URL contains forbidden whitespace, quotes, or Caddy syntax characters."

    try:
        parsed = urllib.parse.urlsplit(url)
        # .port/.hostname raise ValueError on out-of-range/non-numeric ports
        # and malformed bracketed hosts; never let that escape (M10).
        port = parsed.port
        username = parsed.username
        password = parsed.password
        host = (parsed.hostname or "").strip().lower()
    except ValueError:
        return False, "Malformed URL (invalid host or port)."

    if parsed.scheme.lower() not in ("http", "https"):
        return False, "Redirect URL must start with http:// or https://."
    if username or password:
        return False, "Redirect URL cannot contain embedded credentials."
    # Reject an empty explicit port such as "https://example.com:/".
    netloc = parsed.netloc or ""
    if netloc.endswith(":"):
        return False, "Malformed URL (empty port)."
    if port is not None and not (1 <= port <= 65535):
        return False, "Invalid port in redirect URL."

    host = host.rstrip(".")
    if not host:
        return False, "Redirect URL is missing a hostname."
    if host == "localhost" or host.endswith(_INTERNAL_SUFFIXES):
        return False, "Loopback or internal hostnames cannot be used as redirect targets."

    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if _is_disallowed_ip(ip_obj):
            return False, "Private, loopback, link-local, CGNAT, or reserved IPs cannot be used as redirect targets."
        return True, ""

    if _looks_like_numeric_ip(host):
        return False, "Numeric IP encodings (octal/hex/short forms) cannot be used as redirect targets."
    if "." not in host or not DOMAIN_RE.fullmatch(host):
        return False, f"Invalid redirect hostname: {host}"
    if resolve_dns:
        effective_port = port or (443 if parsed.scheme.lower() == "https" else 80)
        ok_r, _ips, err_r = resolve_public_host(host, effective_port)
        if not ok_r:
            return False, err_r
    return True, ""


def validate_cidr_csv(raw: str) -> tuple[bool, list[str], str]:
    """Validate comma-separated IP addresses or CIDRs."""
    items: list[str] = []
    for part in (raw or "").split(","):
        token = part.strip()
        if not token:
            continue
        if len(items) >= 50:
            return False, [], "Too many IP/CIDR entries (max 50)."
        try:
            net = ipaddress.ip_network(token, strict=False)
        except ValueError:
            return False, [], f"Invalid IP/CIDR entry: {token}"
        items.append(str(net))
    return True, items, ""


def validate_token_csv(raw: str, is_path: bool = False) -> tuple[bool, list[str], str]:
    """Validate comma-separated custom User-Agent substrings or suspicious paths."""
    items: list[str] = []
    for part in (raw or "").split(","):
        token = part.strip()
        if not token:
            continue
        if len(items) >= 50:
            return False, [], "Too many custom rules (max 50)."
        if len(token) > 120 or FORBIDDEN_URL_CHARS.search(token):
            return False, [], f"Forbidden characters or excessive length in rule: {token}"
        if is_path:
            if not token.startswith("/"):
                token = "/" + token
            if token == "/" or token == "/*" or ".." in token or "//" in token:
                return False, [], f"Unsafe or overly broad path pattern: {token}"
        items.append(token)
    return True, items, ""


def validate_decoy_fields(theme: str, site_name: str, tagline: str, email: str) -> tuple[bool, str]:
    if theme not in DECOY_THEMES:
        return False, f"Invalid decoy theme '{theme}'. Choose one of: {', '.join(DECOY_THEMES)}."
    for label, value, max_len in (
        ("Site name", site_name, 80),
        ("Tagline", tagline, 140),
    ):
        if not value or not value.strip():
            return False, f"{label} cannot be empty."
        if len(value) > max_len or re.search(r"[\x00-\x1f\x7f<>\"'`;{}]", value):
            return False, f"{label} contains unsupported characters or exceeds {max_len} chars."
    if email and (len(email) > 254 or not EMAIL_RE.fullmatch(email)):
        return False, "Contact email is invalid."
    return True, ""


def validate_probe_update(payload: dict[str, Any]) -> tuple[bool, dict[str, Any], str]:
    """Validate and normalize a full probe configuration payload."""
    cfg = dict(DEFAULT_PROBE_CONFIG)
    for bkey in BOOL_KEYS:
        if bkey in payload:
            val = payload[bkey]
            if isinstance(val, bool):
                cfg[bkey] = val
            elif isinstance(val, str) and val.strip().lower() in ("true", "false"):
                cfg[bkey] = val.strip().lower() == "true"
            else:
                return False, {}, f"Invalid boolean for {bkey}."

    target = normalize_redirect_url(str(payload.get("PROBE_REDIRECT_TARGET", cfg["PROBE_REDIRECT_TARGET"])))
    if cfg["PROBE_REDIRECT_ENABLED"] or target:
        ok_u, err_u = validate_redirect_url(target)
        if not ok_u:
            return False, {}, f"Primary redirect destination invalid: {err_u}"
    cfg["PROBE_REDIRECT_TARGET"] = target or str(DEFAULT_PROBE_CONFIG["PROBE_REDIRECT_TARGET"])

    status = str(payload.get("PROBE_REDIRECT_STATUS", cfg["PROBE_REDIRECT_STATUS"])).strip()
    if status not in REDIRECT_STATUSES:
        return False, {}, "Redirect status must be 301, 302, or 307."
    cfg["PROBE_REDIRECT_STATUS"] = status

    fb_mode = str(payload.get("PROBE_FALLBACK_MODE", cfg["PROBE_FALLBACK_MODE"])).strip()
    if fb_mode not in FALLBACK_MODES:
        return False, {}, "Fallback mode must be decoy, secondary_url, or not_found."
    cfg["PROBE_FALLBACK_MODE"] = fb_mode

    fb_url = normalize_redirect_url(str(payload.get("PROBE_FALLBACK_URL", "")))
    if fb_mode == "secondary_url":
        ok_fb, err_fb = validate_redirect_url(fb_url)
        if not ok_fb:
            return False, {}, f"Secondary fallback URL invalid: {err_fb}"
        if fb_url.rstrip("/") == cfg["PROBE_REDIRECT_TARGET"].rstrip("/"):
            return False, {}, "Secondary fallback URL should differ from primary redirect target."
    elif fb_url:
        ok_fb, err_fb = validate_redirect_url(fb_url)
        if not ok_fb:
            return False, {}, f"Secondary fallback URL invalid: {err_fb}"
    cfg["PROBE_FALLBACK_URL"] = fb_url

    try:
        interval = int(payload.get("PROBE_CHECK_INTERVAL", cfg["PROBE_CHECK_INTERVAL"]))
    except (TypeError, ValueError):
        return False, {}, "Health check interval must be an integer."
    if interval < 15 or interval > 3600:
        return False, {}, "Health check interval must be between 15 and 3600 seconds."
    cfg["PROBE_CHECK_INTERVAL"] = interval

    ok_ua, ua_list, err_ua = validate_token_csv(str(payload.get("PROBE_CUSTOM_UA", "")), is_path=False)
    if not ok_ua:
        return False, {}, err_ua
    cfg["PROBE_CUSTOM_UA"] = ",".join(ua_list)

    ok_p, path_list, err_p = validate_token_csv(str(payload.get("PROBE_CUSTOM_PATHS", "")), is_path=True)
    if not ok_p:
        return False, {}, err_p
    cfg["PROBE_CUSTOM_PATHS"] = ",".join(path_list)

    ok_bc, block_list, err_bc = validate_cidr_csv(str(payload.get("PROBE_BLOCK_CIDRS", "")))
    if not ok_bc:
        return False, {}, f"Block CIDRs: {err_bc}"
    cfg["PROBE_BLOCK_CIDRS"] = ",".join(block_list)

    ok_ac, allow_list, err_ac = validate_cidr_csv(str(payload.get("PROBE_ALLOW_CIDRS", "")))
    if not ok_ac:
        return False, {}, f"Allow CIDRs: {err_ac}"
    cfg["PROBE_ALLOW_CIDRS"] = ",".join(allow_list)

    # Preserve decoy fields if provided or keep defaults
    theme = str(payload.get("DECOY_THEME", cfg["DECOY_THEME"])).strip()
    site_name = str(payload.get("DECOY_SITE_NAME", cfg["DECOY_SITE_NAME"])).strip()
    tagline = str(payload.get("DECOY_SITE_TAGLINE", cfg["DECOY_SITE_TAGLINE"])).strip()
    email = str(payload.get("DECOY_CONTACT_EMAIL", cfg["DECOY_CONTACT_EMAIL"])).strip()
    ok_d, err_d = validate_decoy_fields(theme, site_name, tagline, email)
    if not ok_d:
        return False, {}, err_d
    cfg["DECOY_THEME"] = theme
    cfg["DECOY_SITE_NAME"] = site_name
    cfg["DECOY_SITE_TAGLINE"] = tagline
    cfg["DECOY_CONTACT_EMAIL"] = email

    return True, cfg, ""


def load_probe_conf(path: str) -> dict[str, Any]:
    """Read caddy/probe.conf safely without executing shell syntax."""
    cfg = dict(DEFAULT_PROBE_CONFIG)
    if not os.path.isfile(path):
        return cfg
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, raw_val = line.split("=", 1)
                key = key.strip()
                if key not in cfg:
                    continue
                val = _strip_quotes(raw_val.strip())
                if key in BOOL_KEYS:
                    cfg[key] = val.lower() == "true"
                elif key == "PROBE_CHECK_INTERVAL":
                    try:
                        iv = int(val)
                        if 15 <= iv <= 3600:
                            cfg[key] = iv
                    except ValueError:
                        pass
                else:
                    cfg[key] = val
    except OSError:
        pass
    return cfg


def save_probe_conf(path: str, cfg: dict[str, Any]) -> None:
    """Atomically save caddy/probe.conf with mode 0600 and LF line endings."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, mode=0o755, exist_ok=True)
    ordered_keys = list(DEFAULT_PROBE_CONFIG.keys())
    lines: list[str] = []
    for k in ordered_keys:
        v = cfg.get(k, DEFAULT_PROBE_CONFIG[k])
        if isinstance(v, bool):
            s = "true" if v else "false"
        else:
            s = (
                str(v)
                .replace('"', "")
                .replace("\r", " ")
                .replace("\n", " ")
                .replace("\t", " ")
            )
        lines.append(f'{k}="{s}"\n')

    fd, tmp_path = tempfile.mkstemp(prefix=".probe-", suffix=".conf", dir=parent)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.writelines(lines)
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def load_probe_state(path: str) -> dict[str, Any]:
    """Load caddy/probe-state.json with defaults."""
    default_state = {
        "active_state": "primary",
        "effective_target": "",
        "reason": "initial",
        "consecutive_failures": 0,
        "last_checked": "",
        "primary_ok": True,
        "primary_status": 0,
        "primary_latency_ms": 0,
        "primary_error": "",
        "secondary_ok": False,
        "secondary_error": "",
    }
    if not os.path.isfile(path):
        return default_state
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            for key in default_state:
                if key in raw:
                    default_state[key] = raw[key]
    except Exception:  # noqa: BLE001, S110
        pass
    # Normalize types so planted/corrupt state cannot crash callers (M10).
    try:
        default_state["consecutive_failures"] = max(0, int(default_state["consecutive_failures"]))
    except (TypeError, ValueError):
        default_state["consecutive_failures"] = 0
    for key in ("primary_status", "primary_latency_ms"):
        try:
            default_state[key] = int(default_state[key])
        except (TypeError, ValueError):
            default_state[key] = 0
    for key in ("primary_ok", "secondary_ok"):
        default_state[key] = bool(default_state[key])
    for key in ("active_state", "effective_target", "reason", "last_checked",
                "primary_error", "secondary_error"):
        default_state[key] = str(default_state[key] or "")[:512]
    if default_state["active_state"] not in (
        "primary", "disabled", "fallback_secondary", "fallback_decoy", "fallback_404"
    ):
        default_state["active_state"] = "primary"
    return default_state


def save_probe_state(path: str, state: dict[str, Any]) -> None:
    """Atomically write caddy/probe-state.json."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, mode=0o755, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".probe-state-", suffix=".json", dir=parent)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(state, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _probe_once(
    scheme: str, host: str, port: int, pinned_ip: str, path: str, method: str, timeout: float
) -> int:
    """One HTTP(S) request to a pre-validated IP; Host/SNI keep the name.

    Connecting to the validated address (instead of letting a library
    re-resolve the hostname) closes the DNS-rebinding TOCTOU window, and
    using a raw socket means http_proxy/https_proxy environment variables
    can never reroute the probe. Redirects are never followed.
    """
    host_header = host if port in (80, 443) else f"{host}:{port}"
    headers = {
        "Host": host_header,
        "User-Agent": "Mozilla/5.0 (compatible; MeridianHealthProbe/1.0)",
        "Accept": "*/*",
        "Connection": "close",
    }
    if scheme == "https":
        ctx = ssl.create_default_context()
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(
            host, port, timeout=timeout, context=ctx
        )

        def _connect_pinned() -> None:
            raw_sock = socket.create_connection((pinned_ip, port), timeout=timeout)
            conn.sock = ctx.wrap_socket(raw_sock, server_hostname=host)

        conn.connect = _connect_pinned  # type: ignore[method-assign]
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)

        def _connect_pinned_plain() -> None:
            conn.sock = socket.create_connection((pinned_ip, port), timeout=timeout)

        conn.connect = _connect_pinned_plain  # type: ignore[method-assign]
    try:
        conn.request(method, path, headers=headers)
        resp = conn.getresponse()
        try:
            if method == "GET":
                resp.read(128)
            return int(resp.status)
        finally:
            resp.close()
    finally:
        conn.close()


def check_target_reachability(url: str, timeout: float = 4.0) -> dict[str, Any]:
    """Check whether a redirect destination URL is reachable over HTTP/HTTPS.

    The hostname is resolved and validated immediately before connecting
    and the connection is pinned to a validated global IP (H1), so a
    target that rebinds to an internal address is never probed.
    """
    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ok_u, err_u = validate_redirect_url(url)
    if not ok_u:
        return {
            "reachable": False,
            "status_code": 0,
            "latency_ms": 0,
            "error": err_u,
            "checked_at": now_iso,
        }

    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query

    # Probe-time resolution + validation (independent of validation-time).
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        pinned_ips = [host]
    else:
        ok_r, pinned_ips, err_r = resolve_public_host(host, port)
        if not ok_r:
            return {
                "reachable": False,
                "status_code": 0,
                "latency_ms": 0,
                "error": err_r,
                "checked_at": now_iso,
            }

    last_error = "Probe failed"
    for method in ("HEAD", "GET"):
        for pinned_ip in pinned_ips:
            t0 = time.monotonic()
            try:
                code = _probe_once(scheme, host, port, pinned_ip, path, method, timeout)
            except Exception as exc:  # noqa: BLE001
                last_error = str(exc)[:300]
                continue
            elapsed = int((time.monotonic() - t0) * 1000)
            if method == "HEAD" and code in (403, 405, 501):
                break  # retry with GET
            reachable = code < 500
            return {
                "reachable": reachable,
                "status_code": code,
                "latency_ms": elapsed,
                "error": "" if reachable else f"HTTP {code}",
                "checked_at": now_iso,
            }
        else:
            continue
        continue
    return {
        "reachable": False,
        "status_code": 0,
        "latency_ms": 0,
        "error": last_error,
        "checked_at": now_iso,
    }


def evaluate_effective_state(
    cfg: dict[str, Any],
    primary_probe: dict[str, Any] | None,
    secondary_probe: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute effective redirect state with safe fallback guarantees."""
    if not cfg.get("PROBE_REDIRECT_ENABLED"):
        return {
            "active_state": "disabled",
            "effective_target": "",
            "reason": "Probe redirection is disabled; serving decoy site.",
        }

    primary_url = str(cfg.get("PROBE_REDIRECT_TARGET") or "")
    if primary_probe and primary_probe.get("reachable"):
        return {
            "active_state": "primary",
            "effective_target": primary_url,
            "reason": "Primary redirect destination is reachable.",
        }

    fb_mode = str(cfg.get("PROBE_FALLBACK_MODE") or "decoy")
    fb_url = str(cfg.get("PROBE_FALLBACK_URL") or "")
    if fb_mode == "secondary_url" and fb_url:
        if secondary_probe and secondary_probe.get("reachable"):
            return {
                "active_state": "fallback_secondary",
                "effective_target": fb_url,
                "reason": "Primary redirect target unreachable; using secondary fallback URL.",
            }
        return {
            "active_state": "fallback_decoy",
            "effective_target": "",
            "reason": "Primary and secondary redirect targets unreachable; safely serving decoy site.",
        }
    if fb_mode == "not_found":
        return {
            "active_state": "fallback_404",
            "effective_target": "",
            "reason": "Primary redirect target unreachable; fallback serving 404 page.",
        }
    return {
        "active_state": "fallback_decoy",
        "effective_target": "",
        "reason": "Primary redirect target unreachable; safely serving decoy site.",
    }


def _normalize_path(path: str) -> str:
    p = (path or "/").strip().split("?", 1)[0]
    # Decode percent-escapes (bounded, twice) so /%2eenv simulates like Caddy.
    for _ in range(2):
        decoded = urllib.parse.unquote(p)
        if decoded == p:
            break
        p = decoded
    if not p.startswith("/"):
        p = "/" + p
    return p


def paths_overlap(a: str, b: str) -> bool:
    na = _normalize_path(a).rstrip("/") or "/"
    nb = _normalize_path(b).rstrip("/") or "/"
    if na == nb or na == "/" or nb == "/":
        return True
    return nb.startswith(na + "/") or na.startswith(nb + "/")


def _path_matches_pattern(req_path: str, pattern: str) -> bool:
    p = req_path.lower()
    pat = pattern.lower()
    if pat.endswith("*"):
        prefix = pat[:-1]
        return p.startswith(prefix)
    return p == pat


def simulate_request(
    cfg: dict[str, Any],
    state: dict[str, Any],
    protected_paths: list[str],
    method: str = "GET",
    path: str = "/",
    user_agent: str = "Mozilla/5.0",
    client_ip: str = "198.51.100.25",
) -> dict[str, Any]:
    """Simulate Caddy routing & probe detection for a sample HTTP request."""
    norm_path = _normalize_path(path)
    norm_method = (method or "GET").strip().upper()

    # 1. Protected service routes are matched before any fallback/decoy/probe handler.
    for prot in protected_paths:
        clean_prot = (prot or "").strip()
        if not clean_prot or clean_prot == "/":
            continue
        base = clean_prot.rstrip("/")
        if norm_path.lower() == base.lower() or norm_path.lower().startswith(base.lower() + "/"):
            return {
                "decision": "pass_to_service",
                "matched_rule": f"protected_route:{clean_prot}",
                "reason": "Legitimate panel/webpanel/subscription/inbound route never touched by probe redirection.",
                "target": clean_prot,
                "status": 200,
            }

    if not cfg.get("PROBE_REDIRECT_ENABLED"):
        return {
            "decision": "decoy",
            "matched_rule": "redirect_disabled",
            "reason": "Probe redirection is disabled; normal decoy page is served.",
            "target": "/srv/site",
            "status": 200,
        }

    active_state = state.get("active_state", "primary")
    if active_state == "fallback_decoy":
        return {
            "decision": "decoy",
            "matched_rule": "safe_fallback_decoy",
            "reason": "Redirect destination unavailable; safe fallback serves decoy website.",
            "target": "/srv/site",
            "status": 200,
        }
    if active_state == "fallback_404":
        return {
            "decision": "not_found",
            "matched_rule": "safe_fallback_404",
            "reason": "Redirect destination unavailable; fallback returns 404 page.",
            "target": "/404.html",
            "status": 404,
        }

    dest = (
        str(cfg.get("PROBE_FALLBACK_URL") or "")
        if active_state == "fallback_secondary"
        else str(cfg.get("PROBE_REDIRECT_TARGET") or "")
    )
    status = int(cfg.get("PROBE_REDIRECT_STATUS") or 302)

    # 2. Loopback + custom allowlist never redirected
    allow_nets = [ipaddress.ip_network("127.0.0.1/32"), ipaddress.ip_network("::1/128")]
    for raw in str(cfg.get("PROBE_ALLOW_CIDRS") or "").split(","):
        if raw.strip():
            try:
                allow_nets.append(ipaddress.ip_network(raw.strip(), strict=False))
            except ValueError:
                pass
    try:
        ip_obj = ipaddress.ip_address(client_ip.strip())
    except ValueError:
        ip_obj = None

    if ip_obj and any(ip_obj in net for net in allow_nets):
        return {
            "decision": "decoy",
            "matched_rule": "allowlisted_ip",
            "reason": "Client IP is allowlisted (loopback or admin CIDR).",
            "target": "/srv/site",
            "status": 200,
        }

    # 3. Blocked CIDRs
    if ip_obj:
        for raw in str(cfg.get("PROBE_BLOCK_CIDRS") or "").split(","):
            if raw.strip():
                try:
                    if ip_obj in ipaddress.ip_network(raw.strip(), strict=False):
                        return {
                            "decision": "redirect",
                            "matched_rule": f"blocked_cidr:{raw.strip()}",
                            "reason": "Client IP matches configured suspicious CIDR.",
                            "target": dest,
                            "status": status,
                        }
                except ValueError:
                    pass

    # 4. Suspicious HTTP methods (aligned with Caddy: not method GET HEAD OPTIONS)
    if cfg.get("PROBE_DETECT_BAD_METHODS") and norm_method not in ("GET", "HEAD", "OPTIONS"):
        return {
            "decision": "redirect",
            "matched_rule": f"suspicious_method:{norm_method}",
            "reason": f"Method {norm_method} is outside normal static site browsing methods.",
            "target": dest,
            "status": status,
        }

    # 5. Missing / empty User-Agent
    ua_clean = (user_agent or "").strip()
    if cfg.get("PROBE_DETECT_EMPTY_UA") and not ua_clean:
        return {
            "decision": "redirect",
            "matched_rule": "missing_or_empty_ua",
            "reason": "Empty or missing User-Agent header.",
            "target": dest,
            "status": status,
        }

    ua_low = ua_clean.lower()
    ua_groups: list[tuple[str, tuple[str, ...]]] = []
    if cfg.get("PROBE_DETECT_SCANNERS"):
        ua_groups.append(("scanner_ua", SCANNER_UA_PATTERNS))
    if cfg.get("PROBE_DETECT_CRAWLERS"):
        ua_groups.append(("crawler_ua", CRAWLER_UA_PATTERNS))
    if cfg.get("PROBE_DETECT_CLI"):
        ua_groups.append(("cli_ua", CLI_UA_PATTERNS))
    custom_ua = tuple(t.strip().lower() for t in str(cfg.get("PROBE_CUSTOM_UA") or "").split(",") if t.strip())
    if custom_ua:
        ua_groups.append(("custom_ua", custom_ua))

    for group_name, patterns in ua_groups:
        for pat in patterns:
            if pat in ua_low:
                return {
                    "decision": "redirect",
                    "matched_rule": f"{group_name}:{pat}",
                    "reason": f"User-Agent matched {group_name} pattern '{pat}'.",
                    "target": dest,
                    "status": status,
                }

    # 6. Suspicious probe paths (excluding any overlap with protected paths)
    path_patterns: list[str] = []
    if cfg.get("PROBE_DETECT_PATHS"):
        path_patterns.extend(SUSPICIOUS_PATHS)
    for t in str(cfg.get("PROBE_CUSTOM_PATHS") or "").split(","):
        if t.strip():
            path_patterns.append(t.strip())

    for pat in path_patterns:
        pat_base = pat.rstrip("*").rstrip("/") or "/"
        if any(paths_overlap(pat_base, prot) for prot in protected_paths if prot and prot != "/"):
            continue
        if _path_matches_pattern(norm_path, pat):
            return {
                "decision": "redirect",
                "matched_rule": f"suspicious_path:{pat}",
                "reason": f"Request path '{norm_path}' matched probe path pattern '{pat}'.",
                "target": dest,
                "status": status,
            }

    return {
        "decision": "decoy",
        "matched_rule": "legitimate_traffic",
        "reason": "Request resembles normal browser traffic; serving decoy site.",
        "target": "/srv/site",
        "status": 200,
    }
