"""Run traces: session JSONL windowing, truncation, cursors, full entries and the SSE stream."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from robomp.config import Settings, load_settings, reset_settings_cache
from robomp.db import Database, close_database, issue_key
from robomp.trace import ARG_LIMIT, TEXT_LIMIT, parse_iso
from tests.console_support import AUTH, REPO, add_event, db_of, make_app, open_or_locked

STEM_A = "2026-01-01T00-00-00-000Z_a"
STEM_B = "2026-01-02T00-00-00-000Z_b"


def _ts(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _message(at: datetime, message: dict[str, Any]) -> dict[str, Any]:
    return {"type": "message", "id": "x", "parentId": None, "timestamp": _ts(at), "message": message}


def _write(path: Path, records: list[dict[str, Any]]) -> None:
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


def _finished_run(db: Database, session_dir: Path) -> tuple[datetime, datetime]:
    """A done run on issue #1 whose session lives in `session_dir`; returns its (start, finish)."""
    db.upsert_issue(key=issue_key(REPO, 1), repo=REPO, number=1, state="fixing", session_dir=str(session_dir))
    add_event(db, "run", number=1)
    assert db.claim_next_event().delivery_id == "run"
    time.sleep(0.05)
    db.mark_event("run", "done")
    record = db.run_record("run")
    started, finished = parse_iso(record.started_at), parse_iso(record.finished_at)
    assert started is not None and finished is not None
    return started, finished


def _write_sessions(session_dir: Path, started: datetime, finished: datetime) -> None:
    before = started - timedelta(seconds=30)
    _write(
        session_dir / f"{STEM_A}.jsonl",
        [
            {"type": "session", "version": 3, "id": "s", "timestamp": _ts(before), "cwd": "/w"},
            _message(before, {"role": "user", "content": [{"type": "text", "text": "an earlier run"}]}),
            _message(started - timedelta(seconds=2), {"role": "user", "content": [{"type": "text", "text": "fix #1"}]}),
            _message(
                started - timedelta(seconds=1),
                {
                    "role": "assistant",
                    "model": "claude-x",
                    "usage": {"input": 10, "output": 20, "cost": {"total": 0.5}},
                    "content": [
                        {"type": "thinking", "thinking": "let me look"},
                        {"type": "text", "text": "Looking."},
                        {
                            "type": "toolCall",
                            "id": "call-1",
                            "name": "write",
                            "arguments": json.dumps({"path": "a.py", "content": "y" * (ARG_LIMIT + 10)}),
                        },
                    ],
                },
            ),
        ],
    )
    _write(
        session_dir / f"{STEM_B}.jsonl",
        [
            _message(
                started - timedelta(milliseconds=500),
                {
                    "role": "toolResult",
                    "toolCallId": "call-1",
                    "toolName": "write",
                    "isError": True,
                    "content": [{"type": "text", "text": "z" * (TEXT_LIMIT + 100)}],
                },
            ),
            {"type": "model_change", "id": "m", "timestamp": _ts(started), "model": "anthropic/claude-y"},
            _message(
                finished + timedelta(seconds=30),
                {"role": "user", "content": [{"type": "text", "text": "a later run"}]},
            ),
        ],
    )


