"""Authentication, session management, CSRF protection, and audit logging."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import time
from typing import Any

WEAK_PASSWORDS = frozenset(
    {
        "admin",
        "password",
        "123456",
        "12345678",
        "3x-ui",
        "root",
        "password1234",
        "123456789012",
    }
)

USERNAME_RE = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")

# --- Secret redaction (H3) -------------------------------------------------
# Order matters: specific multi-token formats first, then generic
# key[:=]value / "key": "value" forms. Applied to every operation output
# line, history entry, SSE line, log line and audit detail before it is
# returned to a browser or persisted.
_SECRET_KEYS = (
    r"password|passwd|pwd|passphrase|token|access[_-]?token|refresh[_-]?token|"
    r"api[_-]?key|secret|client[_-]?secret|csrf(?:[_-]?token)?|"
    r"session(?:[_-]?token|[_-]?id)?|sid|uuid|private[_-]?key|dsn|"
    r"xui[_-]?db[_-]?dsn"
)
REDACT_PATTERNS = (
    # PEM private-key blocks (whole block, then a lone header line).
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
            re.DOTALL,
        ),
        "[REDACTED PRIVATE KEY]",
    ),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*"), "[REDACTED PRIVATE KEY]"),
    # Whole-value env/YAML assignments whose value must not survive at all.
    (re.compile(r"(XUI_DB_DSN\s*[:=]\s*\"?)[^\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(POSTGRES_PASSWORD\s*[:=]\s*\"?)[^\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(-password\s*[:=]\s*)[^\s'\"]+"), r"\1[REDACTED]"),
    (re.compile(r"(SSH_PASS(?:_B64)?=)[^\s'\"]+"), r"\1[REDACTED]"),
    (re.compile(r"(SSHPASS=)[^\s'\"]+"), r"\1[REDACTED]"),
    # URL userinfo, e.g. postgres://user:pass@host/db (bare DSNs included).
    (re.compile(r"(://[^/\s:@'\"]+):[^/\s@'\"]+@"), r"\1:[REDACTED]@"),
    # Authorization / Cookie headers: redact the whole credential value.
    (
        re.compile(r"(Authorization\s*[:=]\s*)[^\r\n]+", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
    (re.compile(r"((?:Set-Cookie|Cookie)\s*:\s*)[^\r\n]+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"(3xui_deploy_sid=)[^;\s'\"]+"), r"\1[REDACTED]"),
    (re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE), r"\1 [REDACTED]"),
    # manage.sh summary formats (incl. the previously missed "Password : x").
    (re.compile(r"(PG Pass\s*:\s*)\S+"), r"\1[REDACTED]"),
    (re.compile(r"(Generated password\s*:\s*)\S+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"(WebPanel Auth\s*:\s*\S+\s*/\s*)\S+"), r"\1[REDACTED]"),
    # JSON / quoted assignments: "password": "x", 'token': 'x', password="x y"
    (
        re.compile(
            r"([\"']?(?:"
            + _SECRET_KEYS
            + r")[\"']?\s*[:=]\s*\")[^\"]*(\")",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]\2",
    ),
    (
        re.compile(
            r"([\"']?(?:"
            + _SECRET_KEYS
            + r")[\"']?\s*[:=]\s*')[^']*(')",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]\2",
    ),
    # X-CSRF-Token: x / csrf_token=x and generic password=/token=/api_key=...
    (
        re.compile(
            r"((?:x-)?(?:" + _SECRET_KEYS + r")\s*[:=]\s*)\S+",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    # "Password : x" / "passwd: x" style labels (colon required).
    (
        re.compile(r"\b((?:password|passwd|pwd|passphrase)\s*:\s*)\S+", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
)

MAX_SANITIZED_LINE_CHARS = 8192


def sanitize_log_text(text: str) -> str:
    """Strip control characters and redact sensitive credential patterns.

    Single-line variant (audit fields, summaries, job lines): all control
    characters including newlines collapse to spaces.
    """
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or "")).strip()
    for pattern, replacement in REDACT_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned[:MAX_SANITIZED_LINE_CHARS]


def sanitize_output_text(text: str) -> str:
    """Redact secrets line-wise, preserving newlines (operation output).

    This is the choke-point sanitizer for subprocess output: callers must
    not return or persist raw manage.sh output.
    """
    raw = str(text or "")
    # PEM blocks span lines; redact them before splitting.
    raw = REDACT_PATTERNS[0][0].sub(REDACT_PATTERNS[0][1], raw)
    lines = []
    for line in raw.splitlines():
        clean = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]+", " ", line).rstrip("\r")
        for pattern, replacement in REDACT_PATTERNS[1:]:
            clean = pattern.sub(replacement, clean)
        lines.append(clean[:MAX_SANITIZED_LINE_CHARS])
    out = "\n".join(lines)
    if raw.endswith("\n") and out:
        out += "\n"
    return out


def has_control_chars(value: str) -> bool:
    """Return True if value contains ASCII control characters or NUL."""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def validate_username(username: str) -> tuple[bool, str]:
    """Validate an admin username."""
    if not username or not USERNAME_RE.fullmatch(username):
        return False, "Username must be 1-64 chars (letters, digits, '.', '_', '-')."
    if username.startswith("-"):
        return False, "Username cannot start with '-'."
    return True, ""


MAX_PASSWORD_CHARS = 256


def validate_strong_password(password: str) -> tuple[bool, str]:
    """Enforce the same password complexity policy as manage.sh."""
    if not password:
        return False, "Password cannot be empty."
    if len(password) > MAX_PASSWORD_CHARS:
        return False, f"Password must be at most {MAX_PASSWORD_CHARS} characters."
    if has_control_chars(password):
        return False, "Password cannot contain control characters."
    if len(password) < 12:
        return False, "Password must be at least 12 characters."
    if password.lower() in WEAK_PASSWORDS:
        return False, "Password is too common."
    classes = 0
    if re.search(r"[a-z]", password):
        classes += 1
    if re.search(r"[A-Z]", password):
        classes += 1
    if re.search(r"[0-9]", password):
        classes += 1
    if re.search(r"[^a-zA-Z0-9]", password):
        classes += 1
    if len(password) < 16 and classes < 2:
        return False, "Password must be >=16 chars or include >=2 character classes."
    return True, ""


# --- Password hashing (M12) ----------------------------------------------
# Versioned format: scrypt$v2$<n>$<r>$<p>$<salt_b64>$<dk_b64>
# Legacy format:    scrypt$<salt_b64>$<dk_b64>   (n=16384, r=8, p=1)
# n=65536 is a pragmatic step toward OWASP's scrypt guidance (n=131072);
# 131072 needs ~128 MiB per concurrent verification, which is a memory-DoS
# risk on the small VPSes this panel targets. Legacy hashes still verify
# and are transparently rehashed on next successful login.
SCRYPT_N = 65536
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
_LEGACY_PARAMS = (16384, 8, 1)


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    # OpenSSL's default maxmem rejects n>=32768; size it explicitly.
    maxmem = 128 * n * r * p + 64 * 1024 * 1024
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=dklen, maxmem=maxmem
    )


def hash_password(password: str) -> str:
    """Derive a salted, parameter-versioned scrypt password hash string."""
    salt = secrets.token_bytes(16)
    dk = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P, SCRYPT_DKLEN)
    return "scrypt$v2${}${}${}${}${}".format(
        SCRYPT_N,
        SCRYPT_R,
        SCRYPT_P,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(dk).decode("ascii"),
    )


def _parse_stored_hash(stored_hash: str) -> tuple[int, int, int, bytes, bytes] | None:
    """Parse + bound-check a stored hash; None for anything malformed.

    Bounds stop a crafted/corrupt auth.json from crashing login (M10) or
    forcing a huge scrypt allocation.
    """
    if not stored_hash or not isinstance(stored_hash, str) or len(stored_hash) > 512:
        return None
    parts = stored_hash.split("$")
    try:
        if len(parts) == 3 and parts[0] == "scrypt":
            n, r, p = _LEGACY_PARAMS
            salt_b64, dk_b64 = parts[1], parts[2]
        elif len(parts) == 7 and parts[0] == "scrypt" and parts[1] == "v2":
            n, r, p = int(parts[2]), int(parts[3]), int(parts[4])
            salt_b64, dk_b64 = parts[5], parts[6]
        else:
            return None
        salt = base64.b64decode(salt_b64.encode("ascii"), validate=True)
        expected = base64.b64decode(dk_b64.encode("ascii"), validate=True)
    except Exception:  # noqa: BLE001
        return None
    if n < 1024 or n > 262144 or (n & (n - 1)) != 0:
        return None
    if not (1 <= r <= 32 and 1 <= p <= 16):
        return None
    if 128 * n * r * p > 256 * 1024 * 1024:
        return None
    if not (8 <= len(salt) <= 64 and 16 <= len(expected) <= 64):
        return None
    return n, r, p, salt, expected


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify password against stored scrypt hash in constant time."""
    if not password or len(password) > 1024:
        return False
    parsed = _parse_stored_hash(stored_hash)
    if parsed is None:
        return False
    n, r, p, salt, expected = parsed
    try:
        derived = _scrypt(password, salt, n, r, p, len(expected))
    except Exception:  # noqa: BLE001
        return False
    return hmac.compare_digest(derived, expected)


