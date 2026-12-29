"""Tests for PII scrubbing, PR leak guardrails, Chrome trace sanitization, and summarization."""

from __future__ import annotations

import gzip
import json

import pytest

from robomp.trace_summary import (
    check_public_text_for_leaks,
    crash_location,
    filter_system,
    format_crash_backtrace,
    sanitize_and_summarize_trace,
    scrub_text,
)


def _gz_json(obj: object) -> bytes:
    return gzip.compress(json.dumps(obj).encode("utf-8"))


def test_scrub_text_redacts_pii_while_preserving_code_and_versions() -> None:
    fake_bearer = "a" * 24
    fake_ghp = "ghp_" + "b" * 32
    raw = "\n".join(
        [
            "panic in /Users/alice/dev/app/src/main.rs:42",
            "config /home/bob/.config/app.toml and C:\\Users\\carol\\AppData\\Local\\app",
            "contact alice@example.com from 203.0.113.45 or 2001:db8::1234 and fe80::1",
            "loopback 127.0.0.1 and version v1.2.3.4 stay intact",
            "remote https://alice:topsecret@git.example.com/org/repo.git",
            f"Authorization: Bearer {fake_bearer} token={fake_ghp}",
            "symbol app::grid::Grid::resize and dead::beef",
        ]
    )
    out = scrub_text(raw)

    for leaked in (
        "alice",
        "bob",
        "carol",
        "alice@example.com",
        "203.0.113.45",
        "2001:db8::1234",
        "fe80::1",
        "topsecret",
        fake_bearer,
        fake_ghp,
    ):
        assert leaked not in out

    for preserved in (
        "/Users/<redacted>/dev/app/src/main.rs:42",
        "/home/<redacted>/.config/app.toml",
        "C:\\Users\\<redacted>\\AppData\\Local\\app",
        "127.0.0.1",
        "v1.2.3.4",
        "app::grid::Grid::resize",
        "dead::beef",
    ):
        assert preserved in out


def test_public_text_must_not_cite_the_diagnostic() -> None:
    for text in (
        "The report is a UI freeze (one callback running for 5 s or more) from 0.9.57 on Windows 10.",
        "The log ends about a second after the window opened.",
        "The macOS trace showed two input stalls.",
        "Fails with the reported version.",
    ):
        assert check_public_text_for_leaks(text), text

    for text in (
        "On Direct3D 11 a window's first frame compiles every MSAA shader on the UI thread.",
        "Seen on 0.9.57 with an RTX 5080 (driver 32.0.16) on Windows 10 with a cold shader cache.",
        "Noted the window focus and performance report stutter in the changelog.",
        "The failure is reported from the worker. A trace of the benchmark is not needed.",
        "`cargo nextest run -p stencil-gfx`: 567 passed on Linux. Not run on Windows.",
    ):
        assert check_public_text_for_leaks(text) == [], text


def test_scrub_text_leaves_already_scrubbed_paths_alone() -> None:
    once = scrub_text("/home/alice/actions-runner/src/a.rs and C:\\Users\\carol\\b.rs")
    assert once == "/home/<redacted>/actions-runner/src/a.rs and C:\\Users\\<redacted>\\b.rs"
    assert scrub_text(once) == once
    assert check_public_text_for_leaks(once) == []
    assert check_public_text_for_leaks("/home/<redacted>/x next to /home/alice/y")


def test_crash_location_falls_back_to_culprit_when_build_redacts_it() -> None:
    analysis = {"culprit": {"file": "/home/<redacted>/w/src/symbols.rs", "line": 934}}
    redacted = {"location": "<redacted>:0:0", "symbolication": {"analysis": analysis}}
    assert crash_location(redacted) == "/home/<redacted>/w/src/symbols.rs:934"
    assert crash_location({**redacted, "location": "src/grid.rs:88:5"}) == "src/grid.rs:88:5"
    assert crash_location({"location": "<redacted>:0:0", "symbolication": {"state": "none"}}) == ""


def test_filter_system_allowlist() -> None:
    filtered = filter_system(
        {
            "os": "macos",
            "gpu": "Apple M3",
            "locale": "en_US",
            "hostname": "alice-laptop",
            "kernel": "Darwin /Users/alice/custom",
        }
    )
    assert filtered["os"] == "macos"
    assert filtered["gpu"] == "Apple M3"
    assert "locale" not in filtered
    assert "hostname" not in filtered
    assert "alice" not in filtered["kernel"]


