"""Defense-in-depth PII scrubbing, PR leak checks, and Chrome trace summarization.

Used by the intake pipeline to:
1. Re-scrub diagnostic text and Chrome trace attachments before staging them
   into a workspace's `context/` directory (outside the git checkout).
2. Produce compact Markdown summaries of performance profiles (top spans by
   self/total time, worst stalls, counter peaks) and crash backtraces.
3. Reject PR titles, PR bodies, or commit messages that accidentally contain
   PII, submission references, the intake host, or opaque item keys.
"""

from __future__ import annotations

import gzip
import io
import ipaddress
import json
import math
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import Any

MAX_DECOMPRESSED_TRACE_BYTES = 128 << 20
_MAX_TRACE_STRING_BYTES = 256
_MAX_TRACE_ARGS_DEPTH = 8

_ALLOWED_SYSTEM_KEYS = frozenset(
    {
        "os",
        "os_version",
        "kernel",
        "arch",
        "desktop",
        "session",
        "gpu",
        "gpu_backend",
        "gpu_driver",
        "gpu_software",
        "cpus",
        "memory_mb",
    }
)

_ALLOWED_TRACE_FIELDS = frozenset(
    {
        "name",
        "cat",
        "ph",
        "ts",
        "dur",
        "tdur",
        "tts",
        "pid",
        "tid",
        "id",
        "id2",
        "scope",
        "bp",
        "s",
        "cname",
        "sf",
        "stack",
        "args",
    }
)

_SENSITIVE_TRACE_ARG_KEYS = frozenset(
    {
        "title",
        "window_title",
        "pane_title",
        "tab_title",
        "cwd",
        "working_dir",
        "dir",
        "directory",
        "path",
        "file_path",
        "filepath",
        "filename",
        "file",
        "command",
        "cmd",
        "cmdline",
        "argv",
        "env",
        "host",
        "hostname",
        "user",
        "username",
        "user_id",
        "account",
        "email",
        "ip",
        "client_ip",
        "addr",
        "address",
        "url",
        "uri",
        "text",
        "input",
        "clipboard",
        "token",
        "secret",
        "auth",
        "password",
        "cookie",
        "header",
        "headers",
        "query",
        "body",
        "payload",
        "tty",
        "pty",
        "shell",
        "home",
        "session_id",
    }
)

# Both skip a segment that is already `<redacted>`: backends scrub before robomp does.
_RE_UNIX_HOME = re.compile(r"(/(?:Users|home)/)(?!<redacted>)[^/\s:'\"\\,;)\]>]+")
_RE_WIN_HOME = re.compile(r"([A-Za-z]:[\\/]+Users[\\/]+)(?!<redacted>)[^\\/\s:'\",;)\]>]+")
_RE_URL_CREDS = re.compile(r"\b([A-Za-z][A-Za-z0-9+.-]*://)[^/\s:@]+(?::[^/\s@]*)?@")
_RE_EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_RE_BEARER = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{12,}")
_RE_KNOWN_SECRET = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16})\b"
)
_RE_IPV4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_RE_IPV6 = re.compile(r"\[?(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}\]?")

# Phrases that must never appear in intake-driven PR titles, bodies, or commits.
_FORBIDDEN_SUBMISSION_PHRASES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\bsubmitted\s+by\b"), "submission attribution ('submitted by')"),
    (re.compile(r"(?i)\buser[- ]submitted\b"), "submission attribution ('user-submitted')"),
    (re.compile(r"(?i)\b(?:user|crash|profile|performance)\s+submission\b"), "submission reference"),
    (re.compile(r"(?i)\buser\s+(?:crash\s+|performance\s+)?report\b"), "user report reference"),
    (re.compile(r"(?i)\breported\s+by\s+(?:a\s+)?(?:user|tester|beta\s+tester|customer)\b"), "reporter reference"),
    (re.compile(r"(?i)\bbeta\s+tester\b"), "reporter reference ('beta tester')"),
    (re.compile(r"(?i)\b(?:report_id|user_id|submission_id|claim_id)\b"), "internal intake field name"),
    (re.compile(r"(?i)\bfrom\s+(?:our\s+|the\s+)?telemetry\b"), "telemetry source reference"),
    (re.compile(r"(?i)\btelemetry\s+(?:intake|submission|report|backend|feed)\b"), "telemetry source reference"),
    (
        re.compile(
            r"(?i)\bthe\s+(?:\w+\s+){0,2}(?:report|log|trace|profile|capture|backtrace)\s+"
            r"(?:is|was|has|had|ends?|ended|shows?|showed|says|came|comes|contains|describes|captured|recorded)\b"
        ),
        "a reference to the diagnostic ('the report is', 'the trace showed')",
    ),
    (
        re.compile(r"(?i)\breported\s+(?:version|machine|system|environment|crash|freeze|stack)\b"),
        "a reference to the diagnostic ('reported version')",
    ),
)


