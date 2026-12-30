"""Run traces for the console: omp session JSONL (format v3) as `TraceEntry` dicts.

An issue's omp session lives in `<workspace>/.omp-session/*.jsonl`; resumed
runs append to it, so one file spans many runs. A run's trace is every entry
whose timestamp lies in `[started_at - 5 s, finished_at or now]`, across every
session file of the run's directories, merged by timestamp (ties broken by
file stem, line and part).

One JSONL line can yield several entries (an assistant message holds thinking,
text and tool calls). Entry ids are `<file-stem>:<line>` for a line's first
entry and `<file-stem>:<line>.<k>` for its k-th, so they are stable; a cursor
is the id of the last entry seen and always means "strictly after" in that
merged order.

Session lines can be hundreds of KB, so text is cut to `TEXT_LIMIT`
characters and tool-argument strings to `ARG_LIMIT` unless the full entry is
requested. omp writes these files, so secrets in them are redacted here, before
that cut. Files are indexed incrementally (line offsets plus each line's
timestamp, found without parsing the JSON) so a tailing reader only reads
what was appended.
"""

from __future__ import annotations

import heapq
import json
import os
import re
import stat
import threading
from collections import OrderedDict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from robomp.redaction import Redactor

TEXT_LIMIT = 4096
ARG_LIMIT = 2048
WINDOW_LEAD_SECONDS = 5.0
SESSION_FILE_MAX_BYTES = 256 * 1024 * 1024
MAX_INDEXED_LINES = 500_000
_STEM_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")

_TS_RE = re.compile(rb'"timestamp"\s*:\s*"([^"]{10,40})"')
# Bytes of a line searched for its record timestamp: omp writes `type`, `id`,
# `parentId` and `timestamp` first, so it sits well inside this prefix.
_TS_SCAN_BYTES = 512
_CACHE_MAX_FILES = 256


def parse_iso(value: str | None) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp (`Z` suffix, any fraction length) as an aware datetime."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


@dataclass(frozen=True, slots=True)
class TracePosition:
    """Where an entry sits: session file stem, 1-based line (0: the file's size-cap note), part within the line."""

    stem: str
    line: int
    part: int = 0

    @property
    def id(self) -> str:
        return f"{self.stem}:{self.line}" if self.part == 0 else f"{self.stem}:{self.line}.{self.part}"

    @property
    def key(self) -> tuple[str, int, int]:
        return (self.stem, self.line, self.part)


def parse_entry_id(value: str) -> TracePosition | None:
    """Inverse of `TracePosition.id`; None for anything malformed."""
    stem, sep, rest = value.rpartition(":")
    if not sep or not stem:
        return None
    line_text, dot, part_text = rest.partition(".")
    if not line_text.isdigit() or (dot and not part_text.isdigit()):
        return None
    line = int(line_text)
    part = int(part_text) if dot else 0
    if (dot and part == 0) or (line == 0 and dot):
        return None
    return TracePosition(stem, line, part)


@dataclass(frozen=True, slots=True)
class TraceWindow:
    """Inclusive epoch-seconds bounds; `end` None means still open."""

    start: float
    end: float | None

    def contains(self, ts: float) -> bool:
        return ts >= self.start and (self.end is None or ts <= self.end)


def run_window(started_at: str | None, finished_at: str | None, *, terminal: bool) -> TraceWindow | None:
    """The trace window of a run; None when it never started."""
    started = parse_iso(started_at)
    if started is None:
        return None
    finished = parse_iso(finished_at) if terminal else None
    return TraceWindow(started.timestamp() - WINDOW_LEAD_SECONDS, finished.timestamp() if finished else None)


# ---------------------------------------------------------------------------
# session files
#
# The orchestrator reads `.omp-session` directories the agents can write to,
# so every access is defensive: directories must lie under the workspace root
# with no symlink component, files are opened `O_NOFOLLOW` relative to their
# directory and must be regular files, stems are restricted to a plain
# alphabet, and oversized files are skipped rather than read.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SessionFile:
    directory: Path
    name: str

    @property
    def stem(self) -> str:
        return self.name.removesuffix(".jsonl")

    @property
    def path(self) -> Path:
        return self.directory / self.name


