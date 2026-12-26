"""Tests for watch.py against local HTTP and TLS servers.

Run with: python3 -m unittest discover -s workloads/sunspot-watch/tests
The retry waits are injected through the WATCH_* environment variables as
0.05 s, so the whole suite takes a few seconds.
"""

import datetime
import importlib.util
import json
import os
import shutil
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
WATCH = os.path.normpath(os.path.join(HERE, "..", "files", "watch.py"))


def _load_watch():
    spec = importlib.util.spec_from_file_location("sunspot_watch", WATCH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


watch = _load_watch()


def run_watch(mode, **extra):
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("WATCH_") and key != "SSL_CERT_FILE"
    }
    env.update({key: str(value) for key, value in extra.items()})
    return subprocess.run(
        [sys.executable, WATCH, mode],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        server = self.server
        with server.lock:
            server.hits[self.path] = server.hits.get(self.path, 0) + 1
            responses = server.responses.get(self.path, [(404, b"not found")])
            if len(responses) > 1:
                status, body = responses.pop(0)
            else:
                status, body = responses[0]
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _HttpServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class LocalHttpTest(unittest.TestCase):
    def setUp(self):
        self.httpd = _HttpServer(("127.0.0.1", 0), _Handler)
        self.httpd.lock = threading.Lock()
        self.httpd.responses = {}
        self.httpd.hits = {}
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def serve(self, path, *responses):
        self.httpd.responses[path] = [
            (status, body.encode() if isinstance(body, str) else body)
            for status, body in responses
        ]

    # -- up ---------------------------------------------------------------

    def serve_up(self):
        self.serve("/healthz", (200, "ok\n"))
        self.serve("/api/me", (401, ""))
        self.serve("/", (200, "<html>"))

    def up_env(self, **extra):
        env = {
            "WATCH_HEALTHZ_URLS": f"{self.base}/healthz",
            "WATCH_ME_URL": f"{self.base}/api/me",
            "WATCH_ME_STATUS": "401",
            "WATCH_SITE_URL": f"{self.base}/",
            "WATCH_SITE_STATUS": "200",
            "WATCH_UP_TIMEOUT_SECS": "2",
            "WATCH_UP_RETRY_WAIT_SECS": "0.05",
        }
        env.update(extra)
        return env

    def test_up_healthy(self):
        self.serve_up()
        result = run_watch("up", **self.up_env())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("answers 200 ok.", lines[0])
        self.assertIn("answers HTTP 401 as expected.", lines[1])
        self.assertIn("answers HTTP 200 as expected.", lines[2])

    def test_up_wrong_status_fails(self):
        self.serve_up()
        self.serve("/api/me", (200, "{}"))
        result = run_watch("up", **self.up_env())
        self.assertEqual(result.returncode, 1)
        self.assertIn("expected 401", result.stdout)
        self.assertEqual(self.httpd.hits["/api/me"], 2)

    def test_up_one_bad_answer_then_good_does_not_fail(self):
        self.serve_up()
        self.serve("/api/me", (500, "oops"), (401, ""))
        result = run_watch("up", **self.up_env())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.httpd.hits["/api/me"], 2)
        self.assertNotIn("expected 401", result.stdout)
        self.assertEqual(len(result.stdout.splitlines()), 3)

    def test_up_healthz_bad_then_good_does_not_fail(self):
        self.serve_up()
        self.serve("/healthz", (503, "down"), (200, "ok"))
        result = run_watch("up", **self.up_env())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.httpd.hits["/healthz"], 2)

    def test_test_mode_healthy_then_failing(self):
        self.serve("/healthz", (200, "ok"))
        good = run_watch(
            "test",
            WATCH_TEST_URL=f"{self.base}/healthz",
            WATCH_TEST_TIMEOUT_SECS="2",
            WATCH_TEST_RETRY_WAIT_SECS="0.05",
        )
        self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
        self.assertIn("answers 200 ok.", good.stdout)

        bad = run_watch(
            "test",
            WATCH_TEST_URL=f"{self.base}/nope",
            WATCH_TEST_TIMEOUT_SECS="2",
            WATCH_TEST_RETRY_WAIT_SECS="0.05",
        )
        self.assertEqual(bad.returncode, 1)
        self.assertIn("expected 200 ok", bad.stdout)

    # -- database ---------------------------------------------------------

    def parts(self, ms=12, size=8614371, age=3600, archive=False):
        return {
            "database_ms": ms,
            "database_bytes": size,
            "backup_age_secs": age,
            "archive_failing": archive,
        }

    def serve_parts(self, *samples):
        self.serve(
            "/healthz/parts",
            *[(200, json.dumps(sample)) for sample in samples],
        )

    def db_env(self):
        return {
            "WATCH_PARTS_URL": f"{self.base}/healthz/parts",
            "WATCH_DB_TIMEOUT_SECS": "2",
            "WATCH_DB_RETRY_WAIT_SECS": "0.05",
            "WATCH_DB_MAX_MS": "2000",
            "WATCH_DB_MAX_BYTES": "1000000000",
            "WATCH_DB_MAX_BACKUP_AGE_SECS": "93600",
        }

    def test_database_healthy(self):
        self.serve_parts(self.parts())
        result = run_watch("database", **self.db_env())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 4)
        self.assertEqual(self.httpd.hits["/healthz/parts"], 1)

    def test_database_latency_over_limit_once_does_not_fail(self):
        self.serve_parts(self.parts(ms=2500), self.parts(ms=100))
        result = run_watch("database", **self.db_env())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.httpd.hits["/healthz/parts"], 2)
        self.assertIn("100 ms", result.stdout)

    def test_database_latency_over_limit_twice_fails(self):
        self.serve_parts(self.parts(ms=2500), self.parts(ms=2500))
        result = run_watch("database", **self.db_env())
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.httpd.hits["/healthz/parts"], 2)
        self.assertIn("over the 2000 ms limit", result.stdout)

    def test_database_size_over_limit_fails(self):
        self.serve_parts(self.parts(size=1000000001))
        result = run_watch("database", **self.db_env())
        self.assertEqual(result.returncode, 1)
        self.assertIn("over the 1000000000 byte limit", result.stdout)
        self.assertEqual(self.httpd.hits["/healthz/parts"], 1)

    def test_database_backup_too_old_fails(self):
        self.serve_parts(self.parts(age=93601))
        result = run_watch("database", **self.db_env())
        self.assertEqual(result.returncode, 1)
        self.assertIn("over 93600", result.stdout)

    def test_database_backup_null_fails(self):
        self.serve_parts(self.parts(age=None))
        result = run_watch("database", **self.db_env())
        self.assertEqual(result.returncode, 1)
        self.assertIn("backup age is null", result.stdout)

    def test_database_archive_failing_once_does_not_fail(self):
        self.serve_parts(self.parts(archive=True), self.parts(archive=False))
        result = run_watch("database", **self.db_env())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.httpd.hits["/healthz/parts"], 2)
        self.assertIn("WAL archiving is healthy.", result.stdout)

    def test_database_archive_failing_twice_fails(self):
        self.serve_parts(self.parts(archive=True), self.parts(archive=True))
        result = run_watch("database", **self.db_env())
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.httpd.hits["/healthz/parts"], 2)
        self.assertIn("WAL archiving is failing", result.stdout)

    def test_database_wrong_status_fails(self):
        self.serve("/healthz/parts", (503, "no"))
        result = run_watch("database", **self.db_env())
        self.assertEqual(result.returncode, 1)
        self.assertIn("503", result.stdout)
        self.assertEqual(self.httpd.hits["/healthz/parts"], 1)


