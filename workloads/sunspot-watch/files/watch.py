"""Liveness checks for Sunspot production, run by the sunspot-watch CronJobs.

One argument selects the check: up, database, certificates or test. Every check
prints one plain sentence and the process exits 0 when all are fine, 1 when any
failed, and 2 on a usage or configuration error, so that
`kubectl -n sunspot-watch logs job/<newest>` says what is wrong.

Only the Python standard library is used. Nothing here reads or prints a
secret: the addresses, limits and waiting times come from the environment set
by workloads/sunspot-watch/values.yaml, and response bodies are never echoed.
"""

import datetime
import json
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request

# A healthz body is compared with "ok"; only a small prefix is ever read.
BODY_LIMIT = 64
PARTS_LIMIT = 64 * 1024


class ConfigError(Exception):
    pass


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _env(name, default=None):
    value = os.environ.get(name, default)
    if value is None:
        raise ConfigError(f"{name} is not set")
    return value


def _env_float(name, default):
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}")


def _env_int(name, default):
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {raw!r}")


def _env_list(name):
    raw = os.environ.get(name, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def _fetch(url, timeout, limit=BODY_LIMIT):
    """Return (status, body prefix, error). Status is None when there is no answer."""
    request = urllib.request.Request(url, headers={"User-Agent": "sunspot-watch"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read(limit), None
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        return code, None, None
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", None) or exc
        return None, None, str(reason)


def _with_retry(attempt, retry_wait):
    """Run one check, and once more after retry_wait when the first try fails."""
    passed, sentence = attempt()
    if passed:
        return passed, sentence
    if retry_wait > 0:
        time.sleep(retry_wait)
    return attempt()


def _check_healthz(url, timeout):
    status, body, error = _fetch(url, timeout)
    if error is not None:
        return False, f"{url} did not answer: {error}."
    if status != 200:
        return False, f"{url} answered HTTP {status}, expected 200 ok."
    if body is None or body.strip() != b"ok":
        return False, f"{url} answered 200 without the body ok."
    return True, f"{url} answers 200 ok."


def _check_status(url, expected, timeout):
    status, _, error = _fetch(url, timeout)
    if error is not None:
        return False, f"{url} did not answer: {error}."
    if status != expected:
        return False, f"{url} answered HTTP {status}, expected {expected}."
    return True, f"{url} answers HTTP {expected} as expected."


def check_up(healthz_urls, me_url, me_status, site_url, site_status,
             timeout=10.0, retry_wait=20.0):
    results = []
    for url in healthz_urls:
        results.append(_with_retry(lambda u=url: _check_healthz(u, timeout), retry_wait))
    results.append(_with_retry(lambda: _check_status(me_url, me_status, timeout), retry_wait))
    results.append(_with_retry(lambda: _check_status(site_url, site_status, timeout), retry_wait))
    return results


def _fetch_parts(url, timeout):
    status, body, error = _fetch(url, timeout, limit=PARTS_LIMIT)
    if error is not None:
        return None, f"{url} did not answer: {error}."
    if status != 200:
        return None, f"{url} answered HTTP {status}, expected 200."
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, f"{url} did not answer with JSON."
    if not isinstance(data, dict):
        return None, f"{url} did not answer with a JSON object."
    return data, None


def check_database(parts_url, timeout=10.0, retry_wait=60.0, max_ms=2000,
                   max_bytes=1_000_000_000, max_backup_age=93_600):
    first, error = _fetch_parts(parts_url, timeout)
    if first is None:
        return [(False, f"The database check failed: {error}")]

    first_ms = _number(first.get("database_ms"))
    first_archive = first.get("archive_failing")
    needs_retry = (first_ms is not None and first_ms > max_ms) or first_archive is True
    second = None
    second_error = None
    if needs_retry:
        if retry_wait > 0:
            time.sleep(retry_wait)
        second, second_error = _fetch_parts(parts_url, timeout)
    sample = second if second is not None else first

    results = []
    # Latency and archiving are judged again after 60 s; the other values once.
    if first_ms is not None and first_ms > max_ms and second is None:
        results.append((False, f"The database did not answer on the second try: {second_error}"))
    else:
        ms = _number(sample.get("database_ms"))
        if ms is None:
            results.append((False, "The database answered without database_ms."))
        elif ms > max_ms:
            results.append((False, f"The database answered in {ms:g} ms, over the {max_ms} ms limit."))
        else:
            results.append((True, f"The database answered in {ms:g} ms."))

    size = _number(sample.get("database_bytes"))
    if size is None:
        results.append((False, "The database answered without database_bytes."))
    elif size > max_bytes:
        results.append((False, f"The database holds {size:g} bytes, over the {max_bytes} byte limit."))
    else:
        results.append((True, f"The database holds {size:g} bytes."))

    age = sample.get("backup_age_secs")
    if age is None:
        results.append((False, "The newest backup age is null: there may be no backup."))
    else:
        age_number = _number(age)
        if age_number is None:
            results.append((False, "The database answered with an invalid backup_age_secs."))
        elif age_number > max_backup_age:
            results.append((False, f"The newest backup is {age_number:g} seconds old, over {max_backup_age}."))
        else:
            results.append((True, f"The newest backup is {age_number:g} seconds old."))

    if first_archive is True and second is None:
        results.append((False, f"The database did not answer on the second try: {second_error}"))
    else:
        archive = sample.get("archive_failing")
        if archive is True:
            results.append((False, "WAL archiving is failing: the last failure is newer than the last archive."))
        elif archive is False:
            results.append((True, "WAL archiving is healthy."))
        else:
            results.append((False, "The database answered without archive_failing."))
    return results


def _split_host_port(spec):
    if ":" in spec:
        host, port = spec.rsplit(":", 1)
        if host and port.isdigit():
            return host, int(port)
    return spec, 443


def _peer_certificate(host, port, timeout):
    context = ssl.create_default_context()
    with socket.create_connection((host, port), timeout=timeout) as sock:
        with context.wrap_socket(sock, server_hostname=host) as tls:
            return tls.getpeercert()


def check_certificate(name, timeout=10.0, min_days=14.0, now=None):
    if now is None:
        now = time.time()
    host, port = _split_host_port(name)
    try:
        cert = _peer_certificate(host, port, timeout)
    except (ssl.SSLError, OSError) as exc:
        return False, f"{name} certificate check failed: {exc}."
    if not cert or "notAfter" not in cert:
        return False, f"{name} presented no certificate."
    try:
        expires = ssl.cert_time_to_seconds(cert["notAfter"])
    except ValueError:
        return False, f"{name} certificate has no readable expiry date."
    if expires <= now:
        return False, f"{name} certificate has expired."
    days = int((expires - now) // 86400)
    if days < min_days:
        return False, f"{name} certificate ends in {days} days, under {min_days:g}."
    return True, f"{name} certificate ends in {days} days."


def check_testflight(value, min_days=14.0, now=None):
    raw = value.strip()
    if not raw:
        return None
    if now is None:
        now = time.time()
    try:
        expires = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return False, f"The TestFlight expiry {raw!r} is not an ISO date."
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=datetime.timezone.utc)
    seconds = expires.timestamp()
    if seconds <= now:
        return False, "The TestFlight build has expired."
    days = int((seconds - now) // 86400)
    if days < min_days:
        return False, f"The TestFlight build ends in {days} days, under {min_days:g}."
    return True, f"The TestFlight build ends in {days} days."


def check_certificates(hosts, min_days=14.0, timeout=10.0, testflight_expires="", now=None):
    if now is None:
        now = time.time()
    results = [check_certificate(name, timeout, min_days, now) for name in hosts]
    testflight = check_testflight(testflight_expires, min_days, now)
    if testflight is not None:
        results.append(testflight)
    return results


def check_test(url, timeout=10.0, retry_wait=20.0):
    return [_with_retry(lambda: _check_healthz(url, timeout), retry_wait)]


def run(mode):
    if mode == "up":
        return check_up(
            _env_list("WATCH_HEALTHZ_URLS"),
            _env("WATCH_ME_URL"),
            _env_int("WATCH_ME_STATUS", 401),
            _env("WATCH_SITE_URL"),
            _env_int("WATCH_SITE_STATUS", 200),
            _env_float("WATCH_UP_TIMEOUT_SECS", 10.0),
            _env_float("WATCH_UP_RETRY_WAIT_SECS", 20.0),
        )
    if mode == "database":
        return check_database(
            _env("WATCH_PARTS_URL"),
            _env_float("WATCH_DB_TIMEOUT_SECS", 10.0),
            _env_float("WATCH_DB_RETRY_WAIT_SECS", 60.0),
            _env_int("WATCH_DB_MAX_MS", 2000),
            _env_int("WATCH_DB_MAX_BYTES", 1_000_000_000),
            _env_int("WATCH_DB_MAX_BACKUP_AGE_SECS", 93_600),
        )
    if mode == "certificates":
        return check_certificates(
            _env_list("WATCH_CERT_HOSTS"),
            _env_float("WATCH_CERT_MIN_DAYS", 14.0),
            _env_float("WATCH_CERT_TIMEOUT_SECS", 10.0),
            os.environ.get("WATCH_TESTFLIGHT_EXPIRES_UTC", ""),
        )
    if mode == "test":
        return check_test(
            _env("WATCH_TEST_URL"),
            _env_float("WATCH_TEST_TIMEOUT_SECS", 10.0),
            _env_float("WATCH_TEST_RETRY_WAIT_SECS", 20.0),
        )
    raise ConfigError(f"unknown mode {mode!r}; use up, database, certificates or test")


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: watch.py up|database|certificates|test", file=sys.stderr)
        return 2
    try:
        results = run(args[0])
    except ConfigError as exc:
        print(f"sunspot-watch: {exc}", file=sys.stderr)
        return 2
    failed = False
    for passed, sentence in results:
        print(sentence, flush=True)
        if not passed:
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
