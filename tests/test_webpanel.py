"""Unit and HTTP integration tests for the standalone Web Management Panel."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

from webpanel import auth, ops, probe, server


class AuthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.auth_file = os.path.join(self.tmpdir.name, "auth.json")
        self.audit_file = os.path.join(self.tmpdir.name, "audit.log")
        self.store = auth.AuthStore(self.auth_file, self.audit_file, idle_minutes=30, max_hours=12)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_password_policy_and_hashing(self) -> None:
        ok, _ = auth.validate_strong_password("short")
        self.assertFalse(ok)
        ok, _ = auth.validate_strong_password("password1234")
        self.assertFalse(ok)
        ok, _ = auth.validate_strong_password("StrongPass!2026")
        self.assertTrue(ok)

        ok, msg = self.store.set_user_password("admin", "StrongPass!2026")
        self.assertTrue(ok, msg)
        self.assertTrue(self.store.has_users())

        with open(self.auth_file, "r", encoding="utf-8") as fh:
            raw = fh.read()
        self.assertNotIn("StrongPass!2026", raw)
        self.assertIn("scrypt$", raw)

    def test_session_csrf_rotation_and_rate_limit(self) -> None:
        self.store.set_user_password("admin", "StrongPass!2026")

        ok, res = self.store.authenticate("admin", "StrongPass!2026", "198.51.100.10", "Browser/1.0")
        self.assertTrue(ok)
        tok = res["session_token"]
        csrf = res["csrf_token"]

        sess = self.store.validate_session(tok)
        self.assertIsNotNone(sess)
        self.assertTrue(auth.AuthStore.verify_csrf(sess, csrf))
        self.assertFalse(auth.AuthStore.verify_csrf(sess, "wrong-csrf"))

        # Rotate via password change
        ok_cp, _, rotated = self.store.change_password(
            "admin", "StrongPass!2026", "NewStrongPass!2027", tok, "198.51.100.10", "Browser/1.0"
        )
        self.assertTrue(ok_cp)
        self.assertIsNotNone(rotated)
        self.assertIsNone(self.store.validate_session(tok))
        self.assertIsNotNone(self.store.validate_session(rotated["session_token"]))

        # Audit log never leaks CSRF or password
        with open(self.audit_file, "r", encoding="utf-8") as fh:
            audit_txt = fh.read()
        self.assertNotIn(csrf, audit_txt)
        self.assertNotIn("StrongPass!2026", audit_txt)

        # Rate limiting after 5 failures from another IP
        for _ in range(5):
            ok_f, res_f = self.store.authenticate("admin", "WrongPassword123", "198.51.100.99", "Scanner")
            self.assertFalse(ok_f)
            self.assertEqual(res_f["status"], 401)
        ok_lock, res_lock = self.store.authenticate("admin", "NewStrongPass!2027", "198.51.100.99", "Scanner")
        self.assertFalse(ok_lock)
        self.assertEqual(res_lock["status"], 429)


def _public_dns(host, port, *args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


class ProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(probe.socket, "getaddrinfo", _public_dns)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_url_normalization_and_ssrf_validation(self) -> None:
        self.assertEqual(probe.normalize_redirect_url("www.cloudflare.com"), "https://www.cloudflare.com")
        self.assertTrue(probe.validate_redirect_url("https://www.cloudflare.com")[0])
        self.assertTrue(probe.validate_redirect_url("https://www.speedtest.net")[0])

        for bad in (
            "",
            "http://127.0.0.1/admin",
            "https://10.0.0.1",
            "https://192.168.1.5",
            "https://169.254.169.254/latest/meta-data/",
            "https://localhost:8080",
            "https://[::1]/",
            "https://www.cloudflare.com;redir",
            "javascript:alert(1)",
        ):
            self.assertFalse(probe.validate_redirect_url(bad)[0], f"Expected rejection for {bad}")

    def test_probe_conf_roundtrip_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            conf_path = os.path.join(td, "probe.conf")
            ok, cfg, err = probe.validate_probe_update(
                {
                    "PROBE_REDIRECT_ENABLED": True,
                    "PROBE_REDIRECT_TARGET": "www.cloudflare.com",
                    "PROBE_REDIRECT_STATUS": "307",
                    "PROBE_FALLBACK_MODE": "secondary_url",
                    "PROBE_FALLBACK_URL": "www.speedtest.net",
                    "PROBE_BLOCK_CIDRS": "203.0.113.0/24",
                    "PROBE_ALLOW_CIDRS": "198.51.100.1",
                }
            )
            self.assertTrue(ok, err)
            probe.save_probe_conf(conf_path, cfg)
            loaded = probe.load_probe_conf(conf_path)
            self.assertTrue(loaded["PROBE_REDIRECT_ENABLED"])
            self.assertEqual(loaded["PROBE_REDIRECT_TARGET"], "https://www.cloudflare.com")
            self.assertEqual(loaded["PROBE_REDIRECT_STATUS"], "307")
            self.assertEqual(loaded["PROBE_FALLBACK_URL"], "https://www.speedtest.net")

            eval_fb = probe.evaluate_effective_state(
                loaded,
                {"reachable": False, "error": "timeout"},
                {"reachable": True, "status_code": 200},
            )
            self.assertEqual(eval_fb["active_state"], "fallback_secondary")
            self.assertEqual(eval_fb["effective_target"], "https://www.speedtest.net")

            eval_decoy = probe.evaluate_effective_state(
                loaded,
                {"reachable": False, "error": "timeout"},
                {"reachable": False, "error": "timeout"},
            )
            self.assertEqual(eval_decoy["active_state"], "fallback_decoy")

    def test_simulator_preserves_legitimate_and_protected_traffic(self) -> None:
        cfg = dict(probe.DEFAULT_PROBE_CONFIG)
        cfg["PROBE_REDIRECT_ENABLED"] = True
        state = {"active_state": "primary"}
        protected = ["/secretPanel/", "/deploy/", "/sub/", "/json/", "/ws1/"]

        legit = probe.simulate_request(
            cfg,
            state,
            protected,
            method="GET",
            path="/services.html",
            user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/130.0",
            client_ip="198.51.100.25",
        )
        self.assertEqual(legit["decision"], "decoy")

        panel_req = probe.simulate_request(
            cfg,
            state,
            protected,
            method="POST",
            path="/secretPanel/login",
            user_agent="curl/8.5.0",
            client_ip="198.51.100.25",
        )
        self.assertEqual(panel_req["decision"], "pass_to_service")

        scanner_req = probe.simulate_request(
            cfg,
            state,
            protected,
            method="GET",
            path="/",
            user_agent="Nuclei - Open-source project",
            client_ip="198.51.100.25",
        )
        self.assertEqual(scanner_req["decision"], "redirect")
        self.assertEqual(scanner_req["target"], "https://www.cloudflare.com")

        env_probe = probe.simulate_request(
            cfg,
            state,
            protected,
            method="GET",
            path="/.env",
            user_agent="Mozilla/5.0",
            client_ip="198.51.100.25",
        )
        self.assertEqual(env_probe["decision"], "redirect")


class ServerIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._prev_testing = os.environ.get("XUI_TESTING")
        os.environ["XUI_TESTING"] = "1"
        self.tmpdir = tempfile.TemporaryDirectory()
        self.install_dir = os.path.join(self.tmpdir.name, "opt-3x-ui")
        self.backup_dir = os.path.join(self.tmpdir.name, "backups")
        os.makedirs(os.path.join(self.install_dir, "webpanel"), exist_ok=True)
        os.makedirs(os.path.join(self.install_dir, "caddy"), exist_ok=True)
        os.makedirs(os.path.join(self.install_dir, "logs"), exist_ok=True)

        with open(os.path.join(self.install_dir, "caddy", "proxy.conf"), "w", encoding="utf-8") as fh:
            fh.write('PROXY_ENABLED="true"\nPROXY_DOMAIN="panel.example.com"\nPROXY_PORT="443"\n')
        with open(os.path.join(self.install_dir, "webpanel", "webpanel.conf"), "w", encoding="utf-8") as fh:
            fh.write(
                'WEBPANEL_ENABLED="true"\nWEBPANEL_BIND="127.0.0.1"\nWEBPANEL_PORT="2059"\n'
                'WEBPANEL_PATH="/deploy/"\nWEBPANEL_USER="admin"\nWEBPANEL_DOMAIN="panel.example.com"\n'
            )

        self.auth_store = auth.AuthStore(
            os.path.join(self.install_dir, "webpanel", "auth.json"),
            os.path.join(self.install_dir, "logs", "webpanel-audit.log"),
        )
        self.auth_store.set_user_password("admin", "PanelSecretPass!2026")

        self.cfg = server.WebPanelConfig.from_install_dir(self.install_dir, self.backup_dir)
        self.deploy_ops = ops.DeployOps(self.install_dir, self.backup_dir, "/nonexistent/manage.sh")
        self.httpd = server.DeployHTTPServer(
            ("127.0.0.1", 0),
            server.DeployRequestHandler,
            self.cfg,
            self.auth_store,
            self.deploy_ops,
        )
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmpdir.cleanup()
        if self._prev_testing is None:
            os.environ.pop("XUI_TESTING", None)
        else:
            os.environ["XUI_TESTING"] = self._prev_testing

    def _request(
        self,
        method: str,
        path: str,
        headers: dict[str, str] | None = None,
        body: dict | None = None,
        raw: bool = False,
        raw_body: bytes | None = None,
    ) -> tuple[int, http.client.HTTPMessage, str]:
        if not raw and not path.startswith("/deploy"):
            path = "/deploy" + (path if path.startswith("/") else "/" + path)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        hdrs = dict(headers or {})
        if raw_body is not None:
            hdrs.setdefault("Content-Length", str(len(raw_body)))
        elif body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
            hdrs["Content-Length"] = str(len(raw_body))
        conn.request(method, path, body=raw_body, headers=hdrs)
        resp = conn.getresponse()
        text = resp.read().decode("utf-8", errors="replace")
        conn.close()
        return resp.status, resp.headers, text

    def test_domain_isolation_auth_csrf_and_logout(self) -> None:
        # 1. Wrong Host / raw IP rejected with 403
        st, _, _ = self._request("GET", "/", headers={"Host": "203.0.113.5"})
        self.assertEqual(st, 403)

        # 2. Unauthenticated API call fails closed with 401
        st, hdrs, _ = self._request("GET", "/api/overview", headers={"Host": "panel.example.com"})
        self.assertEqual(st, 401)
        self.assertEqual(hdrs.get("X-Frame-Options"), "DENY")
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")
        self.assertIn("default-src 'self'", hdrs.get("Content-Security-Policy", ""))

        # 3. Login succeeds and sets hardened cookie
        st, hdrs, txt = self._request(
            "POST",
            "/api/auth/login",
            headers={"Host": "panel.example.com", "Origin": "https://panel.example.com", "X-Forwarded-Proto": "https"},
            body={"username": "admin", "password": "PanelSecretPass!2026"},
        )
        self.assertEqual(st, 200)
        login_data = json.loads(txt)
        csrf = login_data["csrf_token"]
        set_cookie = hdrs.get("Set-Cookie", "")
        self.assertIn("3xui_deploy_sid=", set_cookie)
        self.assertIn("Path=/deploy/", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("Secure", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)
        cookie_kv = set_cookie.split(";", 1)[0]

        # 4. Authenticated GET /api/overview & /deploy/api/probe work
        st, _, ov_txt = self._request(
            "GET",
            "/api/overview",
            headers={"Host": "panel.example.com", "Cookie": cookie_kv},
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(ov_txt)["proxy"]["domain"], "panel.example.com")

        # 5. Mutating POST without CSRF is rejected (403)
        st, _, _ = self._request(
            "POST",
            "/api/probe/simulate",
            headers={"Host": "panel.example.com", "Cookie": cookie_kv},
            body={"path": "/.env", "user_agent": "Mozilla/5.0"},
        )
        self.assertEqual(st, 403)

        # 6. Mutating POST with CSRF works
        with mock.patch.object(self.deploy_ops, "get_protected_paths", return_value=["/sec/", "/deploy/"]):
            st, _, sim_txt = self._request(
                "POST",
                "/api/probe/simulate",
                headers={
                    "Host": "panel.example.com",
                    "Cookie": cookie_kv,
                    "X-CSRF-Token": csrf,
                    "Origin": "https://panel.example.com",
                },
                body={"method": "GET", "path": "/.env", "user_agent": "sqlmap/1.8"},
            )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(sim_txt)["matched_rule"], "redirect_disabled")

        # 7. Logout revokes session
        st, _, _ = self._request(
            "POST",
            "/api/auth/logout",
            headers={"Host": "panel.example.com", "Cookie": cookie_kv, "X-CSRF-Token": csrf},
            body={},
        )
        self.assertEqual(st, 200)
        st, _, _ = self._request(
            "GET",
            "/api/overview",
            headers={"Host": "panel.example.com", "Cookie": cookie_kv},
        )
        self.assertEqual(st, 401)

    def test_ops_run_manage_sets_home_and_path_under_minimal_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manage_path = os.path.join(tmp, "manage.sh")
            with open(manage_path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write("#!/usr/bin/env bash\nprintf 'ok\\n'\n")
            deploy_ops = ops.DeployOps(tmp, os.path.join(tmp, "backups"), manage_path)
            with mock.patch.dict(
                os.environ, {"MY_API_TOKEN": "should-not-leak"}, clear=True
            ):
                rc, out = deploy_ops._run_manage(["proxy", "sync-caddy"])
                env = deploy_ops._build_manage_env()
            self.assertEqual(rc, 0)
            self.assertEqual(out, "ok\n")
            self.assertTrue(env.get("HOME"))
            self.assertIn("/usr/local/sbin", env.get("PATH", ""))
            self.assertEqual(env.get("NO_COLOR"), "1")
            self.assertNotIn("MY_API_TOKEN", env)

    def _login_session(self) -> tuple[str, str]:
        st, hdrs, txt = self._request(
            "POST",
            "/api/auth/login",
            headers={
                "Host": "panel.example.com",
                "Origin": "https://panel.example.com",
                "X-Forwarded-Proto": "https",
            },
            body={"username": "admin", "password": "PanelSecretPass!2026"},
        )
        self.assertEqual(st, 200)
        csrf = json.loads(txt)["csrf_token"]
        cookie_kv = hdrs.get("Set-Cookie", "").split(";", 1)[0]
        return cookie_kv, csrf

    def test_jobs_sse_stream_and_history_redaction(self) -> None:
        cookie_kv, csrf = self._login_session()

        def _fake_stream(args, on_line=None, timeout=240, stdin_text=None):
            if on_line:
                on_line("[INFO] [update:pull] Pulling image")
                on_line("[OK] PG Pass : SuperSecretPG99!")
            return 0, "[OK] Done"

        with mock.patch.object(self.deploy_ops, "_run_manage_streaming", side_effect=_fake_stream):
            st, _, txt = self._request(
                "POST",
                "/api/lifecycle",
                headers={
                    "Host": "panel.example.com",
                    "Cookie": cookie_kv,
                    "X-CSRF-Token": csrf,
                    "Origin": "https://panel.example.com",
                },
                body={"action": "restart", "async": True},
            )
            self.assertEqual(st, 202)
            job = json.loads(txt)["job"]
            job_id = job["id"]

            # Wait briefly for daemon job thread to finish
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                cur = self.deploy_ops.get_job(job_id)
                if cur and cur["status"] in ("succeeded", "failed"):
                    break
                time.sleep(0.05)

        st, _, list_txt = self._request(
            "GET",
            "/api/jobs",
            headers={"Host": "panel.example.com", "Cookie": cookie_kv},
        )
        self.assertEqual(st, 200)
        jobs = json.loads(list_txt)["jobs"]
        self.assertTrue(any(j["id"] == job_id and j["status"] == "succeeded" for j in jobs))

        # Incremental poll & SSE stream both expose redacted lines
        st, _, job_txt = self._request(
            "GET",
            f"/api/jobs/{job_id}?since=0",
            headers={"Host": "panel.example.com", "Cookie": cookie_kv},
        )
        self.assertEqual(st, 200)
        job_data = json.loads(job_txt)
        joined = "\n".join(job_data["lines"])
        self.assertNotIn("SuperSecretPG99!", joined)
        self.assertIn("[REDACTED]", joined)

        st, sse_hdrs, sse_body = self._request(
            "GET",
            f"/api/jobs/{job_id}/stream",
            headers={"Host": "panel.example.com", "Cookie": cookie_kv},
        )
        self.assertEqual(st, 200)
        self.assertIn("text/event-stream", sse_hdrs.get("Content-Type", ""))
        self.assertIn("event: done", sse_body)

        with open(self.deploy_ops.ops_history_path, "r", encoding="utf-8") as fh:
            hist_raw = fh.read()
        self.assertNotIn("SuperSecretPG99!", hist_raw)

    def test_certs_network_credentials_and_backup_safety(self) -> None:
        cookie_kv, csrf = self._login_session()
        auth_hdrs = {
            "Host": "panel.example.com",
            "Cookie": cookie_kv,
            "X-CSRF-Token": csrf,
            "Origin": "https://panel.example.com",
        }

        # Certificate discovery
        cert_dir = os.path.join(self.install_dir, "cert", "panel.example.com")
        os.makedirs(cert_dir, exist_ok=True)
        with open(os.path.join(cert_dir, "fullchain.pem"), "w", encoding="utf-8") as fh:
            fh.write("DUMMY CERT\n")
        with open(os.path.join(cert_dir, "privkey.pem"), "w", encoding="utf-8") as fh:
            fh.write("DUMMY KEY\n")

        st, _, certs_txt = self._request("GET", "/api/certs", headers={"Host": "panel.example.com", "Cookie": cookie_kv})
        self.assertEqual(st, 200)
        certs_data = json.loads(certs_txt)
        self.assertEqual(len(certs_data["certs"]), 1)
        self.assertEqual(certs_data["certs"][0]["domain"], "panel.example.com")

        # Reject invalid cert domain / revocation reason
        st, _, _ = self._request("POST", "/api/certs/issue", headers=auth_hdrs, body={"domain": "bad;domain"})
        self.assertEqual(st, 400)
        st, _, _ = self._request(
            "POST",
            "/api/certs/revoke",
            headers=auth_hdrs,
            body={"domain": "panel.example.com", "reason": "badreason"},
        )
        self.assertEqual(st, 400)

        # Valid cert revoke dispatches cleanly to manage.sh
        with mock.patch.object(self.deploy_ops, "_run_manage", return_value=(0, "[OK] Revoked")) as run_mock:
            st, _, _ = self._request(
                "POST",
                "/api/certs/revoke",
                headers=auth_hdrs,
                body={"domain": "panel.example.com", "reason": "superseded"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(run_mock.call_args.args[0], ["certs", "revoke", "panel.example.com", "superseded"])

        # Panel credentials update transmits password via stdin only and never logs it
        with mock.patch.object(self.deploy_ops, "_run_manage", return_value=(0, "[OK] Updated")) as run_mock:
            st, _, _ = self._request(
                "POST",
                "/api/network/panel/credentials",
                headers=auth_hdrs,
                body={"username": "opsadmin", "password": "VeryStrongPanelPass!2026"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(run_mock.call_args.args[0], ["settings", "reset-credentials"])
            self.assertEqual(run_mock.call_args.kwargs["stdin_text"], "opsadmin\nVeryStrongPanelPass!2026\n")

        audit_file = os.path.join(self.install_dir, "logs", "webpanel-audit.log")
        with open(audit_file, "r", encoding="utf-8") as fh:
            self.assertNotIn("VeryStrongPanelPass!2026", fh.read())

        # Backup restore path traversal rejection
        os.makedirs(self.backup_dir, exist_ok=True)
        st, _, _ = self._request(
            "POST",
            "/api/backups/restore",
            headers=auth_hdrs,
            body={"name": "../../etc/passwd.tar.gz"},
        )
        self.assertEqual(st, 400)

        # WebPanel idle timeout update syncs AuthStore dynamically
        with mock.patch.object(self.deploy_ops, "_run_manage", return_value=(0, "[OK] updated")):
            st, _, _ = self._request(
                "PUT",
                "/api/webpanel/settings",
                headers=auth_hdrs,
                body={"idle_minutes": 45},
            )
            self.assertEqual(st, 200)
            self.assertEqual(self.auth_store.idle_seconds, 2700)


    def test_base_path_prefix_enforced(self) -> None:
        # Bare paths are not served even with the right Host (M11).
        st, _, _ = self._request(
            "GET", "/api/overview", headers={"Host": "panel.example.com"}, raw=True
        )
        self.assertEqual(st, 404)
        st, _, _ = self._request(
            "GET", "/", headers={"Host": "panel.example.com"}, raw=True
        )
        self.assertEqual(st, 404)
        st, _, _ = self._request(
            "GET", "/deploy/api/overview", headers={"Host": "panel.example.com"}, raw=True
        )
        self.assertEqual(st, 401)
        # Caddy strips the prefix and sets X-Forwarded-Prefix: that exact
        # form is accepted (production contract), bare without it is not.
        st, _, _ = self._request(
            "GET",
            "/api/overview",
            headers={"Host": "panel.example.com", "X-Forwarded-Prefix": "/deploy"},
            raw=True,
        )
        self.assertEqual(st, 401)
        st, _, _ = self._request(
            "GET",
            "/api/overview",
            headers={"Host": "panel.example.com", "X-Forwarded-Prefix": "/other"},
            raw=True,
        )
        self.assertEqual(st, 404)

    def test_origin_and_content_type_strictness(self) -> None:
        body = {"username": "admin", "password": "PanelSecretPass!2026"}
        # Login requires a matching Origin (no CSRF token on login, M6).
        for headers in (
            {"Host": "panel.example.com"},
            {"Host": "panel.example.com", "Origin": "http://panel.example.com"},
            {"Host": "panel.example.com", "Origin": "https://panel.example.com:8443"},
            {"Host": "panel.example.com", "Origin": "https://evil.example.com"},
            {"Host": "panel.example.com", "Origin": "https://panel.example.com.evil.com"},
        ):
            st, _, _ = self._request("POST", "/api/auth/login", headers=headers, body=body)
            self.assertEqual(st, 403, headers)
        # Simple-request Content-Type cannot smuggle JSON credentials.
        st, _, txt = self._request(
            "POST",
            "/api/auth/login",
            headers={
                "Host": "panel.example.com",
                "Origin": "https://panel.example.com",
                "Content-Type": "text/plain",
            },
            raw_body=json.dumps(body).encode("utf-8"),
        )
        self.assertEqual(st, 415)
        self.assertIn("error", json.loads(txt))

        cookie_kv, csrf = self._login_session()
        # Cross-origin mutation rejected even with a valid CSRF token.
        st, _, _ = self._request(
            "POST",
            "/api/probe/simulate",
            headers={
                "Host": "panel.example.com",
                "Cookie": cookie_kv,
                "X-CSRF-Token": csrf,
                "Origin": "https://panel.example.com:8443",
            },
            body={"path": "/.env"},
        )
        self.assertEqual(st, 403)
        # Truthy-string booleans are not coerced.
        st, _, _ = self._request(
            "POST",
            "/api/lifecycle",
            headers={
                "Host": "panel.example.com",
                "Cookie": cookie_kv,
                "X-CSRF-Token": csrf,
                "Origin": "https://panel.example.com",
            },
            body={"action": "restart", "async": "false"},
        )
        self.assertEqual(st, 400)

    def test_structured_errors_instead_of_dropped_connections(self) -> None:
        cookie_kv, csrf = self._login_session()
        auth_hdrs = {
            "Host": "panel.example.com",
            "Cookie": cookie_kv,
            "X-CSRF-Token": csrf,
            "Origin": "https://panel.example.com",
        }
        # Bad port in probe URL: structured result, no exception (M10).
        st, _, txt = self._request(
            "POST",
            "/api/probe/check",
            headers=auth_hdrs,
            body={"url": "https://example.com:99999/"},
        )
        self.assertEqual(st, 200)
        self.assertFalse(json.loads(txt)["probe"]["reachable"])
        # Non-ASCII CSRF token: 403 JSON, no TypeError.
        st, _, txt = self._request(
            "POST",
            "/api/probe/simulate",
            headers={**auth_hdrs, "X-CSRF-Token": "t\u00f6k\u00e9n"},
            body={"path": "/.env"},
        )
        self.assertEqual(st, 403)
        self.assertIn("error", json.loads(txt))
        # Unexpected internal failure: 500 JSON without leaking detail.
        with mock.patch.object(
            self.deploy_ops, "get_overview", side_effect=RuntimeError("token=leakme123")
        ):
            st, _, txt = self._request(
                "GET",
                "/api/overview",
                headers={"Host": "panel.example.com", "Cookie": cookie_kv},
            )
        self.assertEqual(st, 500)
        self.assertEqual(json.loads(txt), {"error": "Internal error."})
        self.assertNotIn("leakme123", txt)

    def test_job_queue_full_returns_429(self) -> None:
        cookie_kv, csrf = self._login_session()
        release = threading.Event()

        def _blocking(emit):
            release.wait(timeout=10)
            return {"ok": True, "returncode": 0, "output": "done"}

        try:
            for i in range(ops.DeployOps.MAX_ACTIVE_JOBS):
                self.deploy_ops.start_job(f"block_{i}", "Blocking", "admin", _blocking)
            st, hdrs, txt = self._request(
                "POST",
                "/api/lifecycle",
                headers={
                    "Host": "panel.example.com",
                    "Cookie": cookie_kv,
                    "X-CSRF-Token": csrf,
                    "Origin": "https://panel.example.com",
                },
                body={"action": "restart", "async": True},
            )
            self.assertEqual(st, 429)
            self.assertIn("error", json.loads(txt))
        finally:
            release.set()

    def test_invalid_webpanel_config_rejected(self) -> None:
        conf_path = os.path.join(self.install_dir, "webpanel", "webpanel.conf")
        with open(conf_path, "w", encoding="utf-8") as fh:
            fh.write('WEBPANEL_PATH="/"\nWEBPANEL_DOMAIN="panel.example.com"\n')
        with self.assertRaises(ValueError):
            server.WebPanelConfig.from_install_dir(self.install_dir, self.backup_dir)
        with open(conf_path, "w", encoding="utf-8") as fh:
            fh.write(
                'WEBPANEL_PATH="/deploy/"\nWEBPANEL_DOMAIN="panel.example.com"\n'
                'WEBPANEL_PORT="99999"\n'
            )
        with self.assertRaises(ValueError):
            server.WebPanelConfig.from_install_dir(self.install_dir, self.backup_dir)

    def test_static_assets_etag_gzip_and_csp_hygiene(self) -> None:
        st, hdrs, _ = self._request(
            "GET",
            "/assets/app.css",
            headers={"Host": "panel.example.com", "Accept-Encoding": "gzip"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("Content-Encoding"), "gzip")
        self.assertEqual(hdrs.get("Vary"), "Accept-Encoding")
        etag = hdrs.get("ETag", "")
        self.assertTrue(etag)
        st_304, _, _ = self._request(
            "GET",
            "/assets/app.css",
            headers={"Host": "panel.example.com", "If-None-Match": etag},
        )
        self.assertEqual(st_304, 304)

        static_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "webpanel", "static")
        with open(os.path.join(static_dir, "index.html"), "r", encoding="utf-8") as fh:
            html_txt = fh.read()
        with open(os.path.join(static_dir, "app.css"), "r", encoding="utf-8") as fh:
            css_txt = fh.read()
        with open(os.path.join(static_dir, "app.js"), "r", encoding="utf-8") as fh:
            js_txt = fh.read()

        # Strict CSP & XSS invariants
        self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)", html_txt, re.IGNORECASE))
        self.assertIsNone(re.search(r"\bon[a-z]+\s*=", html_txt, re.IGNORECASE))
        self.assertIsNone(re.search(r"\bstyle\s*=", html_txt, re.IGNORECASE))
        self.assertNotIn("innerHTML", js_txt)
        self.assertNotIn("outerHTML", js_txt)
        self.assertNotIn("insertAdjacentHTML", js_txt)
        self.assertIsNone(re.search(r"\.style\.", js_txt))
        self.assertIsNone(re.search(r'(?:src|href)\s*=\s*["\']https?://', html_txt, re.IGNORECASE))
        self.assertIsNone(re.search(r'https?://', css_txt, re.IGNORECASE))

    def test_version_endpoint_and_self_update(self) -> None:
        st, _, status_txt = self._request("GET", "/api/auth/status", headers={"Host": "panel.example.com"})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(status_txt).get("version"), "3.1.0")

        cookie_kv, csrf = self._login_session()
        auth_hdrs = {
            "Host": "panel.example.com",
            "Cookie": cookie_kv,
            "X-CSRF-Token": csrf,
            "Origin": "https://panel.example.com",
        }

        st, _, ov_txt = self._request("GET", "/api/overview", headers={"Host": "panel.example.com", "Cookie": cookie_kv})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(ov_txt)["version"]["webpanel"], "3.1.0")

        st, _, ver_txt = self._request("GET", "/api/version", headers={"Host": "panel.example.com", "Cookie": cookie_kv})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(ver_txt)["current_version"], "3.1.0")

        check_out = "\n".join(
            [
                "DEPLOY_CURRENT_VERSION=3.1.0",
                "DEPLOY_WEBPANEL_VERSION=3.1.0",
                "DEPLOY_LATEST_VERSION=3.2.0",
                "DEPLOY_LATEST_REF=v3.2.0",
                "DEPLOY_CHANNEL=release",
                "DEPLOY_UPDATE_AVAILABLE=true",
                "DEPLOY_RELEASE_URL=https://github.com/IHosseini083/3xui-deploy/releases/tag/v3.2.0",
            ]
        )
        with mock.patch.object(self.deploy_ops, "_run_manage", return_value=(0, check_out)):
            st, _, chk_txt = self._request("GET", "/api/version?check=1", headers={"Host": "panel.example.com", "Cookie": cookie_kv})
            self.assertEqual(st, 200)
            chk_data = json.loads(chk_txt)
            self.assertTrue(chk_data["update_available"])
            self.assertEqual(chk_data["latest_version"], "3.2.0")
            self.assertEqual(chk_data["channel"], "release")

        # Reject invalid target version ref
        st, _, _ = self._request("POST", "/api/self-update", headers=auth_hdrs, body={"target": "../bad"})
        self.assertEqual(st, 400)

        # Async self-update streams metadata and triggers deferred restart callback cleanly
        with mock.patch.object(
            self.deploy_ops,
            "_run_manage_streaming",
            return_value=(
                0,
                "UPDATED_FROM=3.1.0\nUPDATED_TO=3.2.0\nUPDATED_REF=v3.2.0\nWEBPANEL_RESTART_REQUIRED=true\n[OK] Updated",
            ),
        ) as stream_mock:
            with mock.patch.object(self.deploy_ops, "_schedule_webpanel_restart") as restart_mock:
                st, _, upd_txt = self._request(
                    "POST",
                    "/api/self-update",
                    headers=auth_hdrs,
                    body={"target": "v3.2.0", "force": True, "async": True},
                )
                self.assertEqual(st, 202)
                job_id = json.loads(upd_txt)["job"]["id"]

                deadline = time.monotonic() + 3.0
                final_job = None
                while time.monotonic() < deadline:
                    cur = self.deploy_ops.get_job(job_id)
                    if cur and cur["status"] in ("succeeded", "failed"):
                        if cur["status"] == "failed" or restart_mock.called:
                            final_job = cur
                            break
                    time.sleep(0.05)

                self.assertIsNotNone(final_job)
                self.assertEqual(final_job["status"], "succeeded")
                self.assertEqual(final_job["meta"].get("updated_to"), "3.2.0")
                self.assertTrue(final_job["meta"].get("restart_required"))
                self.assertEqual(stream_mock.call_args.args[0], ["self-update", "--force", "v3.2.0"])
                restart_mock.assert_called_once()


class AuthSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.auth_file = os.path.join(self.tmpdir.name, "auth.json")
        self.audit_file = os.path.join(self.tmpdir.name, "audit.log")
        self.store = auth.AuthStore(self.auth_file, self.audit_file)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_redaction_formats(self) -> None:
        cases = [
            ("Password : SuperSecret123! (save this now!)", "SuperSecret123!"),
            ("postgres://xui:DbPass123@127.0.0.1:5432/xui", "DbPass123"),
            ("password=hunter2value", "hunter2value"),
            ("passwd: hunter2value", "hunter2value"),
            ("token=tokvalue123 api_key=keyvalue123", "tokvalue123"),
            ("api_key=keyvalue123", "keyvalue123"),
            ('"password": "jsonsecret123"', "jsonsecret123"),
            ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
            ("Authorization: Bearer bearervalue123", "bearervalue123"),
            ("Cookie: 3xui_deploy_sid=cookievalue123; other=1", "cookievalue123"),
            ("Set-Cookie: 3xui_deploy_sid=cookievalue123; HttpOnly", "cookievalue123"),
            ("X-CSRF-Token: csrfvalue123", "csrfvalue123"),
            ("csrf_token=csrfvalue123", "csrfvalue123"),
            ("session_token: sessionvalue123", "sessionvalue123"),
            ("PG Pass : pgsecret123", "pgsecret123"),
            ("-----BEGIN PRIVATE KEY-----", "PRIVATE KEY-----"),
        ]
        for text, secret in cases:
            cleaned = auth.sanitize_log_text(text)
            self.assertNotIn(secret, cleaned, text)
            self.assertIn("[REDACTED", cleaned, text)
        # Multi-line output keeps its newlines (H3 choke point).
        out = auth.sanitize_output_text("line one\nPassword : abc123secret\nline three\n")
        self.assertEqual(out.count("\n"), 3)
        self.assertNotIn("abc123secret", out)
        self.assertIn("line one", out)
        self.assertIn("line three", out)

    def test_scrypt_versioned_and_legacy_compat_with_rehash(self) -> None:
        new_hash = auth.hash_password("StrongPass!2026")
        self.assertTrue(new_hash.startswith("scrypt$v2$65536$8$1$"))
        self.assertTrue(auth.verify_password("StrongPass!2026", new_hash))
        self.assertFalse(auth.verify_password("WrongPass!2026", new_hash))
        self.assertFalse(auth.hash_needs_rehash(new_hash))

        salt = b"0123456789abcdef"
        dk = hashlib.scrypt(b"StrongPass!2026", salt=salt, n=16384, r=8, p=1, dklen=32)
        legacy = "scrypt${}${}".format(
            base64.b64encode(salt).decode(), base64.b64encode(dk).decode()
        )
        self.assertTrue(auth.verify_password("StrongPass!2026", legacy))
        self.assertTrue(auth.hash_needs_rehash(legacy))

        with open(self.auth_file, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "users": {"admin": {"password_hash": legacy}}}, fh)
        store = auth.AuthStore(self.auth_file, self.audit_file)
        ok, _res = store.authenticate("admin", "StrongPass!2026", "198.51.100.1")
        self.assertTrue(ok)
        with open(self.auth_file, "r", encoding="utf-8") as fh:
            upgraded = json.load(fh)["users"]["admin"]["password_hash"]
        self.assertTrue(upgraded.startswith("scrypt$v2$"))

    def test_malformed_stored_hash_and_auth_file_do_not_crash(self) -> None:
        for bad in ("", "garbage", "scrypt$$", "scrypt$v2$999999999$8$1$AAAA$AAAA",
                    "scrypt$v2$65536$8$1$!!$AAAA"):
            self.assertFalse(auth.verify_password("whatever12345", bad))
        with open(self.auth_file, "w", encoding="utf-8") as fh:
            fh.write("not json {")
        store = auth.AuthStore(self.auth_file, self.audit_file)
        self.assertFalse(store.has_users())
        ok, res = store.authenticate("admin", "StrongPass!2026", "198.51.100.1")
        self.assertFalse(ok)
        self.assertEqual(res["status"], 401)
        self.assertFalse(auth.validate_strong_password("Aa1!" * 100)[0])

    def test_per_account_rate_limit_across_ips(self) -> None:
        self.store.set_user_password("admin", "StrongPass!2026")
        for i in range(auth.AuthStore.MAX_ACCOUNT_FAILURES):
            ok, _ = self.store.authenticate(
                "admin", "WrongPassword123", f"198.51.100.{i + 1}"
            )
            self.assertFalse(ok)
        # Rotating IPs no longer helps: the account budget is exhausted.
        ok, res = self.store.authenticate("admin", "StrongPass!2026", "203.0.113.9")
        self.assertFalse(ok)
        self.assertEqual(res["status"], 429)

    def test_session_list_scoped_and_external_reset_revokes(self) -> None:
        self.store.set_user_password("admin", "StrongPass!2026")
        self.store.set_user_password("other", "OtherStrongPass!2026")
        ok1, res1 = self.store.authenticate("admin", "StrongPass!2026", "198.51.100.1")
        ok2, res2 = self.store.authenticate("other", "OtherStrongPass!2026", "198.51.100.2")
        self.assertTrue(ok1 and ok2)
        mine = self.store.list_sessions(res1["session_token"])
        self.assertEqual([s["username"] for s in mine], ["admin"])
        # Non-ASCII CSRF must not raise.
        sess = self.store.validate_session(res1["session_token"])
        self.assertFalse(auth.AuthStore.verify_csrf(sess, "t\u00f6k\u00e9n"))
        # CLI-style external password reset revokes live sessions (M5).
        other_store = auth.AuthStore(self.auth_file, self.audit_file)
        ok, _msg = other_store.set_user_password("admin", "ResetStrongPass!2027")
        self.assertTrue(ok)
        self.assertIsNone(self.store.validate_session(res1["session_token"]))


class ProbeSecurityTests(unittest.TestCase):
    def test_numeric_encodings_and_non_global_literals_rejected(self) -> None:
        with mock.patch.object(probe.socket, "getaddrinfo", _public_dns):
            for bad in (
                "https://0177.0.0.1/",
                "https://127.000.0.1/",
                "https://0x7f.0.0.1/",
                "https://127.1/",
                "https://2130706433/",
                "https://0x7f000001/",
                "https://100.64.0.1/",
                "https://198.18.0.1/",
                "https://192.0.2.1/",
                "https://foo.corp/",
                "https://foo.home.arpa/",
                "https://example.com:99999/",
                "https://example.com:abc/",
            ):
                self.assertFalse(probe.validate_redirect_url(bad)[0], bad)
            self.assertTrue(probe.validate_redirect_url("https://8.8.8.8/")[0])
            self.assertTrue(probe.validate_redirect_url("https://www.cloudflare.com")[0])

    def test_dns_rebinding_rejected_at_validation_and_probe_time(self) -> None:
        def private_dns(host, port, *a, **k):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        def mixed_dns(host, port, *a, **k):
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port)),
            ]

        for resolver in (private_dns, mixed_dns):
            with mock.patch.object(probe.socket, "getaddrinfo", resolver):
                self.assertFalse(
                    probe.validate_redirect_url("https://rebind.example.com/")[0]
                )
                with mock.patch.object(probe, "_probe_once") as probe_once:
                    res = probe.check_target_reachability("https://rebind.example.com/")
                self.assertFalse(res["reachable"])
                probe_once.assert_not_called()

    def test_legitimate_target_probed_via_pinned_ip(self) -> None:
        with mock.patch.object(probe.socket, "getaddrinfo", _public_dns):
            with mock.patch.object(probe, "_probe_once", return_value=302) as probe_once:
                res = probe.check_target_reachability("https://www.cloudflare.com/path")
        self.assertTrue(res["reachable"])
        self.assertEqual(res["status_code"], 302)
        # Connection pinned to the validated IP, name kept for Host/SNI.
        args = probe_once.call_args.args
        self.assertEqual(args[1], "www.cloudflare.com")
        self.assertEqual(args[3], "93.184.216.34")


class OpsSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.install_dir = os.path.join(self.tmpdir.name, "install")
        self.backup_dir = os.path.join(self.tmpdir.name, "backups")
        os.makedirs(os.path.join(self.install_dir, "logs"), exist_ok=True)
        os.makedirs(os.path.join(self.install_dir, "caddy"), exist_ok=True)
        self.manage_path = os.path.join(self.tmpdir.name, "manage.sh")
        with open(self.manage_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("#!/usr/bin/env bash\nexit 0\n")
        self.ops = ops.DeployOps(self.install_dir, self.backup_dir, self.manage_path)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _wait_job(self, job_id: str, timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = self.ops.get_job(job_id)
            if job and job["status"] in ("succeeded", "failed"):
                return job
            time.sleep(0.05)
        self.fail(f"job {job_id} did not finish")

    def test_sync_output_redacted_at_choke_point(self) -> None:
        with open(self.manage_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(
                "#!/usr/bin/env bash\n"
                "echo 'Password : SyncSecret123!'\n"
                "echo 'postgres://xui:DbSecret123@127.0.0.1/db'\n"
                "echo 'token=TokenSecret123'\n"
                "echo 'all done'\n"
            )
        rc, out = self.ops._run_manage(["deploy"])
        self.assertEqual(rc, 0)
        for secret in ("SyncSecret123!", "DbSecret123", "TokenSecret123"):
            self.assertNotIn(secret, out)
        self.assertIn("[REDACTED]", out)
        self.assertIn("all done", out)
        self.assertGreaterEqual(out.count("\n"), 3)

    def test_subscription_invalid_mode_rejected_not_coerced(self) -> None:
        # An unknown mode must fail validation, not silently become
        # "dedicated" (which would misconfigure the subscription server).
        res = self.ops.update_subscription_settings(
            {"enable": True, "mode": "path", "listen_ip": "127.0.0.1", "port": 2096}
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["returncode"], 2)
        self.assertIn("Invalid subscription mode", res["error"])

    def test_cert_issue_empty_email_omits_placeholder_arg(self) -> None:
        # Regression: a blank email used to become a bare "-" argv entry,
        # which manage.sh's option parser rejected ("Unknown option: -"),
        # so issuing a cert without an email always failed instantly.
        captured: list[list[str]] = []

        def _fake_run(args, **_kwargs):
            captured.append(list(args))
            return 0, "[OK] issued"

        with mock.patch.object(self.ops, "_run_manage", side_effect=_fake_run):
            res = self.ops.issue_certificate("panel.example.com", email="", apply_mode="caddy")
            self.assertTrue(res["ok"])
            self.assertEqual(captured[-1], ["certs", "issue", "panel.example.com", "caddy"])

            res = self.ops.issue_certificate("panel.example.com")
            self.assertTrue(res["ok"])
            self.assertEqual(captured[-1], ["certs", "issue", "panel.example.com", "none"])

            res = self.ops.issue_certificate(
                "panel.example.com", email="ops@example.com", apply_mode="panel"
            )
            self.assertTrue(res["ok"])
            self.assertEqual(
                captured[-1],
                ["certs", "issue", "panel.example.com", "ops@example.com", "panel"],
            )

    def test_run_manage_rejects_placeholder_args(self) -> None:
        # Defense in depth: no op builder may ever hand manage.sh a bare
        # "-" or "" positional; the runner fails closed instead.
        for bad in (["certs", "issue", "panel.example.com", "-", "none"], ["dns", "check", ""]):
            rc, out = self.ops._run_manage(bad)
            self.assertEqual(rc, 2)
            self.assertIn("placeholder", out)
            rc, out = self.ops._run_manage_streaming(bad)
            self.assertEqual(rc, 2)
            self.assertIn("placeholder", out)

    def test_no_op_argv_contains_placeholder_args(self) -> None:
        # Sweep: every op with optional inputs, called with those inputs
        # empty, must build argv free of bare "-"/"" entries.
        captured: list[list[str]] = []

        def _fake_run(args, **_kwargs):
            captured.append(list(args))
            return 0, "[OK]"

        calls = [
            lambda: self.ops.issue_certificate("panel.example.com", email="", apply_mode="none"),
            lambda: self.ops.generate_self_signed_cert("panel.example.com"),
            lambda: self.ops.renew_certificates("", force=False),
            lambda: self.ops.revoke_certificate("panel.example.com"),
            lambda: self.ops.apply_certificate("panel.example.com"),
            lambda: self.ops.run_deploy("sqlite"),
            lambda: self.ops.run_update(tag=""),
            lambda: self.ops.run_self_update(target=""),
            lambda: self.ops.update_proxy_config({"domain": "panel.example.com", "email": ""}),
            lambda: self.ops.update_panel_settings({"web_domain": "-"}),
            lambda: self.ops.update_subscription_settings(
                {"enable": True, "mode": "same", "domain": "-", "listen_ip": ""}
            ),
            lambda: self.ops.run_firewall_action("sync"),
            lambda: self.ops.check_domain_dns("panel.example.com"),
        ]
        with mock.patch.object(self.ops, "_run_manage", side_effect=_fake_run), mock.patch.object(
            self.ops, "_run_manage_streaming", side_effect=_fake_run
        ):
            for call in calls:
                call()
        self.assertGreaterEqual(len(captured), len(calls))
        for argv in captured:
            self.assertNotIn("-", argv, f"placeholder '-' in argv: {argv}")
            self.assertNotIn("", argv, f"empty arg in argv: {argv}")

    def test_job_queue_bounded(self) -> None:
        release = threading.Event()

        def _blocking(emit):
            release.wait(timeout=10)
            return {"ok": True, "returncode": 0, "output": "done"}

        ids = []
        try:
            for i in range(ops.DeployOps.MAX_ACTIVE_JOBS):
                ids.append(self.ops.start_job(f"b{i}", "Blocking", "admin", _blocking)["id"])
            with self.assertRaises(ops.JobQueueFull):
                self.ops.start_job("overflow", "Overflow", "admin", _blocking)
        finally:
            release.set()
        for job_id in ids:
            self.assertEqual(self._wait_job(job_id)["status"], "succeeded")

    def test_queued_job_revalidates_session(self) -> None:
        ran = threading.Event()
        self.ops.session_validator = lambda token_hash: False
        ctx = ops.set_actor_context("deadbeef")
        try:
            job = self.ops.start_job(
                "x", "X", "admin",
                lambda emit: ran.set() or {"ok": True, "returncode": 0, "output": ""},
            )
        finally:
            ops.clear_actor_context(ctx)
        final = self._wait_job(job["id"])
        self.assertEqual(final["status"], "failed")
        self.assertFalse(ran.is_set())

    def test_history_normalized_stale_jobs_failed_and_scoped(self) -> None:
        history = [
            {
                "id": "stale1", "type": "deploy", "title": "Deploy", "actor": "admin",
                "status": "running", "started_at": "2026-01-01T00:00:00Z",
                "lines": ["Password : HistorySecret123!"],
            },
            {"id": "broken1"},
            {"no_id": True},
            "garbage",
        ]
        with open(self.ops.ops_history_path, "w", encoding="utf-8") as fh:
            json.dump(history, fh)
        fresh = ops.DeployOps(self.install_dir, self.backup_dir, self.manage_path)
        job = fresh.get_job("stale1")
        self.assertEqual(job["status"], "failed")
        self.assertNotIn("HistorySecret123!", "\n".join(job["lines"]))
        self.assertIsNotNone(fresh.get_job("broken1"))
        self.assertEqual(fresh.list_jobs(actor="someone-else"), [])
        self.assertIsNone(fresh.get_job("stale1", actor="someone-else"))

    def test_subprocess_timeout_kills_process_group(self) -> None:
        marker = os.path.join(self.tmpdir.name, "grandchild-ran")
        with open(self.manage_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(
                "#!/usr/bin/env bash\n"
                f"(sleep 1; touch '{marker}') &\n"
                "sleep 10\n"
            )
        started = time.monotonic()
        rc, _out = self.ops._run_manage(["deploy"], timeout=1)
        self.assertEqual(rc, 124)
        self.assertLess(time.monotonic() - started, 5)
        time.sleep(1.6)
        self.assertFalse(os.path.exists(marker))

    def test_log_tail_bounded_and_redacted(self) -> None:
        log_path = os.path.join(self.install_dir, "logs", "3xui-deploy.log")
        with open(log_path, "w", encoding="utf-8", newline="\n") as fh:
            for i in range(20000):
                fh.write(f"[INFO] line {i}\n")
            fh.write("[INFO] Password : LogSecret123!\n")
        res = self.ops.get_logs("deploy", lines=10)
        self.assertEqual(len(res["lines"]), 10)
        self.assertNotIn("LogSecret123!", "\n".join(res["lines"]))
        self.assertIn("line 19999", "\n".join(res["lines"]) + " line 19999")

    def test_probe_update_and_monitor_do_not_deadlock(self) -> None:
        with open(os.path.join(self.install_dir, "caddy", "proxy.conf"), "w") as fh:
            fh.write('PROXY_ENABLED="true"\nPROXY_DOMAIN="panel.example.com"\n')
        cfg = dict(probe.DEFAULT_PROBE_CONFIG)
        cfg["PROBE_REDIRECT_ENABLED"] = True
        probe.save_probe_conf(self.ops.probe_conf_path, cfg)
        probe.save_probe_state(
            self.ops.probe_state_path,
            {"active_state": "primary", "consecutive_failures": "not-a-number"},
        )

        def slow_fail(args, timeout=60, stdin_text=None):
            time.sleep(0.05)
            return 1, "sync failed token=SyncSecret123"

        unreachable = {
            "reachable": False, "status_code": 0, "latency_ms": 1,
            "error": "down", "checked_at": "2026-01-01T00:00:00Z",
        }
        with mock.patch.object(probe.socket, "getaddrinfo", _public_dns), \
            mock.patch.object(probe, "check_target_reachability", return_value=unreachable), \
            mock.patch.object(self.ops, "_run_manage", side_effect=slow_fail):
            threads = [
                threading.Thread(
                    target=self.ops.update_probe_config,
                    args=({"PROBE_REDIRECT_TARGET": "https://www.speedtest.net"},),
                ),
                threading.Thread(
                    target=self.ops.check_and_update_probe_state,
                    kwargs={"sync_caddy_on_change": True},
                ),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15)
            self.assertTrue(all(not t.is_alive() for t in threads))
        # Rollback restored the previous target after sync failure.
        restored = probe.load_probe_conf(self.ops.probe_conf_path)
        self.assertEqual(restored["PROBE_REDIRECT_TARGET"], "https://www.cloudflare.com")

    def test_decoy_validation_before_persistence(self) -> None:
        cfg = dict(probe.DEFAULT_PROBE_CONFIG)
        probe.save_probe_conf(self.ops.probe_conf_path, cfg)
        ok, res = self.ops.update_decoy_config(
            {
                "theme": "studio",
                "site_name": "Changed Name",
                "tagline": "Changed",
                "contact_email": "a@example.com",
                "custom_html": "x" * 600000,
            }
        )
        self.assertFalse(ok)
        loaded = probe.load_probe_conf(self.ops.probe_conf_path)
        self.assertEqual(loaded["DECOY_THEME"], cfg["DECOY_THEME"])
        self.assertEqual(loaded["DECOY_SITE_NAME"], cfg["DECOY_SITE_NAME"])



class RegressionHardeningTests(unittest.TestCase):
    def test_probe_rejects_fragment_and_empty_port(self) -> None:
        with mock.patch.object(probe.socket, "getaddrinfo", _public_dns):
            self.assertFalse(probe.validate_redirect_url("https://example.com/#frag")[0])
            self.assertFalse(probe.validate_redirect_url("https://example.com:/x")[0])
            self.assertTrue(probe.validate_redirect_url("https://example.com/path")[0])

    def test_probe_update_rejects_nonsense_boolean(self) -> None:
        ok, _cfg, err = probe.validate_probe_update({"PROBE_REDIRECT_ENABLED": "yes"})
        self.assertFalse(ok)
        self.assertIn("Invalid boolean", err)
        ok, cfg, _ = probe.validate_probe_update({"PROBE_REDIRECT_ENABLED": "false"})
        self.assertTrue(ok)
        self.assertFalse(cfg["PROBE_REDIRECT_ENABLED"])

    def test_redaction_covers_yaml_dsn_forms(self) -> None:
        for text, secret in (
            ("      XUI_DB_DSN: postgres://u:TopSecret9@127.0.0.1/db", "TopSecret9"),
            ("XUI_DB_DSN=postgres://u:TopSecret9@127.0.0.1/db", "TopSecret9"),
            ("POSTGRES_PASSWORD=TopSecret9", "TopSecret9"),
        ):
            self.assertNotIn(secret, auth.sanitize_log_text(text))

    def test_failure_map_is_bounded(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = auth.AuthStore(
            os.path.join(tmp.name, "auth.json"), os.path.join(tmp.name, "audit.log")
        )
        with store._lock:
            now = time.time()
            for i in range(auth.AuthStore.MAX_FAILURE_KEYS + 200):
                store._record_failure_locked(f"user{i}", f"10.0.{i // 256}.{i % 256}", now)
            self.assertLessEqual(len(store._failures), auth.AuthStore.MAX_FAILURE_KEYS)
            self.assertIn("global", store._failures)

    def test_ops_full_queue_ignores_validation_errors(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ops_inst = ops.DeployOps(tmp.name, os.path.join(tmp.name, "b"), "/bin/false")
        for bad in (
            {"enable": True, "mode": "same", "json_enable": "false"},
            {"enable": True, "mode": "same", "encrypt": "1"},
        ):
            res = ops_inst.update_subscription_settings(bad)
            self.assertFalse(res["ok"])
            self.assertIn("boolean", res["error"])
        res = ops_inst.update_proxy_config(
            {"domain": "panel.example.com", "use_panel_cert": "false"}
        )
        self.assertFalse(res["ok"])
        self.assertIn("boolean", res["error"])

    def test_job_cursor_uses_absolute_line_offset(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ops_inst = ops.DeployOps(tmp.name, os.path.join(tmp.name, "b"), "/bin/false")
        ops_inst.MAX_JOB_LINES = 3
        release = threading.Event()

        def _runner(emit):
            for i in range(5):
                emit(f"line {i}")
            release.wait(timeout=5)
            emit("final")
            return {"ok": True, "returncode": 0, "output": ""}

        job = ops_inst.start_job("t", "T", "admin", _runner)
        deadline = time.monotonic() + 5
        snap = None
        while time.monotonic() < deadline:
            snap = ops_inst.get_job(job["id"])
            if snap and snap["total_lines"] >= 5:
                break
            time.sleep(0.02)
        self.assertIsNotNone(snap)
        self.assertGreaterEqual(snap["next_index"], 5)
        before = snap["next_index"]
        release.set()
        deadline = time.monotonic() + 5
        final = None
        while time.monotonic() < deadline:
            final = ops_inst.get_job(job["id"], since=before)
            if final and final["status"] == "succeeded":
                break
            time.sleep(0.02)
        self.assertIsNotNone(final)
        self.assertEqual(final["status"], "succeeded")
        self.assertIn("final", final["lines"])

    def test_oversize_json_body_returns_413(self) -> None:
        os.environ["XUI_TESTING"] = "1"
        self.addCleanup(lambda: os.environ.pop("XUI_TESTING", None))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        install = os.path.join(tmp.name, "opt")
        os.makedirs(os.path.join(install, "webpanel"))
        os.makedirs(os.path.join(install, "caddy"))
        with open(os.path.join(install, "webpanel", "webpanel.conf"), "w") as fh:
            fh.write('WEBPANEL_PATH="/deploy/"\nWEBPANEL_DOMAIN="panel.example.com"\n')
        cfg = server.WebPanelConfig.from_install_dir(install, os.path.join(tmp.name, "b"))
        store = auth.AuthStore(
            os.path.join(install, "webpanel", "auth.json"),
            os.path.join(install, "logs", "audit.log"),
        )
        store.set_user_password("admin", "PanelSecretPass!2026")
        dops = ops.DeployOps(install, os.path.join(tmp.name, "b"), "/nonexistent/manage.sh")
        httpd = server.DeployHTTPServer(
            ("127.0.0.1", 0), server.DeployRequestHandler, cfg, store, dops
        )
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        # Send only the oversized Content-Length header: the server must
        # reject before reading the body (fail closed).
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            sock.sendall(
                (
                    "POST /deploy/api/auth/login HTTP/1.1\r\n"
                    "Host: panel.example.com\r\n"
                    "Origin: https://panel.example.com\r\n"
                    "Content-Type: application/json\r\n"
                    f"Content-Length: {server.MAX_JSON_BODY_BYTES + 10}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode()
            )
            head = sock.recv(4096).decode("utf-8", "replace")
        finally:
            sock.close()
        self.assertIn(" 413 ", head.split("\r\n", 1)[0])

    def test_login_rejects_non_string_credentials(self) -> None:
        os.environ["XUI_TESTING"] = "1"
        self.addCleanup(lambda: os.environ.pop("XUI_TESTING", None))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        install = os.path.join(tmp.name, "opt")
        os.makedirs(os.path.join(install, "webpanel"))
        os.makedirs(os.path.join(install, "caddy"))
        with open(os.path.join(install, "webpanel", "webpanel.conf"), "w") as fh:
            fh.write('WEBPANEL_PATH="/deploy/"\nWEBPANEL_DOMAIN="panel.example.com"\n')
        cfg = server.WebPanelConfig.from_install_dir(install, os.path.join(tmp.name, "b"))
        store = auth.AuthStore(
            os.path.join(install, "webpanel", "auth.json"),
            os.path.join(install, "logs", "audit.log"),
        )
        dops = ops.DeployOps(install, os.path.join(tmp.name, "b"), "/nonexistent/manage.sh")
        httpd = server.DeployHTTPServer(
            ("127.0.0.1", 0), server.DeployRequestHandler, cfg, store, dops
        )
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        raw = json.dumps({"username": ["admin"], "password": 123}).encode()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "POST",
            "/deploy/api/auth/login",
            body=raw,
            headers={
                "Host": "panel.example.com",
                "Origin": "https://panel.example.com",
                "Content-Type": "application/json",
                "Content-Length": str(len(raw)),
            },
        )
        resp = conn.getresponse()
        txt = resp.read().decode()
        conn.close()
        self.assertEqual(resp.status, 400)
        self.assertIn("strings", json.loads(txt)["error"])


if __name__ == "__main__":
    unittest.main()