def test_check_public_text_for_leaks_catches_pii_submissions_and_forbidden_tokens() -> None:
    secret_key = "deadbeef" * 8
    intake_host = "intake.private.example"

    clean = (
        "## Repro\nRun `cargo test grid_resize_zero` on v1.2.3.4 (127.0.0.1).\n\n"
        "## Cause\n`app::grid::Grid::resize` underflows when cols == 0.\n\n"
        "## Fix\nClamp columns to at least 1.\n\n"
        "## Verification\nAll targeted tests pass."
    )
    assert check_public_text_for_leaks(clean, forbidden_tokens=(secret_key, intake_host)) == []

    for bad_text in (
        "Fixed crash at /Users/alice/code/main.rs",
        "Contact bob@example.com for details",
        "Seen from 203.0.113.10",
        "Fixes bug submitted by a user on macOS",
        "Investigated user report of slow rendering",
        "Captured from telemetry pipeline",
        f"Reference {secret_key}",
        f"Pulled from https://{intake_host}/v1/app",
    ):
        reasons = check_public_text_for_leaks(bad_text, forbidden_tokens=(secret_key, intake_host))
        assert reasons, f"expected leak detection for: {bad_text!r}"
        # Never echo secret token values into error messages.
        assert all(secret_key not in reason and intake_host not in reason for reason in reasons)


def test_sanitize_and_summarize_trace_computes_self_time_stalls_and_strips_pii() -> None:
    trace = {
        "otherData": {"hostname": "alice-workstation", "user": "alice"},
        "traceEvents": [
            {"name": "thread_name", "ph": "M", "pid": 1, "tid": 7, "args": {"name": "render /Users/alice/bin"}},
            {
                "name": "frame",
                "cat": "render",
                "ph": "X",
                "ts": 1_700_000_000_000,
                "dur": 30_000,
                "pid": 1,
                "tid": 7,
                "args": {
                    "title": "ssh prod@secret.host",
                    "cwd": "/Users/alice/private",
                    "dirty_rows": 48,
                    "note": "email bob@acme.com",
                },
            },
            {
                "name": "shape_glyphs",
                "cat": "text",
                "ph": "X",
                "ts": 1_700_000_002_000,
                "dur": 22_000,
                "pid": 1,
                "tid": 7,
                "args": {"glyphs": 1200},
            },
            {
                "name": "queued_frames",
                "ph": "C",
                "ts": 1_700_000_005_000,
                "pid": 1,
                "tid": 7,
                "args": {"depth": 5},
            },
        ],
    }

    sanitized_bytes, summary = sanitize_and_summarize_trace(_gz_json(trace))
    sanitized_text = sanitized_bytes.decode("utf-8")

    for forbidden in ("alice", "ssh prod@secret.host", "bob@acme.com", "otherData", "1700000000000"):
        assert forbidden not in sanitized_text
        assert forbidden not in summary

    parsed = json.loads(sanitized_text)
    events = parsed["traceEvents"]
    assert events[1]["ts"] == 0.0
    assert events[2]["ts"] == 2000.0
    assert events[1]["args"]["dirty_rows"] == 48
    assert "title" not in events[1]["args"]
    assert "cwd" not in events[1]["args"]

    # shape_glyphs (22ms self) ranks above frame (8ms self = 30ms - 22ms child).
    assert "`shape_glyphs`" in summary
    assert "| 22.00 | 22.00 |" in summary
    assert "| 8.00 | 30.00 |" in summary
    assert "Worst Individual Stalls" in summary
    assert "`queued_frames.depth`: 5" in summary


def test_sanitize_trace_rejects_non_trace_payload() -> None:
    with pytest.raises(ValueError, match="unrecognized"):
        sanitize_and_summarize_trace(_gz_json({"not_a_trace": True}))


def test_format_crash_backtrace_renders_symbolicated_frames_and_scrubs_paths() -> None:
    text = format_crash_backtrace(
        {
            "frames": ["0x100001000"],
            "symbolication": {
                "state": "done",
                "frames": [
                    [
                        {
                            "function": "app::grid::Grid::resize",
                            "file": "/Users/alice/app/src/grid.rs",
                            "line": 88,
                            "column": 5,
                            "kind": "app",
                            "crate": "app",
                        }
                    ]
                ],
                "analysis": {
                    "summary": "app::grid::Grid::resize (/Users/alice/app/src/grid.rs:88:5); 1 of 1 resolved",
                    "crates": ["app"],
                },
            },
        }
    )
    assert "alice" not in text
    assert "/Users/<redacted>/app/src/grid.rs:88:5" in text
    assert "app::grid::Grid::resize" in text