@pytest.mark.parametrize("is_open", [False, True], ids=["token", "open"])
def test_traces_hide_secrets_before_anything_is_cut(settings: Settings, is_open: bool) -> None:
    secret = 'hook-"secret"/0123'
    settings.github_webhook_secret = SecretStr(secret)
    run_token = "rrt_" + "0a" * 32
    session_dir = settings.workspace_root / "octo__widget__1" / ".omp-session"
    session_dir.mkdir(parents=True)
    app, headers = open_or_locked(settings, is_open=is_open)
    with TestClient(app, headers=headers) as client:
        started, _ = _finished_run(db_of(app), session_dir)
        call = {
            "type": "toolCall",
            "id": "call-1",
            "name": "write",
            # As a model sends them: JSON text, here with a JSON document in it.
            "arguments": json.dumps(
                {
                    "content": json.dumps({"token": secret}),
                    "long": "y" * (ARG_LIMIT - 6) + secret,
                    secret: [run_token],
                }
            ),
        }
        _write(
            session_dir / f"{STEM_A}.jsonl",
            [
                _message(started, {"role": "user", "content": "z" * (TEXT_LIMIT - 6) + secret + "tail"}),
                _message(started, {"role": "assistant", "model": secret, "content": [call]}),
                _message(started, {"role": "bashExecution", "command": "env", "output": f"TOKEN={run_token}"}),
            ],
        )
        # An agent can write session files too, and name them.
        _write(
            session_dir / f"{run_token}.jsonl",
            [_message(started, {"role": "user", "content": "named after a secret"})],
        )
        listed = client.get("/api/runs/run/trace")
        with client.stream("GET", "/api/runs/run/trace/stream") as resp:
            streamed = "".join(resp.iter_text())
        full = [client.get(f"/api/runs/run/trace/{STEM_A}:{line}") for line in (1, 2, 3)]
    close_database()

    for text in (listed.text, streamed, *(resp.text for resp in full)):
        assert "secret" not in text.replace("GITHUB_WEBHOOK_SECRET", "")
        assert "hook-" not in text
        assert run_token not in text
    marker = "<redacted:GITHUB_WEBHOOK_SECRET>"
    prompt, call_entry, note = listed.json()["entries"]
    assert prompt["text"] == "z" * (TEXT_LIMIT - 6) + marker[:6]
    assert full[0].json()["text"] == "z" * (TEXT_LIMIT - 6) + marker + "tail"
    assert prompt["full_length"] == len(full[0].json()["text"])
    assert call_entry["model"] == marker
    assert json.loads(call_entry["tool"]["args"]["content"]) == {"token": marker}
    assert call_entry["tool"]["args"]["long"] == "y" * (ARG_LIMIT - 6) + marker[:6]
    assert call_entry["tool"]["args"][marker] == ["<redacted:run token>"]
    assert note["text"] == "$ env\nTOKEN=<redacted:run token>"
    assert streamed.count("event: entry") == 3