def _is_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _scrub_ipv4(text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        start, end = match.span()
        cand = match.group(0)
        if start > 0 and text[start - 1] in ("v", "V"):
            return cand
        if end < len(text) and text[end] == "-":
            return cand
        try:
            addr = ipaddress.IPv4Address(cand)
        except ValueError:
            return cand
        if addr.is_loopback or addr.is_unspecified:
            return cand
        return "<redacted-ip>"

    return _RE_IPV4.sub(_replace, text)


def _scrub_ipv6(text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        start, end = match.span()
        if start > 0 and (_is_ident_char(text[start - 1]) or text[start - 1] == ":"):
            return match.group(0)
        if end < len(text) and (_is_ident_char(text[end]) or text[end] == ":"):
            return match.group(0)
        raw = match.group(0)
        bracketed = raw.startswith("[") and raw.endswith("]")
        cand = raw.strip("[]")
        if len(cand) < 3 or (cand.count(":") < 3 and not any(c.isdigit() for c in cand)):
            return raw
        try:
            addr = ipaddress.IPv6Address(cand)
        except ValueError:
            return raw
        if addr.is_loopback or addr.is_unspecified:
            return raw
        return "[<redacted-ip>]" if bracketed else "<redacted-ip>"

    return _RE_IPV6.sub(_replace, text)


def scrub_text(text: str) -> str:
    """Redact home directories, emails, non-loopback IPs, URL creds, and tokens."""
    if not text:
        return ""
    out = _RE_URL_CREDS.sub(r"\1<redacted>@", text)
    out = _RE_UNIX_HOME.sub(r"\1<redacted>", out)
    out = _RE_WIN_HOME.sub(r"\1<redacted>", out)
    out = _RE_EMAIL.sub("<redacted-email>", out)
    out = _RE_BEARER.sub(r"\1<redacted>", out)
    out = _RE_KNOWN_SECRET.sub("<redacted-secret>", out)
    out = _scrub_ipv4(out)
    out = _scrub_ipv6(out)
    return out


def filter_system(system: Mapping[str, Any] | None) -> dict[str, str]:
    """Keep only allowlisted hardware/OS keys with PII-scrubbed values."""
    if not isinstance(system, Mapping):
        return {}
    out: dict[str, str] = {}
    for key, value in system.items():
        if str(key) not in _ALLOWED_SYSTEM_KEYS:
            continue
        cleaned = scrub_text(str(value)).strip()
        if cleaned:
            out[str(key)] = cleaned
    return out


def format_system_specs(system: Mapping[str, Any] | None) -> str:
    """Format allowlisted system metadata as concise Markdown bullets."""
    clean = filter_system(system)
    if not clean:
        return "(no environment details)"
    order = (
        "os",
        "os_version",
        "kernel",
        "arch",
        "desktop",
        "session",
        "gpu",
        "gpu_backend",
        "gpu_driver",
        "gpu_software",
        "cpus",
        "memory_mb",
    )
    lines: list[str] = []
    for key in order:
        if key in clean:
            lines.append(f"- `{key}`: {clean[key]}")
    return "\n".join(lines)


def check_public_text_for_leaks(
    text: str,
    *,
    forbidden_tokens: Iterable[str] = (),
) -> list[str]:
    """Return human-readable reasons if `text` leaks PII, submission references, or forbidden tokens.

    Forbidden token values are never echoed in the returned messages.
    """
    reasons: list[str] = []
    if not text:
        return reasons
    lower = text.lower()
    for token in forbidden_tokens:
        tok = token.strip()
        if len(tok) >= 4 and tok.lower() in lower:
            reasons.append("contains an internal diagnostic or intake identifier")
            break
    # Allow explicit placeholder `<redacted>` if somehow referenced, reject real usernames.
    for match in _RE_UNIX_HOME.finditer(text):
        segment = match.group(0).split("/", 2)[-1]
        if segment.lower() not in ("<redacted>", "redacted", "user", "example"):
            reasons.append("contains a personal home directory path")
            break
    if "contains a personal home directory path" not in reasons:
        for match in _RE_WIN_HOME.finditer(text):
            tail = re.split(r"[\\/]+", match.group(0))[-1]
            if tail.lower() not in ("<redacted>", "redacted", "user", "example"):
                reasons.append("contains a personal home directory path")
                break
    if _RE_EMAIL.search(text):
        reasons.append("contains an email address")
    if _RE_URL_CREDS.search(text):
        reasons.append("contains embedded URL credentials")
    if _RE_KNOWN_SECRET.search(text) or _RE_BEARER.search(text):
        reasons.append("contains a bearer or API token")
    if _scrub_ipv4(text) != text or _scrub_ipv6(text) != text:
        reasons.append("contains a non-loopback IP address")
    for pattern, label in _FORBIDDEN_SUBMISSION_PHRASES:
        if pattern.search(text):
            reasons.append(f"contains {label} (do not mention submissions or intake sources)")
    return reasons


def _truncate(value: str, limit: int = _MAX_TRACE_STRING_BYTES) -> str:
    if len(value) <= limit:
        return value
    return value[:limit]


def _sanitize_trace_scalar(value: Any) -> Any:
    if isinstance(value, str):
        return _truncate(scrub_text(value))
    if isinstance(value, (bool, int, float)):
        return value
    return None


def _sanitize_trace_args(args: Mapping[str, Any], depth: int = 0) -> dict[str, Any]:
    if depth >= _MAX_TRACE_ARGS_DEPTH:
        return {}
    out: dict[str, Any] = {}
    for key, value in args.items():
        if str(key).strip().lower() in _SENSITIVE_TRACE_ARG_KEYS:
            continue
        if isinstance(value, str):
            out[str(key)] = _truncate(scrub_text(value))
        elif isinstance(value, (bool, int, float)):
            out[str(key)] = value
        elif isinstance(value, Mapping):
            nested = _sanitize_trace_args(value, depth + 1)
            if nested:
                out[str(key)] = nested
        elif isinstance(value, list):
            arr = _sanitize_trace_array(value, depth + 1)
            if arr:
                out[str(key)] = arr
    return out


def _sanitize_trace_array(arr: list[Any], depth: int = 0) -> list[Any]:
    if depth >= _MAX_TRACE_ARGS_DEPTH:
        return []
    out: list[Any] = []
    for item in arr:
        if isinstance(item, str):
            out.append(_truncate(scrub_text(item)))
        elif isinstance(item, (bool, int, float)):
            out.append(item)
        elif isinstance(item, Mapping):
            nested = _sanitize_trace_args(item, depth + 1)
            if nested:
                out.append(nested)
        elif isinstance(item, list):
            nested_arr = _sanitize_trace_array(item, depth + 1)
            if nested_arr:
                out.append(nested_arr)
    return out


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return float(value)
    return None


def _sanitize_events(raw_events: list[Any]) -> tuple[list[dict[str, Any]], float]:
    timestamps = [
        ts
        for entry in raw_events
        if isinstance(entry, Mapping)
        for ts in (_as_float(entry.get("ts")),)
        if ts is not None
    ]
    min_ts = min(timestamps) if timestamps else 0.0
    out: list[dict[str, Any]] = []
    for entry in raw_events:
        if not isinstance(entry, Mapping):
            continue
        clean: dict[str, Any] = {}
        for key, value in entry.items():
            if key not in _ALLOWED_TRACE_FIELDS:
                continue
            if key == "ts":
                ts = _as_float(value)
                if ts is not None:
                    clean["ts"] = ts - min_ts
            elif key in ("args", "id2"):
                if isinstance(value, Mapping):
                    nested = _sanitize_trace_args(value)
                    if nested:
                        clean[key] = nested
            elif key == "stack":
                if isinstance(value, list):
                    clean[key] = _sanitize_trace_array(value)
            else:
                scalar = _sanitize_trace_scalar(value)
                if scalar is not None:
                    clean[key] = scalar
        if clean:
            out.append(clean)
    return out, min_ts


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(math.ceil(pct * len(sorted_vals))) - 1))
    return sorted_vals[idx]