def hash_needs_rehash(stored_hash: str) -> bool:
    """True if the stored hash uses legacy/weaker-than-current parameters."""
    parsed = _parse_stored_hash(stored_hash)
    if parsed is None:
        return False
    n, r, p, _salt, _dk = parsed
    if len(stored_hash.split("$")) == 3:
        return True
    return n < SCRYPT_N or r < SCRYPT_R


_dummy_hash: str | None = None
_dummy_lock = threading.Lock()


def _get_dummy_hash() -> str:
    """Timing-equalization hash, computed once per process (not per store)."""
    global _dummy_hash
    if _dummy_hash is None:
        with _dummy_lock:
            if _dummy_hash is None:
                _dummy_hash = hash_password("DummyTimingProtection!2026")
    return _dummy_hash


def _atomic_write_json(path: str, payload: dict[str, Any], mode: int = 0o600) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=parent)
    try:
        os.chmod(tmp_path, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, mode)
        try:
            dir_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


class AuthStore:
    """Thread-safe credential store, session manager, rate limiter, and audit logger."""

    RATE_WINDOW_SEC = 900
    MAX_FAILURES = 5  # per IP
    MAX_ACCOUNT_FAILURES = 10  # per account, across all IPs (M1)
    MAX_GLOBAL_FAILURES = 100  # across all accounts/IPs (M1)
    MAX_SESSIONS_PER_USER = 10
    # Bound concurrent scrypt work so a login flood cannot exhaust CPU/RAM.
    _verify_semaphore = threading.BoundedSemaphore(4)

    def __init__(
        self,
        auth_file: str,
        audit_log_file: str,
        idle_minutes: int = 30,
        max_hours: int = 12,
    ) -> None:
        self.auth_file = auth_file
        self.audit_log_file = audit_log_file
        self.idle_seconds = max(5, int(idle_minutes)) * 60
        self.max_seconds = max(1, int(max_hours)) * 3600
        self._lock = threading.RLock()
        self._sessions: dict[str, dict[str, Any]] = {}
        # Failure buckets keyed "ip:<ip>", "acct:<user>", "global".
        self._failures: dict[str, list[float]] = {}
        self._auth_file_stamp = self._stat_stamp()

    # -- auth.json handling ------------------------------------------------
    def _stat_stamp(self) -> tuple[int, int, int] | None:
        try:
            st = os.stat(self.auth_file)
            return (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _check_external_auth_change_locked(self) -> None:
        """Revoke all sessions if auth.json changed outside this process (M5).

        Covers `python3 -m webpanel.auth set-password` / manage.sh resets:
        the running server must not keep pre-reset sessions alive.
        """
        stamp = self._stat_stamp()
        if stamp != self._auth_file_stamp:
            self._auth_file_stamp = stamp
            if self._sessions:
                self._sessions.clear()
                self.audit_log("sessions_revoked_external_auth_change", "system", "-")

    def _load_auth_data(self) -> dict[str, Any]:
        if not os.path.isfile(self.auth_file):
            return {"version": 1, "users": {}}
        try:
            with open(self.auth_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:  # noqa: BLE001
            return {"version": 1, "users": {}}
        if not isinstance(data, dict) or not isinstance(data.get("users"), dict):
            return {"version": 1, "users": {}}
        # Drop malformed user records instead of crashing on them (M10).
        users = {
            name: rec
            for name, rec in data["users"].items()
            if isinstance(name, str)
            and isinstance(rec, dict)
            and isinstance(rec.get("password_hash"), str)
        }
        return {"version": data.get("version", 1), "users": users}

    def audit_log(self, event: str, actor: str, ip: str, detail: str = "") -> None:
        """Append a sanitized audit line to the webpanel audit log."""
        ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        def _field(value: str) -> str:
            # No spaces/'=' so a crafted username cannot forge audit fields.
            return re.sub(r"[\s=]+", "_", sanitize_log_text(value or "-")) or "-"

        line = "{} [AUDIT] event={} actor={} ip={} detail={}\n".format(
            ts,
            _field(event),
            _field(actor),
            _field(ip),
            sanitize_log_text(detail),
        )
        try:
            log_dir = os.path.dirname(os.path.abspath(self.audit_log_file))
            os.makedirs(log_dir, mode=0o700, exist_ok=True)
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(self.audit_log_file, flags, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
        except OSError:
            pass

    def has_users(self) -> bool:
        with self._lock:
            self._check_external_auth_change_locked()
            return bool(self._load_auth_data().get("users"))

    def set_user_password(self, username: str, password: str, overwrite: bool = True) -> tuple[bool, str]:
        """Create or update a user password in auth.json."""
        ok_u, msg_u = validate_username(username)
        if not ok_u:
            return False, msg_u
        ok_p, msg_p = validate_strong_password(password)
        if not ok_p:
            return False, msg_p

        with self._lock:
            data = self._load_auth_data()
            users = data.setdefault("users", {})
            if username in users and not overwrite:
                return True, "User already exists; preserved existing credentials."
        # Hash outside the lock (M1): scrypt must not stall session checks.
        new_hash = hash_password(password)
        with self._lock:
            data = self._load_auth_data()
            users = data.setdefault("users", {})
            if username in users and not overwrite:
                return True, "User already exists; preserved existing credentials."
            now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            users[username] = {
                "password_hash": new_hash,
                "updated_at": now_iso,
                "created_at": users.get(username, {}).get("created_at", now_iso),
            }
            _atomic_write_json(self.auth_file, data, mode=0o600)
            self._auth_file_stamp = self._stat_stamp()
            return True, "Credentials saved."

    def _prune_sessions_locked(self, now: float) -> None:
        expired = [
            key
            for key, s in self._sessions.items()
            if (now - s["last_seen"] > self.idle_seconds) or (now - s["created_at"] > self.max_seconds)
        ]
        for key in expired:
            self._sessions.pop(key, None)

    # -- rate limiting (M1) --------------------------------------------------
    MAX_FAILURE_KEYS = 4096

    def _prune_failures_locked(self, now: float) -> None:
        for key in list(self._failures):
            recent = [ts for ts in self._failures[key] if now - ts <= self.RATE_WINDOW_SEC]
            if recent:
                self._failures[key] = recent
            else:
                del self._failures[key]
        # Bound the failure map so rotating IPs/accounts cannot grow memory
        # without limit (evict oldest buckets first, never the global bucket).
        while len(self._failures) > self.MAX_FAILURE_KEYS:
            oldest_key = ""
            oldest_ts = float("inf")
            for key, stamps in self._failures.items():
                if key == "global" or not stamps:
                    continue
                if stamps[0] < oldest_ts:
                    oldest_ts = stamps[0]
                    oldest_key = key
            if not oldest_key:
                break
            self._failures.pop(oldest_key, None)

    def _rate_limit_retry_locked(self, username: str, client_ip: str, now: float) -> int:
        """Seconds to wait if any of ip/account/global budgets is exhausted."""
        self._prune_failures_locked(now)
        budgets = (
            (f"ip:{client_ip}", self.MAX_FAILURES),
            (f"acct:{(username or '').lower()}", self.MAX_ACCOUNT_FAILURES),
            ("global", self.MAX_GLOBAL_FAILURES),
        )
        retry = 0
        for key, limit in budgets:
            recent = self._failures.get(key, [])
            if len(recent) >= limit:
                retry = max(retry, int(self.RATE_WINDOW_SEC - (now - recent[0])) + 1)
        return max(0, retry)

    def _record_failure_locked(self, username: str, client_ip: str, now: float) -> None:
        for key in (f"ip:{client_ip}", f"acct:{(username or '').lower()}", "global"):
            self._failures.setdefault(key, []).append(now)
        if len(self._failures) > self.MAX_FAILURE_KEYS:
            self._prune_failures_locked(now)

    def _clear_failures_locked(self, username: str, client_ip: str) -> None:
        # Success clears ip+account (not global: other attackers may be active).
        self._failures.pop(f"ip:{client_ip}", None)
        self._failures.pop(f"acct:{(username or '').lower()}", None)

    def _create_session_locked(self, username: str, client_ip: str, user_agent: str, now: float) -> dict[str, Any]:
        # Cap concurrent sessions per user, evicting the oldest.
        mine = sorted(
            (k for k, s in self._sessions.items() if s.get("username") == username),
            key=lambda k: self._sessions[k]["created_at"],
        )
        while len(mine) >= self.MAX_SESSIONS_PER_USER:
            self._sessions.pop(mine.pop(0), None)
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        self._sessions[token_hash] = {
            "sid_id": token_hash[:12],
            "username": username,
            "csrf_token": csrf,
            "created_at": now,
            "last_seen": now,
            "ip": client_ip or "127.0.0.1",
            "user_agent": sanitize_log_text(user_agent)[:160],
        }
        return {
            "sid_id": token_hash[:12],
            "session_token": token,
            "csrf_token": csrf,
            "username": username,
            "expires_in": self.idle_seconds,
        }

    def authenticate(
        self, username: str, password: str, client_ip: str, user_agent: str = ""
    ) -> tuple[bool, dict[str, Any]]:
        """Authenticate credentials with rate limiting and session creation."""
        ip_key = client_ip or "unknown"
        username = username or ""
        with self._lock:
            self._check_external_auth_change_locked()
            self._prune_sessions_locked(time.time())
            retry_after = self._rate_limit_retry_locked(username, ip_key, time.time())
            if retry_after > 0:
                self.audit_log("login_rate_limited", username, ip_key, f"retry_after={retry_after}s")
                return False, {
                    "status": 429,
                    "error": f"Too many failed login attempts. Retry in {retry_after}s.",
                    "retry_after": retry_after,
                }
            data = self._load_auth_data()
            user_rec = data.get("users", {}).get(username)
            stored_hash = user_rec.get("password_hash", "") if isinstance(user_rec, dict) else ""

        # scrypt outside the lock, with bounded concurrency (M1/H4).
        if not self._verify_semaphore.acquire(timeout=5):
            return False, {
                "status": 429,
                "error": "Too many login attempts in progress. Retry shortly.",
                "retry_after": 5,
            }
        try:
            valid = verify_password(password, stored_hash or _get_dummy_hash()) and bool(stored_hash)
            # Transparent upgrade of legacy hashes, computed outside the lock.
            upgraded_hash = hash_password(password) if valid and hash_needs_rehash(stored_hash) else ""
        finally:
            self._verify_semaphore.release()

        now = time.time()
        with self._lock:
            if not valid:
                self._record_failure_locked(username, ip_key, now)
                self.audit_log("login_failed", username, ip_key, "invalid_credentials")
                return False, {"status": 401, "error": "Invalid username or password."}
            if upgraded_hash:
                data = self._load_auth_data()
                rec = data.get("users", {}).get(username)
                if isinstance(rec, dict) and rec.get("password_hash") == stored_hash:
                    rec["password_hash"] = upgraded_hash
                    rec["updated_at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    try:
                        _atomic_write_json(self.auth_file, data, mode=0o600)
                        self._auth_file_stamp = self._stat_stamp()
                    except OSError:
                        pass
            self._clear_failures_locked(username, ip_key)
            session = self._create_session_locked(username, ip_key, user_agent, now)
            self.audit_log("login_success", username, ip_key, f"sid={session['sid_id']}")
            return True, session

    def validate_session(self, session_token: str | None, touch: bool = True) -> dict[str, Any] | None:
        """Return active session metadata for a cookie token, or None if invalid/expired."""
        if not session_token:
            return None
        token_hash = hashlib.sha256(session_token.encode("utf-8")).hexdigest()
        return self.validate_session_hash(token_hash, touch=touch)

    def validate_session_hash(self, token_hash: str | None, touch: bool = False) -> dict[str, Any] | None:
        """Validate by stored token hash (queued-job re-auth, M3)."""
        if not token_hash:
            return None
        now = time.time()
        with self._lock:
            self._check_external_auth_change_locked()
            self._prune_sessions_locked(now)
            sess = self._sessions.get(token_hash)
            if not sess:
                return None
            if touch:
                sess["last_seen"] = now
            return dict(sess)

    @staticmethod
    def verify_csrf(session: dict[str, Any] | None, header_token: str | None) -> bool:
        """Constant-time CSRF header token check (non-ASCII safe, M10)."""
        if not session or not header_token:
            return False
        expected = session.get("csrf_token", "")
        if not expected:
            return False
        return hmac.compare_digest(
            str(expected).encode("utf-8"), str(header_token).encode("utf-8")
        )

    def logout(self, session_token: str | None, client_ip: str = "") -> bool:
        """Invalidate the given session token."""
        if not session_token:
            return False
        token_hash = hashlib.sha256(session_token.encode("utf-8")).hexdigest()
        with self._lock:
            removed = self._sessions.pop(token_hash, None)
            if removed:
                self.audit_log("logout", removed.get("username", ""), client_ip, f"sid={removed.get('sid_id', '')}")
                return True
            return False

    def revoke_all_sessions(self, reason: str = "") -> int:
        with self._lock:
            count = len(self._sessions)
            self._sessions.clear()
            if count:
                self.audit_log("sessions_revoked_all", "system", "-", reason)
            return count

    def change_password(
        self,
        username: str,
        current_password: str,
        new_password: str,
        current_token: str,
        client_ip: str = "",
        user_agent: str = "",
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """Verify current password, update hash, revoke all sessions, and issue rotated session."""
        ok_p, msg_p = validate_strong_password(new_password)
        if not ok_p:
            return False, msg_p, None
        if new_password == current_password:
            return False, "New password must differ from the current password.", None

        ip_key = client_ip or "unknown"
        with self._lock:
            # Rate-limit current-password guessing too (M1).
            retry_after = self._rate_limit_retry_locked(username, ip_key, time.time())
            if retry_after > 0:
                self.audit_log("password_change_rate_limited", username, ip_key)
                return False, f"Too many failed attempts. Retry in {retry_after}s.", None
            data = self._load_auth_data()
            user_rec = data.get("users", {}).get(username)
            stored_hash = user_rec.get("password_hash", "") if isinstance(user_rec, dict) else ""

        if not self._verify_semaphore.acquire(timeout=5):
            return False, "Too many attempts in progress. Retry shortly.", None
        try:
            valid = bool(stored_hash) and verify_password(current_password, stored_hash)
            new_hash = hash_password(new_password) if valid else ""
        finally:
            self._verify_semaphore.release()

        now = time.time()
        with self._lock:
            if not valid:
                self._record_failure_locked(username, ip_key, now)
                self.audit_log("password_change_failed", username, ip_key, "bad_current_password")
                return False, "Current password is incorrect.", None
            data = self._load_auth_data()
            user_rec = data.get("users", {}).get(username)
            if not isinstance(user_rec, dict) or user_rec.get("password_hash") != stored_hash:
                return False, "Credentials changed concurrently; please sign in again.", None
            user_rec["password_hash"] = new_hash
            user_rec["updated_at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            _atomic_write_json(self.auth_file, data, mode=0o600)
            self._auth_file_stamp = self._stat_stamp()
            self._clear_failures_locked(username, ip_key)

            # Rotate active session and drop all other active sessions for this user.
            for k in [k for k, v in self._sessions.items() if v.get("username") == username]:
                self._sessions.pop(k, None)
            rotated = self._create_session_locked(username, client_ip, user_agent, now)
            self.audit_log("password_changed", username, client_ip, "sessions_rotated")
            return True, "Password updated and sessions rotated.", rotated

    def list_sessions(
        self, current_token: str | None, username: str | None = None
    ) -> list[dict[str, Any]]:
        """List the caller's own active sessions (scoped, M9)."""
        cur_hash = hashlib.sha256(current_token.encode("utf-8")).hexdigest() if current_token else ""
        now = time.time()
        with self._lock:
            self._check_external_auth_change_locked()
            self._prune_sessions_locked(now)
            owner = username
            if owner is None and cur_hash in self._sessions:
                owner = self._sessions[cur_hash].get("username")
            if not owner:
                return []
            out: list[dict[str, Any]] = []
            for th, s in self._sessions.items():
                if s.get("username") != owner:
                    continue
                out.append(
                    {
                        "sid": s["sid_id"],
                        "username": s["username"],
                        "ip": s["ip"],
                        "user_agent": s["user_agent"],
                        "created_at": dt.datetime.fromtimestamp(s["created_at"], dt.timezone.utc).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        ),
                        "last_seen": dt.datetime.fromtimestamp(s["last_seen"], dt.timezone.utc).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        ),
                        "current": hmac.compare_digest(th, cur_hash) if cur_hash else False,
                    }
                )
            out.sort(key=lambda item: (not item["current"], item["last_seen"]), reverse=False)
            return out

    def set_idle_minutes(self, idle_minutes: int) -> int:
        """Update idle session timeout dynamically without dropping active sessions."""
        clamped = max(5, min(1440, int(idle_minutes)))
        with self._lock:
            self.idle_seconds = clamped * 60
        return clamped

    def revoke_other_sessions(self, current_token: str, username: str, client_ip: str = "") -> int:
        """Revoke all sessions belonging to username except current_token."""
        cur_hash = hashlib.sha256(current_token.encode("utf-8")).hexdigest()
        with self._lock:
            to_drop = [
                k for k, s in self._sessions.items() if s.get("username") == username and not hmac.compare_digest(k, cur_hash)
            ]
            for k in to_drop:
                self._sessions.pop(k, None)
            self.audit_log("sessions_revoked_others", username, client_ip, f"count={len(to_drop)}")
            return len(to_drop)


def _cli_main(argv: list[str]) -> int:
    if len(argv) < 4 or argv[1] not in ("init-admin", "set-password"):
        print("Usage: python3 -m webpanel.auth <init-admin|set-password> <auth_file> <username>", file=sys.stderr)
        return 2
    action, auth_file, username = argv[1], argv[2], argv[3]
    pw_line = sys.stdin.readline().rstrip("\r\n")
    store = AuthStore(auth_file=auth_file, audit_log_file=os.path.join(os.path.dirname(auth_file), "audit.log"))
    overwrite = action == "set-password"
    ok, msg = store.set_user_password(username, pw_line, overwrite=overwrite)
    if not ok:
        print(f"ERROR: {msg}", file=sys.stderr)
        return 1
    print(msg)
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main(sys.argv))
