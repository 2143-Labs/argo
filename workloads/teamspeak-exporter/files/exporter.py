#!/usr/bin/env python3
"""Read-mostly TeamSpeak ServerQuery exporter for Prometheus and Loki.

Polls ServerQuery over a persistent connection, exports presence/channel gauges
on /metrics, writes join/leave/move JSON lines to stdout, and keeps the
"Days since browntown" channel title current.

Channel 2 and its descendants are excluded from all presence metrics and logs.
"""
from __future__ import annotations

import json
import os
import re
import signal
import socket
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python 3.9+ always has zoneinfo
    ZoneInfo = None

TS3_ESCAPE = {
    "\\": "\\\\",
    " ": "\\s",
    "|": "\\p",
    "/": "\\/",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
}
TS3_UNESCAPE = {
    "\\": "\\",
    "s": " ",
    "p": "|",
    "/": "/",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "b": "\b",
    "f": "\f",
}

ERROR_RE = re.compile(r"^error id=(-?\d+) msg=(.*)$")
TITLE_RE = re.compile(
    r"^Days since browntown \((\d+), ([A-Z][a-z]{2}) (\d{1,2}) (\d{4})\)$"
)
TITLE_PREFIX = "Days since browntown"
DESCRIPTION_HISTORY_MARKER = "[B]Browntown joins[/B]"
MAX_DESCRIPTION_ENTRIES = 20
MAX_DESCRIPTION_LENGTH = 1000


class TS3Error(Exception):
    """A ServerQuery connection or protocol error."""


class TS3CommandError(TS3Error):
    """A ServerQuery command returned a non-zero error id."""


def ts3_escape(value: object) -> str:
    out = []
    for ch in str(value):
        out.append(TS3_ESCAPE.get(ch, ch))
    return "".join(out)


def ts3_unescape(value: str) -> str:
    out = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            out.append(TS3_UNESCAPE.get(nxt, nxt))
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def parse_records(payload: str) -> list[dict[str, str]]:
    """Parse ServerQuery records separated by | and fields separated by spaces."""
    records: list[dict[str, str]] = []
    if not payload:
        return records
    for line in payload.split("\n"):
        for raw in line.split("|"):
            if raw == "":
                continue
            rec: dict[str, str] = {}
            for field in raw.split(" "):
                if not field:
                    continue
                if "=" in field:
                    key, value = field.split("=", 1)
                    rec[key] = ts3_unescape(value)
                else:
                    rec[field] = ""
            if rec:
                records.append(rec)
    return records


def _label_escape(value: object) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _nth_sunday(year: int, month: int, n: int) -> date:
    first = date(year, month, 1)
    delta = (6 - first.weekday()) % 7
    return first + timedelta(days=delta + 7 * (n - 1))


def _is_us_eastern_dst_utc(dt: datetime) -> bool:
    dt = dt.astimezone(timezone.utc)
    start = datetime(dt.year, 3, _nth_sunday(dt.year, 3, 2).day, 7, 0, tzinfo=timezone.utc)
    end = datetime(dt.year, 11, _nth_sunday(dt.year, 11, 1).day, 6, 0, tzinfo=timezone.utc)
    return start <= dt < end


def eastern_datetime(dt: datetime) -> datetime:
    """Convert to America/New_York, with a no-tzdata fallback."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    if ZoneInfo is not None:
        try:
            return dt.astimezone(ZoneInfo("America/New_York"))
        except Exception:
            pass
    offset = -4 if _is_us_eastern_dst_utc(dt) else -5
    return dt.astimezone(timezone(timedelta(hours=offset)))


def eastern_date(dt: datetime) -> date:
    """Calendar date in America/New_York."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    if ZoneInfo is not None:
        try:
            return dt.astimezone(ZoneInfo("America/New_York")).date()
        except Exception:
            pass
    offset = timedelta(hours=4) if _is_us_eastern_dst_utc(dt) else timedelta(hours=5)
    return (dt - offset).date()