class _EmptyHandler(socketserver.BaseRequestHandler):
    def handle(self):
        pass


class _TlsServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


class CertificatesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("openssl"):
            openssl = ["openssl"]
        elif shutil.which("nix"):
            openssl = ["nix", "shell", "nixpkgs#openssl", "-c", "openssl"]
        else:
            raise unittest.SkipTest("openssl (or nix) is needed to make the test certificate")
        cls.tmp = tempfile.mkdtemp(prefix="sunspot-watch-test-")
        cls.cert_path = os.path.join(cls.tmp, "cert.pem")
        key_path = os.path.join(cls.tmp, "key.pem")
        subprocess.run(
            openssl
            + [
                "req", "-x509", "-newkey", "ec",
                "-pkeyopt", "ec_paramgen_curve:prime256v1",
                "-nodes", "-keyout", key_path, "-out", cls.cert_path,
                "-days", "36500", "-subj", "/CN=localhost",
                "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
            ],
            check=True,
            capture_output=True,
            timeout=180,
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cls.cert_path, key_path)
        cls.httpd = _TlsServer(("127.0.0.1", 0), _EmptyHandler)
        cls.httpd.socket = context.wrap_socket(cls.httpd.socket, server_side=True)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def cert_env(self, **extra):
        env = {
            "SSL_CERT_FILE": self.cert_path,
            "WATCH_CERT_HOSTS": f"127.0.0.1:{self.port}",
            "WATCH_CERT_MIN_DAYS": "14",
            "WATCH_CERT_TIMEOUT_SECS": "2",
            "WATCH_TESTFLIGHT_EXPIRES_UTC": "",
        }
        env.update(extra)
        return env

    def test_certificate_healthy(self):
        result = run_watch("certificates", **self.cert_env())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("certificate ends in", result.stdout)
        self.assertEqual(len(result.stdout.splitlines()), 1)

    def test_certificate_under_14_days_fails(self):
        with mock.patch.dict(os.environ, {"SSL_CERT_FILE": self.cert_path}):
            cert = watch._peer_certificate("127.0.0.1", self.port, 2)
        expires = ssl.cert_time_to_seconds(cert["notAfter"])
        now = expires - 5 * 86400
        with mock.patch.dict(os.environ, {"SSL_CERT_FILE": self.cert_path}):
            results = watch.check_certificates(
                [f"127.0.0.1:{self.port}"],
                min_days=14,
                timeout=2,
                testflight_expires="",
                now=now,
            )
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0][0])
        self.assertIn("under 14", results[0][1])

    def test_testflight_under_14_days_fails(self):
        soon = (
            datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=5)
        ).date().isoformat()
        result = run_watch(
            "certificates",
            **self.cert_env(
                WATCH_CERT_HOSTS="",
                WATCH_TESTFLIGHT_EXPIRES_UTC=soon,
            ),
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("TestFlight build ends in", result.stdout)
        self.assertIn("under 14", result.stdout)

    def test_testflight_far_enough_passes(self):
        later = (
            datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=30)
        ).date().isoformat()
        result = run_watch(
            "certificates",
            **self.cert_env(
                WATCH_CERT_HOSTS="",
                WATCH_TESTFLIGHT_EXPIRES_UTC=later,
            ),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("TestFlight build ends in", result.stdout)

    def test_testflight_empty_is_skipped(self):
        result = run_watch(
            "certificates",
            **self.cert_env(WATCH_CERT_HOSTS="", WATCH_TESTFLIGHT_EXPIRES_UTC=""),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