def _summarize_trace_events(events: list[dict[str, Any]], *, display_unit: str = "ms") -> str:
    """Summarize Chrome trace events into a concise engineering Markdown table."""
    # Chrome Trace Event Format timestamps/durations are always in microseconds.
    thread_names: dict[tuple[Any, Any], str] = {}
    spans_by_thread: dict[tuple[Any, Any], list[tuple[float, float, str, str]]] = defaultdict(list)
    open_begins: dict[tuple[Any, Any], list[tuple[float, str, str]]] = defaultdict(list)
    counter_peaks: dict[str, float] = {}
    max_end_us = 0.0

    # Sort events by timestamp where present for deterministic B/E pairing.
    ordered = sorted(
        enumerate(events),
        key=lambda pair: (_as_float(pair[1].get("ts")) or 0.0, pair[0]),
    )
    for _, ev in ordered:
        ph = str(ev.get("ph") or "")
        pid = ev.get("pid", 0)
        tid = ev.get("tid", 0)
        name = str(ev.get("name") or "")
        cat = str(ev.get("cat") or "")
        ts = _as_float(ev.get("ts"))
        args = ev.get("args") if isinstance(ev.get("args"), Mapping) else {}

        if ph == "M" and name in ("thread_name", "process_name"):
            label = str(args.get("name") or "").strip()
            if label:
                if name == "thread_name":
                    thread_names[(pid, tid)] = label
                else:
                    thread_names.setdefault((pid, tid), label)
        elif ph == "X" and ts is not None:
            dur = _as_float(ev.get("dur"))
            if dur is not None and dur >= 0:
                end = ts + dur
                max_end_us = max(max_end_us, end)
                spans_by_thread[(pid, tid)].append((ts, end, name or "<unnamed>", cat))
        elif ph == "B" and ts is not None:
            open_begins[(pid, tid)].append((ts, name or "<unnamed>", cat))
        elif ph == "E" and ts is not None:
            stack = open_begins.get((pid, tid))
            if stack:
                start_ts, b_name, b_cat = stack.pop()
                if ts >= start_ts:
                    max_end_us = max(max_end_us, ts)
                    spans_by_thread[(pid, tid)].append((start_ts, ts, name or b_name, cat or b_cat))
        elif ph == "C" and isinstance(args, Mapping):
            for k, v in args.items():
                val = _as_float(v)
                if val is not None:
                    metric = f"{name}.{k}" if name else str(k)
                    prev = counter_peaks.get(metric)
                    if prev is None or val > prev:
                        counter_peaks[metric] = val

    # Compute total and self duration per (name, cat) using per-thread nesting stacks.
    total_us: dict[tuple[str, str], float] = defaultdict(float)
    self_us: dict[tuple[str, str], float] = defaultdict(float)
    durations_us: dict[tuple[str, str], list[float]] = defaultdict(list)
    stalls: list[tuple[float, str, str, str]] = []

    for thread_key, thread_spans in spans_by_thread.items():
        # Sort by start ascending, longer spans first on ties (parent before child).
        thread_spans.sort(key=lambda item: (item[0], -(item[1] - item[0])))
        # Track active parent spans as [start, end, key, child_us].
        stack: list[list[Any]] = []
        thread_label = thread_names.get(thread_key, f"pid={thread_key[0]} tid={thread_key[1]}")

        for start, end, name, cat in thread_spans:
            while stack and stack[-1][1] <= start:
                frame = stack.pop()
                f_dur = frame[1] - frame[0]
                self_us[frame[2]] += max(0.0, f_dur - frame[3])
                if stack:
                    stack[-1][3] += f_dur
            dur = end - start
            key = (name, cat)
            total_us[key] += dur
            durations_us[key].append(dur)
            if dur >= 16_000.0:  # >= 16ms frame budget
                stalls.append((dur, name, cat, thread_label))
            stack.append([start, end, key, 0.0])
        while stack:
            frame = stack.pop()
            f_dur = frame[1] - frame[0]
            self_us[frame[2]] += max(0.0, f_dur - frame[3])
            if stack:
                stack[-1][3] += f_dur

    lines: list[str] = [
        f"- Events: {len(events)}",
        f"- Span duration covered: {max_end_us / 1000.0:.1f} ms",
        f"- Threads observed: {len(spans_by_thread) or len(thread_names)}",
    ]
    if thread_names:
        named = ", ".join(
            f"`{label}` (tid={key[1]})" for key, label in sorted(thread_names.items(), key=lambda x: str(x[1]))[:12]
        )
        lines.append(f"- Named threads: {named}")

    if total_us:
        lines.append("")
        lines.append("### Top Spans by Self Time")
        lines.append("| Span | Category | Count | Self (ms) | Total (ms) | p50 (ms) | p95 (ms) | Max (ms) |")
        lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
        ranked = sorted(total_us.keys(), key=lambda k: (self_us[k], total_us[k]), reverse=True)[:20]
        for key in ranked:
            name, cat = key
            durs = sorted(durations_us[key])
            p50 = _percentile(durs, 0.50) / 1000.0
            p95 = _percentile(durs, 0.95) / 1000.0
            mx = durs[-1] / 1000.0
            safe_name = name.replace("|", "\\|")
            safe_cat = (cat or "-").replace("|", "\\|")
            lines.append(
                f"| `{safe_name}` | `{safe_cat}` | {len(durs)} | {self_us[key] / 1000.0:.2f} | "
                f"{total_us[key] / 1000.0:.2f} | {p50:.2f} | {p95:.2f} | {mx:.2f} |"
            )

    if stalls:
        stalls.sort(key=lambda item: item[0], reverse=True)
        lines.append("")
        lines.append("### Worst Individual Stalls (>= 16 ms)")
        lines.append("| Duration (ms) | Span | Category | Thread |")
        lines.append("|---:|---|---|---|")
        for dur, name, cat, thread_label in stalls[:15]:
            safe_name = name.replace("|", "\\|")
            safe_cat = (cat or "-").replace("|", "\\|")
            safe_thread = thread_label.replace("|", "\\|")
            lines.append(f"| {dur / 1000.0:.2f} | `{safe_name}` | `{safe_cat}` | `{safe_thread}` |")

    if counter_peaks:
        lines.append("")
        lines.append("### Counter Peaks")
        for metric, val in sorted(counter_peaks.items(), key=lambda item: item[1], reverse=True)[:10]:
            lines.append(f"- `{metric}`: {val:g}")

    return "\n".join(lines)