def format_eastern_timestamp(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    if ZoneInfo is not None:
        try:
            return dt.astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M %Z")
        except Exception:
            pass
    dst = _is_us_eastern_dst_utc(dt)
    offset = timedelta(hours=-4 if dst else -5)
    return dt.astimezone(timezone(offset)).strftime("%Y-%m-%d %H:%M") + (
        " EDT" if dst else " EST"
    )


def append_join_history(description: str, entry: str) -> str:
    """Append an entry after the history marker, preserving the existing prefix."""
    if DESCRIPTION_HISTORY_MARKER in description:
        prefix, _, history = description.partition(DESCRIPTION_HISTORY_MARKER)
        lines = [line.strip() for line in history.splitlines() if line.strip()]
    else:
        prefix = description.rstrip()
        lines = []
    lines.append(entry)
    lines = lines[-MAX_DESCRIPTION_ENTRIES:]
    while True:
        block = "\n".join(lines)
        clean_prefix = prefix.rstrip()
        if clean_prefix:
            text = f"{clean_prefix}\n\n{DESCRIPTION_HISTORY_MARKER}\n{block}"
        else:
            text = f"{DESCRIPTION_HISTORY_MARKER}\n{block}"
        if len(text) <= MAX_DESCRIPTION_LENGTH or len(lines) <= 1:
            return text
        lines.pop(0)


def now_rfc3339() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def parse_ts(value: object) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        try:
            return datetime.fromtimestamp(float(text), timezone.utc)
        except (ValueError, OSError, OverflowError):
            return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def parse_title_date(name: str | None) -> date | None:
    if not name:
        return None
    m = TITLE_RE.match(name)
    if not m:
        return None
    try:
        return datetime.strptime(f"{m.group(2)} {int(m.group(3))} {m.group(4)}", "%b %d %Y").date()
    except ValueError:
        return None


def title_for(days: int, last_seen: date) -> str:
    return f"Days since browntown ({days}, {last_seen.strftime('%b')} {last_seen.day} {last_seen.year})"


def to_id(value: object) -> object:
    text = str(value)
    if re.fullmatch(r"-?\d+", text):
        try:
            return int(text)
        except ValueError:
            pass
    return value


class TS3Client:
    def __init__(self, host: str, port: int, user: str, password: str, sid: str):
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.sid = sid
        self.sock: socket.socket | None = None
        self.reader = None

    def close(self) -> None:
        reader, sock = self.reader, self.sock
        self.reader = None
        self.sock = None
        if reader is not None:
            try:
                reader.close()
            except OSError:
                pass
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _readline(self) -> str:
        if self.reader is None:
            raise TS3Error("not connected")
        raw = self.reader.readline()
        if not raw:
            raise TS3Error("connection closed by server")
        return raw.decode("utf-8", errors="replace").strip("\r\n")

    def connect(self) -> None:
        self.close()
        try:
            sock = socket.create_connection((self.host, self.port), timeout=10)
            sock.settimeout(10)
            self.sock = sock
            self.reader = sock.makefile("rb")
            banner = self._readline()
            if banner.strip() != "TS3":
                raise TS3Error(f"unexpected banner: {banner[:80]!r}")
            self._readline()  # welcome line
            self.command(
                "login client_login_name="
                + ts3_escape(self.user)
                + " client_login_password="
                + ts3_escape(self.password)
            )
            self.command(f"use sid={ts3_escape(self.sid)}")
        except Exception:
            self.close()
            raise

    def command(self, text: str) -> str:
        if self.sock is None:
            raise TS3Error("not connected")
        try:
            self.sock.sendall((text + "\n").encode("utf-8"))
        except OSError:
            self.close()
            raise
        lines: list[str] = []
        while True:
            line = self._readline()
            match = ERROR_RE.match(line)
            if match:
                err_id = int(match.group(1))
                msg = ts3_unescape(match.group(2))
                if err_id != 0:
                    raise TS3CommandError(f"command failed ({err_id}): {msg}")
                return "\n".join(lines)
            lines.append(line)


class Exporter:
    def __init__(self, config: dict[str, object]):
        self.host = str(config["host"])
        self.port = int(config["port"])
        self.query_user = str(config["query_user"])
        self.query_password = str(config["query_password"])
        self.virtualserver_id = str(config["virtualserver_id"])
        self.exclude_channel_ids = {str(x) for x in config["exclude_channel_ids"]}
        self.track_channel_id = str(config["track_channel_id"])
        self.track_client_dbid = str(config["track_client_dbid"])
        self.track_person = str(config["track_person"])
        self.poll_interval = int(config["poll_interval"])
        self.listen_port = int(config["listen_port"])

        self.client: TS3Client | None = None
        self.prev_visible: dict[str, dict[str, str]] | None = None
        self.prev_browntown_online: bool | None = None
        self.last_success_ts: int | None = None
        self.last_skipped_name: str | None = None
        self.last_title_attempt_ts = 0.0
        self.last_title_attempt_desired: str | None = None
        self.last_title_error_key: str | None = None
        self.last_title_error_ts = 0.0

        self._metrics_lock = threading.Lock()
        self._metrics = ""
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def log(self, event: str, **fields: object) -> None:
        obj: dict[str, object] = {"ts": now_rfc3339(), "event": event}
        obj.update(fields)
        print(json.dumps(obj, separators=(",", ":"), ensure_ascii=False), flush=True)

    def set_metrics(self, text: str) -> None:
        with self._metrics_lock:
            self._metrics = text

    def get_metrics(self) -> str:
        with self._metrics_lock:
            return self._metrics

    @staticmethod
    def client_dbid(rec: dict[str, str]) -> str:
        return str(rec.get("client_dbid") or rec.get("client_database_id") or "")

    def excluded_channels(self, channels: dict[str, dict[str, str]]) -> set[str]:
        excluded = set(self.exclude_channel_ids)
        changed = True
        while changed:
            changed = False
            for cid, channel in channels.items():
                if cid in excluded:
                    continue
                if str(channel.get("pid", "")) in excluded:
                    excluded.add(cid)
                    changed = True
        return excluded

    @staticmethod
    def parse_channels(payload: str) -> dict[str, dict[str, str]]:
        channels: dict[str, dict[str, str]] = {}
        for rec in parse_records(payload):
            cid = str(rec.get("cid", ""))
            if not cid:
                continue
            channels[cid] = {
                "pid": str(rec.get("pid", "")),
                "name": str(rec.get("channel_name", "")),
            }
        return channels

    def build_visible(
        self,
        raw_voice: list[dict[str, str]],
        channels: dict[str, dict[str, str]],
        excluded: set[str],
    ) -> dict[str, dict[str, str]]:
        visible: dict[str, dict[str, str]] = {}
        for rec in raw_voice:
            cid = str(rec.get("cid", ""))
            if cid in excluded:
                continue
            dbid = self.client_dbid(rec)
            channel = channels.get(cid, {})
            visible[dbid] = {
                "client_dbid": dbid,
                "nickname": str(rec.get("client_nickname", "")),
                "client_uid": str(rec.get("client_unique_identifier", "")),
                "channel_id": cid,
                "channel": str(channel.get("name", "")),
            }
        return visible

    def log_changes(self, visible: dict[str, dict[str, str]]) -> None:
        if self.prev_visible is None:
            self.log("snapshot", clients=len(visible))
            self.prev_visible = visible
            return
        old = self.prev_visible
        for dbid, client in visible.items():
            if dbid not in old:
                self.log(
                    "join",
                    client_dbid=to_id(dbid),
                    nickname=client["nickname"],
                    channel_id=to_id(client["channel_id"]),
                    channel=client["channel"],
                )
        for dbid, client in old.items():
            if dbid not in visible:
                self.log(
                    "leave",
                    client_dbid=to_id(dbid),
                    nickname=client["nickname"],
                    channel_id=to_id(client["channel_id"]),
                    channel=client["channel"],
                )
        for dbid, client in visible.items():
            if dbid in old and old[dbid]["channel_id"] != client["channel_id"]:
                prior = old[dbid]
                self.log(
                    "move",
                    client_dbid=to_id(dbid),
                    nickname=client["nickname"],
                    from_channel_id=to_id(prior["channel_id"]),
                    from_channel=prior["channel"],
                    to_channel_id=to_id(client["channel_id"]),
                    to_channel=client["channel"],
                )
        self.prev_visible = visible

    def log_title_error_throttled(self, key: str, error: str) -> None:
        now = time.monotonic()
        if self.last_title_error_key != key or now - self.last_title_error_ts >= 60:
            self.log("title_error", channel_id=to_id(self.track_channel_id), error=error)
            self.last_title_error_key = key
            self.last_title_error_ts = now

    def maybe_update_title(
        self,
        current_name: str | None,
        days: int | None,
        last_seen: date | None,
        channels: dict[str, dict[str, str]],
    ) -> str | None:
        if current_name is None:
            self.log_title_error_throttled(
                "missing", f"channel {self.track_channel_id} not found"
            )
            return None
        if not current_name.startswith(TITLE_PREFIX):
            if current_name != self.last_skipped_name:
                self.log(
                    "title_skipped",
                    channel_id=to_id(self.track_channel_id),
                    channel=current_name,
                )
                self.last_skipped_name = current_name
            return current_name
        if days is None or last_seen is None:
            return current_name

        desired = title_for(days, last_seen)
        if desired == current_name:
            return current_name
        now = time.monotonic()
        if (
            self.last_title_attempt_desired == desired
            and now - self.last_title_attempt_ts < 60
        ):
            return current_name
        self.last_title_attempt_ts = now
        self.last_title_attempt_desired = desired
        cmd = (
            "channeledit cid="
            + ts3_escape(self.track_channel_id)
            + " channel_name="
            + ts3_escape(desired)
        )
        try:
            if self.client is None:
                raise TS3Error("not connected")
            self.client.command(cmd)
        except Exception as exc:
            if isinstance(exc, OSError) and self.client is not None:
                self.client.close()
                self.client = None
            self.log(
                "title_error",
                channel_id=to_id(self.track_channel_id),
                error=str(exc),
            )
            return current_name
        channels[self.track_channel_id]["name"] = desired
        self.log(
            "title_update",
            channel_id=to_id(self.track_channel_id),
            **{"from": current_name, "to": desired},
        )
        return desired

    def record_browntown_join(self) -> None:
        try:
            if self.client is None:
                raise TS3Error("not connected")
            payload = self.client.command(
                "channelinfo cid=" + ts3_escape(self.track_channel_id)
            )
            records = parse_records(payload)
            current_description = (
                str(records[0].get("channel_description", "")) if records else ""
            )
            entry = format_eastern_timestamp(datetime.now(timezone.utc))
            new_description = append_join_history(current_description, entry)
            if len(new_description) > MAX_DESCRIPTION_LENGTH:
                self.log(
                    "description_error",
                    channel_id=to_id(self.track_channel_id),
                    error="description exceeds maximum length",
                )
                return
            self.client.command(
                "channeledit cid="
                + ts3_escape(self.track_channel_id)
                + " channel_description="
                + ts3_escape(new_description)
            )
            self.log(
                "description_update",
                channel_id=to_id(self.track_channel_id),
                entry=entry,
            )
        except Exception as exc:
            if isinstance(exc, OSError) and self.client is not None:
                self.client.close()
                self.client = None
            self.log(
                "description_error",
                channel_id=to_id(self.track_channel_id),
                error=str(exc),
            )

    def build_metrics(
        self,
        visible: dict[str, dict[str, str]],
        channels: dict[str, dict[str, str]],
        excluded: set[str],
        tracker: tuple[int, date] | None,
        success_ts: int,
    ) -> str:
        lines = [
            "# HELP teamspeak_poll_success 1 if the last ServerQuery poll succeeded, else 0.",
            "# TYPE teamspeak_poll_success gauge",
            "teamspeak_poll_success 1",
            "# HELP teamspeak_last_successful_poll_timestamp_seconds Unix time of the last successful poll.",
            "# TYPE teamspeak_last_successful_poll_timestamp_seconds gauge",
            f"teamspeak_last_successful_poll_timestamp_seconds {success_ts}",
            "# HELP teamspeak_clients_online Visible online voice clients (query clients and excluded channels omitted).",
            "# TYPE teamspeak_clients_online gauge",
            f"teamspeak_clients_online {len(visible)}",
            "# HELP teamspeak_client_online Online voice client presence (stable identity is client_dbid).",
            "# TYPE teamspeak_client_online gauge",
        ]
        def id_sort(value: str) -> tuple[int, object]:
            return (0, int(value)) if re.fullmatch(r"-?\d+", value) else (1, value)

        for dbid in sorted(visible, key=id_sort):
            client = visible[dbid]
            lines.append(
                'teamspeak_client_online{client_dbid="%s",channel_id="%s"} 1'
                % (_label_escape(dbid), _label_escape(client["channel_id"]))
            )
        lines.extend(
            [
                "# HELP teamspeak_client_info Current nickname and unique id for an online client.",
                "# TYPE teamspeak_client_info gauge",
            ]
        )
        for dbid in sorted(visible, key=id_sort):
            client = visible[dbid]
            lines.append(
                'teamspeak_client_info{client_dbid="%s",client_uid="%s",nickname="%s"} 1'
                % (
                    _label_escape(dbid),
                    _label_escape(client["client_uid"]),
                    _label_escape(client["nickname"]),
                )
            )
        counts: dict[str, int] = {}
        for client in visible.values():
            counts[client["channel_id"]] = counts.get(client["channel_id"], 0) + 1
        lines.extend(
            [
                "# HELP teamspeak_channel_clients Visible clients in each non-excluded channel.",
                "# TYPE teamspeak_channel_clients gauge",
            ]
        )
        for cid in sorted(channels, key=id_sort):
            if cid in excluded:
                continue
            lines.append(
                'teamspeak_channel_clients{channel_id="%s"} %d'
                % (_label_escape(cid), counts.get(cid, 0))
            )
        lines.extend(
            [
                "# HELP teamspeak_channel_info Channel id to current name mapping.",
                "# TYPE teamspeak_channel_info gauge",
            ]
        )
        for cid in sorted(channels, key=id_sort):
            if cid in excluded:
                continue
            lines.append(
                'teamspeak_channel_info{channel_id="%s",channel_name="%s"} 1'
                % (_label_escape(cid), _label_escape(channels[cid]["name"]))
            )
        if tracker is not None:
            days, _last_seen = tracker
            lines.extend(
                [
                    "# HELP teamspeak_days_since_seen Days since the tracked person was last seen.",
                    "# TYPE teamspeak_days_since_seen gauge",
                    'teamspeak_days_since_seen{person="%s"} %d'
                    % (_label_escape(self.track_person), days),
                ]
            )
        return "\n".join(lines) + "\n"

    def build_failure_metrics(self) -> str:
        lines = [
            "# HELP teamspeak_poll_success 1 if the last ServerQuery poll succeeded, else 0.",
            "# TYPE teamspeak_poll_success gauge",
            "teamspeak_poll_success 0",
        ]
        if self.last_success_ts is not None:
            lines.extend(
                [
                    "# HELP teamspeak_last_successful_poll_timestamp_seconds Unix time of the last successful poll.",
                    "# TYPE teamspeak_last_successful_poll_timestamp_seconds gauge",
                    f"teamspeak_last_successful_poll_timestamp_seconds {self.last_success_ts}",
                ]
            )
        return "\n".join(lines) + "\n"

    def poll_once(self) -> None:
        if self.client is None:
            self.client = TS3Client(
                self.host,
                self.port,
                self.query_user,
                self.query_password,
                self.virtualserver_id,
            )
            self.client.connect()

        clients_payload = self.client.command("clientlist -uid")
        channels_payload = self.client.command("channellist")
        clients = parse_records(clients_payload)
        channels = self.parse_channels(channels_payload)

        db_records: list[dict[str, str]] = []
        try:
            db_payload = self.client.command(
                "clientdbinfo cldbid=" + ts3_escape(self.track_client_dbid)
            )
            db_records = parse_records(db_payload)
        except TS3CommandError:
            db_records = []

        raw_voice = [c for c in clients if str(c.get("client_type", "0")) == "0"]
        excluded = self.excluded_channels(channels)
        visible = self.build_visible(raw_voice, channels, excluded)

        track_cid = self.track_channel_id
        current_channel = channels.get(track_cid)
        current_name = current_channel["name"] if current_channel else None

        today = eastern_date(datetime.now(timezone.utc))
        online = any(self.client_dbid(c) == self.track_client_dbid for c in raw_voice)
        db_last: date | None = None
        if db_records:
            parsed = parse_ts(db_records[0].get("client_lastconnected"))
            if parsed is not None:
                db_last = eastern_date(parsed)
        title_last = parse_title_date(current_name)

        if online:
            last_seen = today
        else:
            candidates = [d for d in (db_last, title_last) if d is not None]
            last_seen = max(candidates) if candidates else None
        tracker: tuple[int, date] | None = None
        days: int | None = None
        if last_seen is None:
            self.log(
                "track_error",
                error=f"no last-seen date for client {self.track_client_dbid}",
            )
        else:
            days = max(0, (today - last_seen).days)
            tracker = (days, last_seen)

        self.log_changes(visible)
        updated_name = self.maybe_update_title(current_name, days, last_seen, channels)
        if updated_name is not None and current_channel is not None:
            channels[track_cid]["name"] = updated_name

        join_detected = self.prev_browntown_online is False and online
        if join_detected:
            self.record_browntown_join()

        success_ts = int(time.time())
        metrics = self.build_metrics(visible, channels, excluded, tracker, success_ts)
        self.last_success_ts = success_ts
        self.set_metrics(metrics)
        self.prev_browntown_online = online

    def handle_failure(self, exc: Exception) -> None:
        self.log("poll_error", error=f"{type(exc).__name__}: {exc}")
        if self.client is not None:
            self.client.close()
            self.client = None
        self.set_metrics(self.build_failure_metrics())

    def run(self) -> None:
        self.log(
            "start",
            host=self.host,
            port=self.port,
            poll_interval_seconds=self.poll_interval,
        )
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                self.handle_failure(exc)
            if self._stop.wait(self.poll_interval):
                break
        if self.client is not None:
            self.client.close()
            self.client = None


class MetricsHandler(BaseHTTPRequestHandler):
    server_version = "teamspeak-exporter"
    state: Exporter

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/metrics":
            body = self.state.get_metrics().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/healthz":
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            body = b"not found\n"
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


def load_config() -> dict[str, object]:
    password = os.environ.get("TS3_QUERY_PASSWORD", "")
    if not password:
        raise SystemExit("TS3_QUERY_PASSWORD is required")

    def int_env(name: str, default: int) -> int:
        raw = os.environ.get(name)
        if raw is None or raw == "":
            return default
        try:
            return int(raw)
        except ValueError:
            raise SystemExit(f"{name} must be an integer")

    return {
        "host": os.environ.get("TS3_HOST", "teamspeak.default.svc.cluster.local"),
        "port": int_env("TS3_PORT", 10011),
        "query_user": os.environ.get("TS3_QUERY_USER", "serveradmin"),
        "query_password": password,
        "virtualserver_id": os.environ.get("TS3_VIRTUALSERVER_ID", "1"),
        "exclude_channel_ids": [
            part.strip()
            for part in os.environ.get("TS3_EXCLUDE_CHANNEL_IDS", "2").split(",")
            if part.strip()
        ],
        "track_channel_id": os.environ.get("TS3_TRACK_CHANNEL_ID", "169"),
        "track_client_dbid": os.environ.get("TS3_TRACK_CLIENT_DBID", "2030"),
        "track_person": os.environ.get("TS3_TRACK_PERSON", "browntown"),
        "poll_interval": int_env("TS3_POLL_INTERVAL_SECONDS", 10),
        "listen_port": int_env("TS3_LISTEN_PORT", 9100),
    }


def main() -> None:
    config = load_config()
    state = Exporter(config)
    MetricsHandler.state = state
    httpd = HTTPServer(("0.0.0.0", int(config["listen_port"])), MetricsHandler)
    http_thread = threading.Thread(
        target=httpd.serve_forever, name="metrics-http", daemon=True
    )
    http_thread.start()

    def request_stop(signum: int, frame: object) -> None:
        state.stop()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        state.run()
    finally:
        if state.client is not None:
            state.client.close()
            state.client = None
        httpd.shutdown()
        httpd.server_close()


if __name__ == "__main__":
    main()