@pytest.mark.parametrize("is_open", [False, True], ids=["token", "open"])
def test_a_tool_result_reveals_no_secret_on_any_endpoint(
    env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, is_open: bool
) -> None:
    gateway_token, run_token, quoted = "gateway-token-value", "rrt_" + "0b" * 32, 'web"hook\\value'
    manifest = tmp_path / "robomp.toml"
    manifest.write_text(
        '[gateway]\ntype = "openai-compat"\nurl = "http://gateway.test:4000"\ntoken_env = "MY_GATEWAY_TOKEN"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("MY_GATEWAY_TOKEN", gateway_token)
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", quoted)
    reset_settings_cache()
    settings = load_settings(manifest)
    settings.ensure_paths()
    output = f"MY_GATEWAY_TOKEN={gateway_token}\nrun={run_token}\n" + json.dumps({"hook": quoted})
    clean = (
        "MY_GATEWAY_TOKEN=<redacted:MY_GATEWAY_TOKEN>\nrun=<redacted:run token>\n"
        '{"hook": "<redacted:GITHUB_WEBHOOK_SECRET>"}'
    )
    session_dir = settings.workspace_root / "octo__widget__1" / ".omp-session"
    session_dir.mkdir(parents=True)
    app, headers = open_or_locked(settings, is_open=is_open)
    with TestClient(app, headers=headers) as client:
        db = db_of(app)
        started, _ = _finished_run(db, session_dir)
        content = [{"type": "text", "text": output}]
        _write(
            session_dir / f"{STEM_A}.jsonl",
            [_message(started, {"role": "toolResult", "toolCallId": "c", "content": content})],
        )
        db.log_tool_call(issue_key=f"{REPO}#1", tool="t", args={"a": output}, result={"r": output}, error=output)
        listed = client.get("/api/runs/run/trace").json()["entries"]
        single = client.get(f"/api/runs/run/trace/{STEM_A}:1").json()
        with client.stream("GET", "/api/runs/run/trace/stream") as resp:
            frames = "".join(resp.iter_text())
        [stored] = db.tool_calls_between(f"{REPO}#1", "0", "9")
    close_database()

    streamed = json.loads(frames.split("data: ", 1)[1].split("\n", 1)[0])
    assert [entry["text"] for entry in (*listed, single, streamed)] == [clean] * 3
    assert (stored.args, stored.result, stored.error) == ({"a": clean}, {"r": clean}, clean)


def test_trace_windows_across_session_files_and_truncates(settings: Settings, tmp_path: Path) -> None:
    session_dir = settings.workspace_root / "octo__widget__1" / ".omp-session"
    session_dir.mkdir(parents=True)
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        started, finished = _finished_run(db_of(app), session_dir)
        _write_sessions(session_dir, started, finished)
        body = client.get("/api/runs/run/trace").json()
        resumed = client.get(f"/api/runs/run/trace?cursor={STEM_A}:4.1&limit=2").json()
        tail = client.get("/api/runs/run/trace?tail=2").json()
        detail = client.get("/api/runs/run").json()
        bad_cursor = client.get("/api/runs/run/trace?cursor=nonsense")
    close_database()

    ids = [entry["id"] for entry in body["entries"]]
    assert ids == [f"{STEM_A}:3", f"{STEM_A}:4", f"{STEM_A}:4.1", f"{STEM_A}:4.2", f"{STEM_B}:1", f"{STEM_B}:2"]
    kinds = [entry["kind"] for entry in body["entries"]]
    assert kinds == ["prompt", "thinking", "assistant", "tool_call", "tool_result", "model_change"]
    assert body["live"] is False
    assert body["next_cursor"] == f"{STEM_B}:2"

    prompt, _, _, call, result, model = body["entries"]
    assert prompt["text"] == "fix #1"
    assert call["tool"]["name"] == "write" and call["tool"]["call_id"] == "call-1"
    assert len(call["tool"]["args"]["content"]) == ARG_LIMIT and call["truncated"] is True
    # Usage and model ride on the last entry of the assistant message only.
    assert call["usage"] == {"input_tokens": 10, "output_tokens": 20, "cost_usd": 0.5}
    assert call["model"] == "claude-x"
    assert result["result"] == {"call_id": "call-1", "is_error": True}
    assert len(result["text"]) == TEXT_LIMIT
    assert result["truncated"] is True and result["full_length"] == TEXT_LIMIT + 100
    assert model["model"] == "anthropic/claude-y"

    assert [entry["id"] for entry in resumed["entries"]] == [f"{STEM_A}:4.2", f"{STEM_B}:1"]
    assert resumed["next_cursor"] == f"{STEM_B}:1"
    assert [entry["id"] for entry in tail["entries"]] == [f"{STEM_B}:1", f"{STEM_B}:2"]
    assert detail["trace_available"] is True
    assert bad_cursor.status_code == 400


def test_trace_entry_endpoint_returns_the_full_entry(settings: Settings, tmp_path: Path) -> None:
    session_dir = settings.workspace_root / "octo__widget__1" / ".omp-session"
    session_dir.mkdir(parents=True)
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        started, finished = _finished_run(db_of(app), session_dir)
        _write_sessions(session_dir, started, finished)
        result = client.get(f"/api/runs/run/trace/{STEM_B}:1").json()
        call = client.get(f"/api/runs/run/trace/{STEM_A}:4.2").json()
        outside_window = client.get(f"/api/runs/run/trace/{STEM_A}:2")
        no_such_part = client.get(f"/api/runs/run/trace/{STEM_A}:4.9")
    close_database()

    assert len(result["text"]) == TEXT_LIMIT + 100
    assert "truncated" not in result
    assert len(call["tool"]["args"]["content"]) == ARG_LIMIT + 10
    assert outside_window.status_code == 404
    assert no_such_part.status_code == 404


def _sse_events(text: str) -> list[tuple[str, str | None, Any]]:
    events = []
    for block in text.split("\n\n"):
        fields: dict[str, str] = {}
        for line in block.splitlines():
            if line.startswith(":"):
                continue
            name, _, value = line.partition(": ")
            fields[name] = value
        if "event" in fields:
            events.append((fields["event"], fields.get("id"), json.loads(fields["data"])))
    return events


def test_trace_stream_replays_then_ends_for_a_finished_run(settings: Settings, tmp_path: Path) -> None:
    session_dir = settings.workspace_root / "octo__widget__1" / ".omp-session"
    session_dir.mkdir(parents=True)
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        started, finished = _finished_run(db_of(app), session_dir)
        _write_sessions(session_dir, started, finished)
        with client.stream("GET", "/api/runs/run/trace/stream") as resp:
            assert resp.headers["content-type"].startswith("text/event-stream")
            assert resp.headers["cache-control"] == "no-cache"
            assert resp.headers["x-accel-buffering"] == "no"
            text = resp.read().decode()
        with client.stream("GET", f"/api/runs/run/trace/stream?cursor={STEM_B}:1") as resp:
            resumed = _sse_events(resp.read().decode())
    close_database()

    events = _sse_events(text)
    names = [name for name, _, _ in events]
    assert names == ["entry"] * 6 + ["state", "end"]
    assert [event_id for name, event_id, _ in events if name == "entry"][-1] == f"{STEM_B}:2"
    assert events[-2][2] == {"state": "done"}
    assert [name for name, _, _ in resumed] == ["entry", "state", "end"]
    assert resumed[0][1] == f"{STEM_B}:2"


def _prompt(at: datetime, text: str) -> dict[str, Any]:
    return _message(at, {"role": "user", "content": [{"type": "text", "text": text}]})


def _running_run(db: Database, session_dir: Path) -> datetime:
    db.upsert_issue(key=issue_key(REPO, 1), repo=REPO, number=1, state="fixing", session_dir=str(session_dir))
    add_event(db, "run", number=1)
    assert db.claim_next_event().delivery_id == "run"
    started = parse_iso(db.run_record("run").started_at)
    assert started is not None
    return started


def _texts(body: dict[str, Any]) -> list[str]:
    return [entry.get("text") for entry in body["entries"]]


def test_trace_merges_files_by_timestamp_and_resumes_in_that_order(settings: Settings) -> None:
    session_dir = settings.workspace_root / "octo__widget__1" / ".omp-session"
    session_dir.mkdir(parents=True)
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        started = _running_run(db_of(app), session_dir)
        at = [started + timedelta(milliseconds=10 * n) for n in range(1, 5)]
        _write(session_dir / f"{STEM_A}.jsonl", [_prompt(at[0], "one"), _prompt(at[2], "three")])
        _write(session_dir / f"{STEM_B}.jsonl", [_prompt(at[1], "two")])
        first = client.get("/api/runs/run/trace").json()
        with (session_dir / f"{STEM_A}.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(_prompt(at[3], "four")) + "\n")
        resumed = client.get(f"/api/runs/run/trace?cursor={first['next_cursor']}").json()
        after_two = client.get(f"/api/runs/run/trace?cursor={STEM_B}:1").json()
    close_database()

    assert _texts(first) == ["one", "two", "three"]
    assert _texts(resumed) == ["four"]
    assert _texts(after_two) == ["three", "four"]


def test_a_retried_run_shows_no_trace_or_tools_from_earlier_attempts(settings: Settings) -> None:
    session_dir = settings.workspace_root / "octo__widget__1" / ".omp-session"
    session_dir.mkdir(parents=True)
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        db = db_of(app)
        started, finished = _finished_run(db, session_dir)
        _write_sessions(session_dir, started, finished)
        db.log_tool_call(issue_key=issue_key(REPO, 1), tool="later_work", args={})
        assert client.post("/api/runs/run/retry").status_code == 200
        record = db.run_record("run")
        trace = client.get("/api/runs/run/trace").json()
        tools = client.get("/api/runs/run/tools").json()
    close_database()

    assert (record.started_at, record.finished_at) == (None, None)
    assert trace["entries"] == [] and trace["live"] is True
    assert tools == {"calls": []}


def test_release_runs_resolve_their_release_key(settings: Settings) -> None:
    from robomp.tasks import release_tag

    payload = {
        "action": "completed",
        "workflow_run": {"head_commit": {"message": "chore: bump version to 1.2.3"}, "html_url": "u"},
        "repository": {"full_name": REPO},
    }
    tag = release_tag(settings, payload)
    assert tag == "v1.2.3"
    session_dir = settings.workspace_root / "octo__widget__release" / f".omp-session-{tag}"
    session_dir.mkdir(parents=True)
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        db = db_of(app)
        db.upsert_release(repo=REPO, tag=tag, version="1.2.3", current_sha="a" * 40, session_dir=str(session_dir))
        db.record_event(
            delivery_id="ci", event_type="workflow_run", repo=REPO, issue_key=f"{REPO}#release", payload=payload
        )
        assert db.claim_next_event().delivery_id == "ci"
        started = parse_iso(db.run_record("ci").started_at)
        _write(session_dir / f"{STEM_A}.jsonl", [_prompt(started, "repair the release")])
        db.log_tool_call(issue_key=f"{REPO}#{tag}", tool="gh_release_retag", args={})
        tools = client.get("/api/runs/ci/tools").json()
        trace = client.get("/api/runs/ci/trace").json()
    close_database()

    assert [call["tool"] for call in tools["calls"]] == ["gh_release_retag"]
    assert _texts(trace) == ["repair the release"]


def test_trace_stream_replays_in_bounded_batches(settings: Settings, monkeypatch) -> None:
    from robomp import console

    monkeypatch.setattr(console, "TRACE_STREAM_BATCH", 2)
    session_dir = settings.workspace_root / "octo__widget__1" / ".omp-session"
    session_dir.mkdir(parents=True)
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        started, finished = _finished_run(db_of(app), session_dir)
        _write_sessions(session_dir, started, finished)
        with client.stream("GET", "/api/runs/run/trace/stream") as resp:
            events = _sse_events(resp.read().decode())
    close_database()
    names = [name for name, _, _ in events]
    assert names == ["entry"] * 6 + ["state", "end"]


# ---------- the orchestrator reads agent-writable session files: stay inside them ----------


def test_entry_ids_cannot_escape_the_session_dir(settings: Settings, tmp_path: Path) -> None:
    session_dir = settings.workspace_root / "octo__widget__1" / ".omp-session"
    session_dir.mkdir(parents=True)
    outside = tmp_path / "secret.jsonl"
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        started, finished = _finished_run(db_of(app), session_dir)
        _write(outside, [_prompt(started, "private")])
        (session_dir / "linked.jsonl").symlink_to(outside)
        responses = [
            client.get(f"/api/runs/run/trace/{entry}")
            for entry in ("..:1", "../secret:1", f"{outside.with_suffix('')}:1", "linked:1", "secret:1")
        ]
        trace = client.get("/api/runs/run/trace").json()
    close_database()

    assert all(resp.status_code == 404 for resp in responses), [r.status_code for r in responses]
    assert trace["entries"] == []


def test_symlinked_or_foreign_session_dirs_and_bad_stems_are_ignored(settings: Settings, tmp_path: Path) -> None:
    real = settings.workspace_root / "elsewhere" / ".omp-session"
    real.mkdir(parents=True)
    linked = settings.workspace_root / "octo__widget__1"
    linked.mkdir(parents=True)
    (linked / ".omp-session").symlink_to(real, target_is_directory=True)
    foreign = tmp_path / "foreign-session"
    foreign.mkdir()
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        db = db_of(app)
        started, _ = _finished_run(db, linked / ".omp-session")
        _write(real / f"{STEM_A}.jsonl", [_prompt(started, "via symlink")])
        via_symlink = client.get("/api/runs/run/trace").json()

        _write(foreign / f"{STEM_A}.jsonl", [_prompt(started, "outside the workspace root")])
        db.upsert_issue(key=issue_key(REPO, 1), repo=REPO, number=1, state="fixing", session_dir=str(foreign))
        outside_root = client.get("/api/runs/run/trace").json()

        db.upsert_issue(key=issue_key(REPO, 1), repo=REPO, number=1, state="fixing", session_dir=str(real))
        _write(real / "bad stem!.jsonl", [_prompt(started, "bad stem")])
        direct = client.get("/api/runs/run/trace").json()
    close_database()

    assert via_symlink["entries"] == []
    assert outside_root["entries"] == []
    assert _texts(direct) == ["via symlink"]


def test_oversized_session_files_are_skipped_with_a_note(settings: Settings, monkeypatch) -> None:
    from robomp import trace

    monkeypatch.setattr(trace, "SESSION_FILE_MAX_BYTES", 64)
    session_dir = settings.workspace_root / "octo__widget__1" / ".omp-session"
    session_dir.mkdir(parents=True)
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        started, finished = _finished_run(db_of(app), session_dir)
        _write_sessions(session_dir, started, finished)
        body = client.get("/api/runs/run/trace").json()
        resumed = client.get(f"/api/runs/run/trace?cursor={STEM_A}:0").json()
    close_database()

    notes = [entry for entry in body["entries"] if entry["kind"] == "note"]
    assert [note["id"] for note in notes] == [f"{STEM_A}:0", f"{STEM_B}:0"]
    assert all("limit" in note["text"] for note in notes)
    assert len(body["entries"]) == 2
    assert [entry["id"] for entry in resumed["entries"]] == [f"{STEM_B}:0"]


def test_sse_frames_strip_line_breaks_from_ids_and_event_names() -> None:
    from robomp.console import _sse

    frame = _sse("entry\r\nevent: spoofed", {"a": "b\nc"}, event_id="x:1\r\ndata: injected\x00").decode()
    lines = frame.split("\n")
    assert lines[0] == "id: x:1data: injected"
    assert lines[1] == "event: entryevent: spoofed"
    assert lines[2] == 'data: {"a":"b\\nc"}'
    assert frame.endswith("\n\n") and frame.count("\n") == 4
    assert "\r" not in frame and "\x00" not in frame