def sanitize_and_summarize_trace(
    gz_bytes: bytes,
    *,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_TRACE_BYTES,
) -> tuple[bytes, str]:
    """Decompress, re-sanitize, and summarize a gzipped Chrome trace payload.

    Returns `(sanitized_json_bytes, summary_markdown)`. Raises `ValueError` on
    malformed or oversized traces.
    """
    with gzip.GzipFile(fileobj=io.BytesIO(gz_bytes), mode="rb") as zr:
        raw = zr.read(max_decompressed_bytes + 1)
    if not raw or len(raw) > max_decompressed_bytes:
        raise ValueError("trace payload is empty or exceeds decompressed size cap")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid trace JSON: {exc}") from exc

    display_unit = "ms"
    if isinstance(parsed, list):
        events, _ = _sanitize_events(parsed)
        sanitized: Any = events
    elif isinstance(parsed, Mapping) and isinstance(parsed.get("traceEvents"), list):
        events, min_ts = _sanitize_events(parsed["traceEvents"])
        obj: dict[str, Any] = {"traceEvents": events}
        if isinstance(parsed.get("stackFrames"), Mapping):
            clean_frames: dict[str, Any] = {}
            for fid, frame in parsed["stackFrames"].items():
                if not isinstance(frame, Mapping):
                    continue
                entry: dict[str, Any] = {}
                if isinstance(frame.get("name"), str):
                    entry["name"] = _truncate(scrub_text(frame["name"]))
                if isinstance(frame.get("category"), str):
                    entry["category"] = _truncate(scrub_text(frame["category"]))
                if "parent" in frame:
                    scalar = _sanitize_trace_scalar(frame["parent"])
                    if scalar is not None:
                        entry["parent"] = scalar
                if entry:
                    clean_frames[_truncate(scrub_text(str(fid)), 64)] = entry
            obj["stackFrames"] = clean_frames
        if isinstance(parsed.get("samples"), list):
            clean_samples: list[dict[str, Any]] = []
            for sample in parsed["samples"]:
                if not isinstance(sample, Mapping):
                    continue
                entry = {}
                for field in ("cpu", "tid", "sf", "weight"):
                    if field in sample:
                        scalar = _sanitize_trace_scalar(sample[field])
                        if scalar is not None:
                            entry[field] = scalar
                ts = _as_float(sample.get("ts"))
                if ts is not None:
                    entry["ts"] = ts - min_ts
                if isinstance(sample.get("name"), str):
                    entry["name"] = _truncate(scrub_text(sample["name"]))
                if entry:
                    clean_samples.append(entry)
            obj["samples"] = clean_samples
        if parsed.get("displayTimeUnit") in ("ms", "ns"):
            display_unit = str(parsed["displayTimeUnit"])
            obj["displayTimeUnit"] = display_unit
        sanitized = obj
    else:
        raise ValueError("unrecognized Chrome trace JSON structure")

    sanitized_bytes = json.dumps(sanitized, separators=(",", ":")).encode("utf-8")
    summary = _summarize_trace_events(events, display_unit=display_unit)
    return sanitized_bytes, summary