def safe_session_dir(path: Path, root: Path) -> Path | None:
    """`path` (resolved) when it is a directory under `root` reached through no symlink; else None."""
    abs_root = Path(os.path.abspath(root))
    try:
        relative = Path(os.path.abspath(path)).relative_to(abs_root)
    except ValueError:
        return None
    current = Path(os.path.realpath(abs_root))
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            return None
    return current if current.is_dir() else None


def session_files(dirs: Sequence[Path]) -> list[SessionFile]:
    """Regular `*.jsonl` files with a plain stem directly inside `dirs`, ordered by stem.

    `dirs` must already be vetted with `safe_session_dir`.
    """
    found: dict[str, SessionFile] = {}
    for directory in dirs:
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            if not entry.name.endswith(".jsonl") or not entry.is_file(follow_symlinks=False):
                continue
            file = SessionFile(directory, entry.name)
            if _STEM_RE.match(file.stem):
                found.setdefault(file.stem, file)
    return [found[stem] for stem in sorted(found)]


def _open(file: SessionFile) -> int:
    """A read-only fd for `file`, refusing symlinks and anything but a regular file."""
    dir_fd = os.open(file.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(file.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(f"{file.name} is not a regular file")
    return fd


# ---------------------------------------------------------------------------
# incremental per-file line index
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _FileIndex:
    inode: int
    size: int = 0
    """Bytes indexed: the end of the last complete line (the file size when `capped`)."""
    starts: list[int] = field(default_factory=list)
    stamps: list[float | None] = field(default_factory=list)
    capped: bool = False
    """Over `SESSION_FILE_MAX_BYTES`: not indexed, surfaced as one note entry."""
    lock: threading.Lock = field(default_factory=threading.Lock)


_CACHE_LOCK = threading.Lock()
_INDEX: OrderedDict[Path, _FileIndex] = OrderedDict()
_INDEX_CHUNK = 1 << 20
_TYPE_RE = re.compile(rb'"type"\s*:\s*"([A-Za-z_]+)"')
# Record types `normalize_record` renders; every other line (custom state,
# usage, credentials, titles) is skipped without being read again.
_RENDERED_TYPES = frozenset({b"message", b"model_change", b"thinking_level_change", b"compaction", b"custom_message"})


def _stamp(head: bytes) -> float | None:
    """Timestamp of a rendered record from the first bytes of its line; None for anything else."""
    kind = _TYPE_RE.search(head)
    if kind is None or kind.group(1) not in _RENDERED_TYPES:
        return None
    match = _TS_RE.search(head)
    if match is None:
        return None
    parsed = parse_iso(match.group(1).decode("ascii", "replace"))
    return parsed.timestamp() if parsed is not None else None


def _file_index(file: SessionFile) -> _FileIndex:
    """The line index of `file`, extended with whatever was appended since the last call."""
    fd = _open(file)
    try:
        st = os.fstat(fd)
        with _CACHE_LOCK:
            index = _INDEX.get(file.path)
            if index is None or index.inode != st.st_ino or st.st_size < index.size:
                index = _FileIndex(inode=st.st_ino)
            _INDEX[file.path] = index
            _INDEX.move_to_end(file.path)
            while len(_INDEX) > _CACHE_MAX_FILES:
                _INDEX.popitem(last=False)
        with index.lock:
            if st.st_size > SESSION_FILE_MAX_BYTES:
                index.capped, index.size = True, st.st_size
                index.starts.clear()
                index.stamps.clear()
            elif st.st_size > index.size and len(index.starts) < MAX_INDEXED_LINES:
                _extend_index(fd, index, st.st_size)
        return index
    finally:
        os.close(fd)


def _extend_index(fd: int, index: _FileIndex, size: int) -> None:
    """Index the complete lines in `[index.size, size)`, reading `_INDEX_CHUNK` bytes at a time.

    Only each line's first `_TS_SCAN_BYTES` are kept while scanning, so memory
    stays bounded however long the lines are; at most `MAX_INDEXED_LINES`.
    """
    line_start = index.size
    head = b""
    offset = index.size
    while offset < size and len(index.starts) < MAX_INDEXED_LINES:
        chunk = os.pread(fd, min(_INDEX_CHUNK, size - offset), offset)
        if not chunk:
            break
        cursor = 0
        while len(index.starts) < MAX_INDEXED_LINES:
            newline = chunk.find(b"\n", cursor)
            end = len(chunk) if newline == -1 else newline
            if len(head) < _TS_SCAN_BYTES:
                head += chunk[cursor : min(end, cursor + _TS_SCAN_BYTES - len(head))]
            if newline == -1:
                break
            index.starts.append(line_start)
            index.stamps.append(_stamp(head))
            line_start = offset + newline + 1
            head = b""
            cursor = newline + 1
        offset += len(chunk)
    index.size = line_start


class _LineReader:
    """Reads indexed lines, keeping each file open (safely) for the duration of one read."""

    def __init__(self) -> None:
        self._fds: dict[Path, int | None] = {}

    def line(self, file: SessionFile, index: _FileIndex, line: int) -> bytes:
        path = file.path
        if path not in self._fds:
            try:
                fd: int | None = _open(file)
            except OSError:
                fd = None
            if fd is not None and os.fstat(fd).st_ino != index.inode:
                os.close(fd)  # replaced since it was indexed
                fd = None
            self._fds[path] = fd
        fd = self._fds[path]
        if fd is None or line < 1 or line > len(index.starts):
            return b""
        start = index.starts[line - 1]
        end = index.starts[line] if line < len(index.starts) else index.size
        return os.pread(fd, end - start, start).rstrip(b"\r\n")

    def close(self) -> None:
        for fd in self._fds.values():
            if fd is not None:
                os.close(fd)
        self._fds.clear()


def _capped_note(file: SessionFile, index: _FileIndex, window: TraceWindow) -> dict[str, Any]:
    mib = index.size / (1 << 20)
    return {
        "id": TracePosition(file.stem, 0).id,
        "ts": datetime.fromtimestamp(window.start, UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "kind": "note",
        "text": (
            f"session file {file.name} is {mib:.0f} MiB, over the "
            f"{SESSION_FILE_MAX_BYTES >> 20} MiB limit; its entries are not shown"
        ),
    }


# ---------------------------------------------------------------------------
# normalization
# ---------------------------------------------------------------------------


def _shortened(entry: dict[str, Any]) -> dict[str, Any]:
    """`entry` with its text cut to `TEXT_LIMIT` and its tool arguments to `ARG_LIMIT`, marked when cut."""
    text = entry.get("text")
    if text is not None and len(text) > TEXT_LIMIT:
        return {**entry, "text": text[:TEXT_LIMIT], "truncated": True, "full_length": len(text)}
    tool = entry.get("tool")
    if tool is not None:
        args, cut = _clip_args(tool["args"])
        if cut:
            return {**entry, "tool": {**tool, "args": args}, "truncated": True}
    return entry


def _clip_args(value: Any) -> tuple[Any, bool]:
    """`value` with every string leaf cut to `ARG_LIMIT` characters; also whether anything was cut."""
    if isinstance(value, str):
        return (value[:ARG_LIMIT], True) if len(value) > ARG_LIMIT else (value, False)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        cut = False
        for key, item in value.items():
            out[key], item_cut = _clip_args(item)
            cut = cut or item_cut
        return out, cut
    if isinstance(value, list):
        items = [_clip_args(item) for item in value]
        return [item for item, _ in items], any(item_cut for _, item_cut in items)
    return value, False


def _content_text(content: Any) -> str:
    """Text of a message `content` (a string or a list of parts); images become `[image]`."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    pieces: list[str] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            pieces.append(part["text"])
        elif part.get("type") == "image":
            pieces.append("[image]")
    return "\n".join(pieces)


def _usage(message: dict[str, Any]) -> dict[str, Any] | None:
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None
    out: dict[str, Any] = {}
    if isinstance(usage.get("input"), int | float):
        out["input_tokens"] = usage["input"]
    if isinstance(usage.get("output"), int | float):
        out["output_tokens"] = usage["output"]
    cost = usage.get("cost")
    if isinstance(cost, dict) and isinstance(cost.get("total"), int | float):
        out["cost_usd"] = cost["total"]
    return out or None


def _tool_args(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


def normalize_record(record: dict[str, Any]) -> list[dict[str, Any]]:
    """The trace entries (without `id`) one session record yields, in order."""
    ts = record.get("timestamp")
    if not isinstance(ts, str):
        return []
    kind = record.get("type")
    out: list[dict[str, Any]] = []

    def add(entry_kind: str, **fields: Any) -> None:
        out.append({"ts": ts, "kind": entry_kind, **fields})

    if kind == "model_change" and isinstance(record.get("model"), str):
        add("model_change", model=record["model"])
    elif kind == "thinking_level_change" and record.get("thinkingLevel"):
        add("note", text=f"thinking level: {record['thinkingLevel']}")
    elif kind == "compaction":
        add("note", text=f"context compacted\n\n{record.get('summary') or ''}".rstrip())
    elif kind == "custom_message" and record.get("display"):
        add("note", text=_content_text(record.get("content")))
    elif kind == "message" and isinstance(record.get("message"), dict):
        _normalize_message(record["message"], add)
    return out


def _normalize_message(message: dict[str, Any], add: Any) -> None:
    role = message.get("role")
    if role == "user":
        add("prompt", text=_content_text(message.get("content")))
    elif role in ("developer", "custom"):
        if role == "developer" or message.get("display"):
            add("note", text=_content_text(message.get("content")))
    elif role == "bashExecution":
        add("note", text=f"$ {message.get('command') or ''}\n{message.get('output') or ''}".rstrip())
    elif role == "toolResult":
        add(
            "tool_result",
            text=_content_text(message.get("content")),
            result={"call_id": str(message.get("toolCallId") or ""), "is_error": bool(message.get("isError"))},
        )
    elif role == "assistant":
        entries: list[tuple[str, dict[str, Any]]] = []
        for part in message.get("content") or ():
            if not isinstance(part, dict):
                continue
            part_type = part.get("type")
            if part_type == "thinking" and isinstance(part.get("thinking"), str) and part["thinking"]:
                entries.append(("thinking", {"text": part["thinking"]}))
            elif part_type == "text" and isinstance(part.get("text"), str) and part["text"]:
                entries.append(("assistant", {"text": part["text"]}))
            elif part_type == "toolCall":
                tool = {
                    "name": str(part.get("name") or ""),
                    "call_id": str(part.get("id") or ""),
                    "args": _tool_args(part.get("arguments")),
                }
                entries.append(("tool_call", {"tool": tool}))
        error = message.get("errorMessage")
        if message.get("stopReason") in ("error", "aborted") and isinstance(error, str) and error:
            entries.append(("error", {"text": error}))
        if not entries:
            return
        usage = _usage(message)
        model = message.get("model")
        last_kind, last_fields = entries[-1]
        if usage is not None:
            last_fields["usage"] = usage
        if isinstance(model, str) and model:
            last_fields["model"] = model
        entries[-1] = (last_kind, last_fields)
        for entry_kind, fields in entries:
            add(entry_kind, **fields)


def _line_entries(stem: str, line: int, raw: bytes, redactor: Redactor, *, full: bool) -> list[dict[str, Any]]:
    try:
        record = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(record, dict):
        return []
    entries = [redactor.value(entry) for entry in normalize_record(record)]
    if not full:
        entries = [_shortened(entry) for entry in entries]
    return [{"id": TracePosition(stem, line, part).id, **entry} for part, entry in enumerate(entries)]


# ---------------------------------------------------------------------------
# reading
# ---------------------------------------------------------------------------


class UnknownCursor(ValueError):
    """A trace cursor naming an entry that does not exist in the run's session files."""


# Entries are ordered by `(timestamp, stem, line, part)`: chronological across
# session files, with a stable tie-break. Cursors resume in that order.
_SortKey = tuple[float, str, int, int]


def _file_lines(
    file: SessionFile, index: _FileIndex, window: TraceWindow, *, reverse: bool
) -> Iterator[tuple[float, str, int, SessionFile, _FileIndex]]:
    stem = file.stem
    if index.capped:
        yield window.start, stem, 0, file, index
        return
    count = len(index.starts)
    lines = range(count, 0, -1) if reverse else range(1, count + 1)
    for line in lines:
        stamp = index.stamps[line - 1]
        if stamp is not None and window.contains(stamp):
            yield stamp, stem, line, file, index


def _indexed(files: Sequence[SessionFile]) -> list[tuple[SessionFile, _FileIndex]]:
    out = []
    for file in files:
        try:
            out.append((file, _file_index(file)))
        except OSError:
            continue
    return out


def _cursor_key(
    indexed: Sequence[tuple[SessionFile, _FileIndex]], after: TracePosition, window: TraceWindow
) -> _SortKey:
    for file, index in indexed:
        if file.stem != after.stem:
            continue
        if index.capped and after.line == 0:
            return (window.start, after.stem, 0, 0)
        if 1 <= after.line <= len(index.starts):
            stamp = index.stamps[after.line - 1]
            if stamp is not None:
                return (stamp, after.stem, after.line, after.part)
    raise UnknownCursor(f"unknown trace cursor {after.id!r}")


def _entries_at(
    reader: _LineReader,
    file: SessionFile,
    index: _FileIndex,
    line: int,
    window: TraceWindow,
    redactor: Redactor,
    *,
    full: bool,
) -> list[dict[str, Any]]:
    if line == 0:
        return [_capped_note(file, index, window)] if index.capped else []
    return _line_entries(file.stem, line, reader.line(file, index, line), redactor, full=full)


def read_trace(
    files: Sequence[SessionFile],
    window: TraceWindow,
    redactor: Redactor,
    *,
    after: TracePosition | None = None,
    limit: int = 200,
    tail: bool = False,
) -> list[dict[str, Any]]:
    """Up to `limit` entries of `files` inside `window` and strictly after `after`, oldest first.

    `tail` returns the newest `limit` entries instead of the oldest. Lines are
    merged lazily across files by timestamp and only lines that contribute to
    the result are read, so the cost is bounded by `limit`, not by history.

    Raises:
        UnknownCursor: `after` names no entry of these files.
    """
    if limit <= 0:
        return []
    indexed = _indexed(files)
    floor = _cursor_key(indexed, after, window) if after is not None else None
    streams = [_file_lines(file, index, window, reverse=tail) for file, index in indexed]
    merged = heapq.merge(*streams, key=lambda ref: ref[:3], reverse=tail)
    reader = _LineReader()
    collected: list[dict[str, Any]] = []
    try:
        for stamp, stem, line, file, index in merged:
            if floor is not None and (stamp, stem, line) < floor[:3]:
                if tail:
                    break
                continue
            entries = _entries_at(reader, file, index, line, window, redactor, full=False)
            if floor is not None and (stamp, stem, line) == floor[:3]:
                entries = entries[floor[3] + 1 :]
            if tail:
                collected[:0] = entries
            else:
                collected.extend(entries)
            if len(collected) >= limit:
                break
    finally:
        reader.close()
    return collected[-limit:] if tail else collected[:limit]


def read_entry(
    files: Sequence[SessionFile], window: TraceWindow, entry_id: str, redactor: Redactor
) -> dict[str, Any] | None:
    """One entry of the run (its timestamp inside `window`) by id, nothing truncated; None when absent."""
    position = parse_entry_id(entry_id)
    if position is None:
        return None
    file = next((candidate for candidate in files if candidate.stem == position.stem), None)
    if file is None:
        return None
    reader = _LineReader()
    try:
        index = _file_index(file)
        if position.line > 0:
            if position.line > len(index.starts):
                return None
            stamp = index.stamps[position.line - 1]
            if stamp is None or not window.contains(stamp):
                return None
        entries = _entries_at(reader, file, index, position.line, window, redactor, full=True)
    except OSError:
        return None
    finally:
        reader.close()
    return entries[position.part] if position.part < len(entries) else None


__all__ = [
    "ARG_LIMIT",
    "TEXT_LIMIT",
    "SessionFile",
    "TracePosition",
    "TraceWindow",
    "UnknownCursor",
    "normalize_record",
    "parse_entry_id",
    "parse_iso",
    "read_entry",
    "read_trace",
    "run_window",
    "safe_session_dir",
    "session_files",
]
