"""Console logs: backwards paging across rotation, filters, and the live tail."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from robomp.config import Settings
from robomp.db import close_database
from robomp.log_reader import LOG_NAME, LogFilter, LogTail
from robomp.redaction import Redactor
from tests.console_support import AUTH, make_app, open_or_locked


def _line(msg: str, level: str = "INFO", logger: str = "robomp.queue", **fields: Any) -> str:
    return json.dumps({"ts": "2026-12-20T10:00:00Z", "level": level, "logger": logger, "msg": msg, **fields}) + "\n"


def _seed_logs(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    # The rotated sibling holds the oldest lines.
    (log_dir / f"{LOG_NAME}.1").write_text(_line("old-1") + _line("old-2", level="ERROR"), encoding="utf-8")
    (log_dir / LOG_NAME).write_text(
        _line("dispatch", delivery="d-1", key="octo/widget#3")
        + "{not json}\n"
        + _line("skip", logger="robomp.server", repo="octo/other")
        + _line("retry scheduled", level="WARNING", delivery="d-2", repo="octo/widget")
        + _line("half-writ", level="INFO").rstrip("\n"),  # partial final line: not yet an entry
        encoding="utf-8",
    )


def _msgs(body: dict[str, Any]) -> list[str]:
    return [entry["msg"] for entry in body["entries"]]


def test_logs_page_backwards_across_rotation(settings: Settings) -> None:
    _seed_logs(settings.log_dir)
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        newest = client.get("/api/logs?limit=2").json()
        older = client.get(f"/api/logs?limit=3&cursor={newest['next_cursor']}").json()
        oldest = client.get(f"/api/logs?limit=3&cursor={older['next_cursor']}").json()
        everything = client.get("/api/logs?limit=50").json()
        bad_cursor = client.get("/api/logs?cursor=xyz")
    close_database()

    assert _msgs(newest) == ["skip", "retry scheduled"]  # newest last
    assert _msgs(older) == ["old-2", "dispatch", "{not json}"]
    assert older["entries"][2]["level"] == "RAW"
    assert _msgs(oldest) == ["old-1"]
    assert oldest["next_cursor"] is None
    assert _msgs(everything) == ["old-1", "old-2", "dispatch", "{not json}", "skip", "retry scheduled"]
    assert everything["next_cursor"] is None
    ids = [entry["id"] for entry in everything["entries"]]
    assert len(set(ids)) == len(ids)
    assert bad_cursor.status_code == 400


def test_logs_filters(settings: Settings) -> None:
    _seed_logs(settings.log_dir)
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        warnings = client.get("/api/logs?level=warn").json()
        server = client.get("/api/logs?logger=robomp.server").json()
        widget = client.get("/api/logs?repo=octo/widget").json()
        delivery = client.get("/api/logs?delivery=d-1").json()
        text = client.get("/api/logs?q=SCHEDULED").json()
        bad_level = client.get("/api/logs?level=loud")
    close_database()

    assert _msgs(warnings) == ["old-2", "retry scheduled"]
    assert _msgs(server) == ["skip"]
    assert _msgs(widget) == ["dispatch", "retry scheduled"]
    assert _msgs(delivery) == ["dispatch"]
    assert delivery["entries"][0]["fields"] == {"delivery": "d-1", "key": "octo/widget#3"}
    assert _msgs(text) == ["retry scheduled"]
    assert bad_level.status_code == 400


@pytest.mark.parametrize("is_open", [False, True], ids=["token", "open"])
def test_logs_hide_secrets_and_cannot_be_searched_for_them(settings: Settings, is_open: bool) -> None:
    secret = "hook-secret-0123"
    settings.github_webhook_secret = SecretStr(secret)
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    log = settings.log_dir / LOG_NAME
    log.write_text(
        _line("start")
        + _line(f"sent {secret}", repo="octo/widget", nested={"values": [secret]})
        + f"not json {secret}\n",
        encoding="utf-8",
    )
    app, headers = open_or_locked(settings, is_open=is_open)
    with TestClient(app, headers=headers) as client:
        page = client.get("/api/logs")
        found = client.get("/api/logs?q=sent").json()
        guessed = client.get("/api/logs?q=hook-secret-0").json()
    close_database()

    marker = "<redacted:GITHUB_WEBHOOK_SECRET>"
    assert secret not in page.text
    assert _msgs(page.json()) == ["start", f"sent {marker}", f"not json {marker}"]
    assert page.json()["entries"][1]["fields"] == {"repo": "octo/widget", "nested": {"values": [marker]}}
    assert _msgs(found) == [f"sent {marker}"]
    assert guessed["entries"] == []

    tail = LogTail(
        settings.log_dir,
        LogFilter(),
        Redactor(settings.secret_values()),
        cursor=f"{log.stat().st_ino}:0",
    )
    assert [entry["msg"] for entry in tail.poll()[0]] == [f"sent {marker}", f"not json {marker}"]


def test_log_tail_follows_appends_rotation_and_truncation(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    live = log_dir / LOG_NAME
    live.write_text(_line("before the tail"), encoding="utf-8")
    tail = LogTail(log_dir, LogFilter(), Redactor())
    assert tail.poll() == ([], False)

    split = _line("split line")
    with live.open("a", encoding="utf-8") as fh:
        fh.write(_line("appended") + split[:20])
    assert [entry["msg"] for entry in tail.poll()[0]] == ["appended"]

    # Rotation: the rest of the partial line lands in the old file, which is renamed to `.1`.
    with live.open("a", encoding="utf-8") as fh:
        fh.write(split[20:] + _line("last before rotation"))
    live.rename(log_dir / f"{LOG_NAME}.1")
    live.write_text(_line("first after rotation"), encoding="utf-8")
    assert [entry["msg"] for entry in tail.poll()[0]] == ["split line", "last before rotation", "first after rotation"]

    live.write_text(_line("after truncation"), encoding="utf-8")
    assert [entry["msg"] for entry in tail.poll()[0]] == ["after truncation"]


def test_log_tail_resumes_strictly_after_a_cursor(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / LOG_NAME).write_text(_line("one") + _line("two") + _line("three"), encoding="utf-8")
    inode = (log_dir / LOG_NAME).stat().st_ino
    tail = LogTail(log_dir, LogFilter(), Redactor(), cursor=f"{inode}:0")
    assert [entry["msg"] for entry in tail.poll()[0]] == ["two", "three"]


async def _first_sse_body(app: FastAPI, path: str, query: str) -> bytes:
    """Drive one SSE request through the ASGI app until a `log` event arrives, then disconnect."""
    body = b""
    disconnect = asyncio.Event()

    async def receive() -> dict[str, Any]:
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        nonlocal body
        if message["type"] == "http.response.body":
            body += message.get("body", b"")
            if b"event: log" in body:
                disconnect.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": [(name.lower().encode(), value.encode()) for name, value in AUTH.items()],
        "client": ("test", 1),
        "server": ("test", 80),
        "app": app,
    }
    await asyncio.wait_for(app(scope, receive, send), timeout=10)
    return body


def test_log_stream_emits_new_lines_as_events(settings: Settings) -> None:
    _seed_logs(settings.log_dir)
    inode = (settings.log_dir / LOG_NAME).stat().st_ino
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        body = client.portal.call(_first_sse_body, app, "/api/logs/stream", f"cursor={inode}:0&level=warning")
    close_database()

    text = body.decode()
    assert "event: log" in text
    data = json.loads(text.split("event: log\ndata: ", 1)[1].split("\n", 1)[0])
    assert data["msg"] == "retry scheduled"
    assert f"id: {data['id']}" in text


def test_log_tail_drains_every_rotated_file_in_order(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    live = log_dir / LOG_NAME
    live.write_text(_line("seen"), encoding="utf-8")
    tail = LogTail(log_dir, LogFilter(), Redactor())
    with live.open("a", encoding="utf-8") as fh:
        fh.write("".join(_line(f"first-{n}") for n in range(5)))
    live.rename(log_dir / f"{LOG_NAME}.1")
    live.write_text("".join(_line(f"second-{n}") for n in range(5)), encoding="utf-8")
    (log_dir / f"{LOG_NAME}.1").rename(log_dir / f"{LOG_NAME}.2")
    live.rename(log_dir / f"{LOG_NAME}.1")
    live.write_text(_line("live"), encoding="utf-8")

    seen: list[str] = []
    more = True
    while more:  # a tiny budget forces many bounded batches
        entries, more = tail.poll(200)
        seen.extend(entry["msg"] for entry in entries)
    assert seen == [*(f"first-{n}" for n in range(5)), *(f"second-{n}" for n in range(5)), "live"]


def test_log_cursors_cannot_address_other_files(settings: Settings) -> None:
    _seed_logs(settings.log_dir)
    other = settings.log_dir / "other.jsonl"
    other.write_text(_line("not a robomp log line"), encoding="utf-8")
    foreign = f"{other.stat().st_ino}:{other.stat().st_size}"
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        page = client.get(f"/api/logs?cursor={foreign}").json()
    close_database()
    assert page == {"entries": [], "next_cursor": None}
    tail = LogTail(settings.log_dir, LogFilter(), Redactor(), cursor=f"{other.stat().st_ino}:0")
    assert tail.poll()[0] == []