def crash_location(crash: Mapping[str, Any]) -> str:
    """Return the panic's source location, or its culprit frame's when the build redacted it.

    Rust builds with `-Zlocation-detail=none` report every panic at `<redacted>:0:0`.
    """
    location = scrub_text(str(crash.get("location") or "")).strip()
    if not location.startswith("<redacted>"):
        return location
    sym = crash.get("symbolication")
    analysis = sym.get("analysis") if isinstance(sym, Mapping) else None
    culprit = analysis.get("culprit") if isinstance(analysis, Mapping) else None
    if not isinstance(culprit, Mapping) or not culprit.get("file"):
        return ""
    file_path = scrub_text(str(culprit["file"]))
    line = culprit.get("line")
    return f"{file_path}:{line}" if line else file_path


def format_crash_backtrace(crash: Mapping[str, Any]) -> str:
    """Format symbolicated (or raw) crash frames into a clean technical backtrace."""
    sym = crash.get("symbolication")
    raw_frames = crash.get("frames") or []
    sym_frames = sym.get("frames") if isinstance(sym, Mapping) else None
    lines: list[str] = []

    if isinstance(sym, Mapping) and isinstance(sym.get("analysis"), Mapping):
        analysis = sym["analysis"]
        summary = scrub_text(str(analysis.get("summary") or "")).strip()
        if summary:
            lines.append(f"Summary: {summary}")
        crates = analysis.get("crates")
        if isinstance(crates, list) and crates:
            lines.append("Crates: " + ", ".join(scrub_text(str(c)) for c in crates))
        lines.append("")

    if isinstance(sym_frames, list) and any(sym_frames):
        for idx, frame_syms in enumerate(sym_frames[:64]):
            addr = str(raw_frames[idx]) if idx < len(raw_frames) else ""
            if isinstance(frame_syms, list) and frame_syms:
                for sub_idx, s in enumerate(frame_syms):
                    if not isinstance(s, Mapping):
                        continue
                    fn = scrub_text(str(s.get("function") or "<unresolved>"))
                    file_path = scrub_text(str(s.get("file") or ""))
                    line = s.get("line")
                    col = s.get("column")
                    kind = str(s.get("kind") or "")
                    loc = ""
                    if file_path:
                        loc = (
                            f" ({file_path}:{line}:{col})"
                            if line and col
                            else (f" ({file_path}:{line})" if line else f" ({file_path})")
                        )
                    prefix = f"#{idx:02d}" if sub_idx == 0 else "   "
                    tag = f" [{kind}]" if kind else ""
                    lines.append(f"{prefix} {fn}{loc}{tag}")
            elif addr:
                lines.append(f"#{idx:02d} {addr}")
    elif isinstance(raw_frames, list) and raw_frames:
        for idx, addr in enumerate(raw_frames[:64]):
            lines.append(f"#{idx:02d} {addr}")
    else:
        lines.append("(no stack frames available)")

    return "\n".join(lines)


__all__ = [
    "MAX_DECOMPRESSED_TRACE_BYTES",
    "check_public_text_for_leaks",
    "filter_system",
    "format_crash_backtrace",
    "format_system_specs",
    "sanitize_and_summarize_trace",
    "scrub_text",
]
