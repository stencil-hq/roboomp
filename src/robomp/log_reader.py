"""The console's view of `robomp.log.jsonl`: backwards paging, filters and a live tail.

`logging_config` writes one JSON object per line and rotates the file
(`robomp.log.jsonl` → `.1` → … `.5`). A rename keeps the inode, so an entry is
addressed as `<inode>:<byte offset of its line>`: the id stays valid while the
file rotates. A page cursor is such an id and means "entries before this one",
continuing into older rotated files.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from robomp.redaction import Redactor

LOG_NAME = "robomp.log.jsonl"
_MAX_ROTATIONS = 20
_CHUNK = 64 * 1024
# A page stops after scanning this many bytes even with fewer matches than
# `limit`; its cursor resumes where the scan stopped.
PAGE_SCAN_BYTES = 8 * 1024 * 1024
# A tail poll reads at most this much; the rest follows on the next poll.
TAIL_READ_BYTES = 4 * 1024 * 1024
MAX_LINE_BYTES = 16 * 1024 * 1024

LEVELS: dict[str, int] = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}
_LEVEL_ALIASES = {"WARN": "WARNING", "ERR": "ERROR", "FATAL": "CRITICAL"}
_TOP_LEVEL = frozenset({"ts", "level", "logger", "msg", "exc"})
_DELIVERY_FIELDS = ("delivery", "delivery_id")
_ISSUE_FIELDS = ("key", "issue_key", "issue")


def parse_level(value: str) -> int:
    """Minimum level for a filter (`warn` and friends accepted); ValueError for unknown names."""
    name = value.strip().upper()
    name = _LEVEL_ALIASES.get(name, name)
    if name not in LEVELS:
        raise ValueError(f"unknown log level {value!r}; expected one of {', '.join(LEVELS).lower()}")
    return LEVELS[name]


@dataclass(frozen=True, slots=True)
class LogFilter:
    """Conjunction of the console's log filters; every field optional."""

    min_level: int | None = None
    logger: str | None = None
    """Logger name prefix (`robomp.queue` also matches `robomp.queue.x`)."""
    repo: str | None = None
    delivery: str | None = None
    q: str | None = None
    """Case-insensitive substring of the raw line."""

    def _raw_needles(self) -> tuple[bytes, ...]:
        needles = [value.lower().encode("utf-8") for value in (self.repo, self.delivery, self.q) if value]
        return tuple(needles)

    def matches_raw(self, line: bytes) -> bool:
        """Cheap pre-check on the raw line before it is parsed."""
        needles = self._raw_needles()
        if not needles:
            return True
        lowered = line.lower()
        return all(needle in lowered for needle in needles)

    def matches(self, entry: dict[str, Any]) -> bool:
        if self.min_level is not None and LEVELS.get(str(entry["level"]).upper(), 0) < self.min_level:
            return False
        if self.logger and not (entry["logger"] == self.logger or entry["logger"].startswith(self.logger + ".")):
            return False
        fields = entry["fields"]
        if self.delivery and not any(str(fields.get(name) or "") == self.delivery for name in _DELIVERY_FIELDS):
            return False
        if self.repo:
            repo = self.repo.lower()
            in_repo = str(fields.get("repo") or "").lower() == repo or any(
                str(fields.get(name) or "").lower().startswith(repo + "#") for name in _ISSUE_FIELDS
            )
            if not in_repo:
                return False
        return True


def parse_entry(inode: int, offset: int, raw: bytes) -> dict[str, Any]:
    """A `LogEntry` from one raw line; non-JSON lines become level `RAW`."""
    text = raw.decode("utf-8", errors="replace").strip()
    entry_id = f"{inode}:{offset}"
    try:
        record = json.loads(text)
    except ValueError:
        record = None
    if not isinstance(record, dict):
        return {"id": entry_id, "ts": "", "level": "RAW", "logger": "raw", "msg": text, "fields": {}}
    entry: dict[str, Any] = {
        "id": entry_id,
        "ts": str(record.get("ts") or ""),
        "level": str(record.get("level") or ""),
        "logger": str(record.get("logger") or ""),
        "msg": str(record.get("msg") or ""),
        "fields": {key: value for key, value in record.items() if key not in _TOP_LEVEL},
    }
    if record.get("exc"):
        entry["exc"] = str(record["exc"])
    return entry


def _visible_entry(inode: int, offset: int, raw: bytes, filt: LogFilter, redactor: Redactor) -> dict[str, Any] | None:
    """The redacted entry of one raw line, or None when `filt` leaves it out."""
    if not raw.strip() or not filt.matches_raw(raw):
        return None
    entry = parse_entry(inode, offset, raw)
    if not filt.matches(entry):
        return None
    text = raw.decode("utf-8", errors="replace")
    redacted = redactor.text(text)
    if redacted == text:
        return entry
    # Searching must not find what is hidden, or a secret could be guessed piece by piece.
    entry = redactor.value(entry)
    return entry if filt.matches_raw(redacted.encode("utf-8")) and filt.matches(entry) else None


def parse_cursor(value: str) -> tuple[int, int]:
    """`(inode, offset)` of an entry id; ValueError when malformed."""
    inode, sep, offset = value.partition(":")
    if not sep or not inode.isdigit() or not offset.isdigit():
        raise ValueError(f"invalid log cursor {value!r}")
    return int(inode), int(offset)


def log_files(log_dir: Path) -> list[tuple[Path, int]]:
    """`(path, inode)` of the live log and its rotated siblings, newest first."""
    out: list[tuple[Path, int]] = []
    for index in range(_MAX_ROTATIONS + 1):
        path = log_dir / (LOG_NAME if index == 0 else f"{LOG_NAME}.{index}")
        try:
            out.append((path, path.stat().st_ino))
        except OSError:
            if index > 0:
                break
    return out


def _last_line_boundary(fh: Any, end: int) -> int:
    """Offset just past the last newline before byte `end` (0 when there is none)."""
    position = end
    while position > 0:
        step = min(_CHUNK, position)
        fh.seek(position - step)
        newline = fh.read(step).rfind(b"\n")
        if newline != -1:
            return position - step + newline + 1
        position -= step
    return 0


def _lines_backward(fh: Any, end: int) -> Iterator[tuple[int, bytes]]:
    """`(offset, line)` of the complete lines before byte `end`, newest first.

    Whatever follows the last newline before `end` (a partially written line)
    is skipped.
    """
    position = _last_line_boundary(fh, end)
    carry = b""
    first = True
    while position > 0:
        size = min(_CHUNK, position)
        position -= size
        fh.seek(position)
        pieces = (fh.read(size) + carry).split(b"\n")
        # pieces[0] may continue in the previous chunk; every later piece is a
        # whole line, except the empty one after the very last newline.
        carry = pieces[0]
        body = pieces[1:-1] if first else pieces[1:]
        first = False
        offset = position + len(carry) + 1
        complete: list[tuple[int, bytes]] = []
        for piece in body:
            complete.append((offset, piece))
            offset += len(piece) + 1
        yield from reversed(complete)
    if carry:
        yield 0, carry


def read_page(
    log_dir: Path, filt: LogFilter, redactor: Redactor, *, cursor: str | None, limit: int
) -> tuple[list[dict[str, Any]], str | None]:
    """Up to `limit` matching entries before `cursor` (default: the end), newest last, plus the older-page cursor."""
    files = log_files(log_dir)
    start_index = 0
    end: int | None = None
    if cursor is not None:
        inode, end = parse_cursor(cursor)
        start_index = next((i for i, (_, file_inode) in enumerate(files) if file_inode == inode), -1)
        if start_index < 0:
            return [], None
    collected: list[dict[str, Any]] = []
    scanned = 0
    for index in range(start_index, len(files)):
        path, inode = files[index]
        try:
            fh = path.open("rb")
        except OSError:
            continue
        with fh:
            size = os.fstat(fh.fileno()).st_size
            file_end = min(end, size) if index == start_index and end is not None else size
            for offset, raw in _lines_backward(fh, file_end):
                scanned += len(raw) + 1
                entry = _visible_entry(inode, offset, raw, filt, redactor)
                if entry is not None:
                    collected.append(entry)
                    if len(collected) >= limit:
                        return collected[::-1], entry["id"]
                if scanned >= PAGE_SCAN_BYTES:
                    return collected[::-1], f"{inode}:{offset}"
    return collected[::-1], None


class LogTail:
    """Follows the live log across rotation (inode change) and truncation (size shrink)."""

    def __init__(self, log_dir: Path, filt: LogFilter, redactor: Redactor, *, cursor: str | None = None) -> None:
        self._dir = log_dir
        self._filter = filt
        self._redactor = redactor
        self._inode: int | None = None
        self._offset = 0
        if cursor is not None:
            inode, offset = parse_cursor(cursor)
            path = next((p for p, file_inode in log_files(log_dir) if file_inode == inode), None)
            if path is not None:
                self._inode = inode
                self._offset = self._line_end(path, offset)
                return
        self._start_at_end()

    @property
    def _path(self) -> Path:
        return self._dir / LOG_NAME

    def _start_at_end(self) -> None:
        try:
            with self._path.open("rb") as fh:
                stat = os.fstat(fh.fileno())
                self._inode = stat.st_ino
                self._offset = _last_line_boundary(fh, stat.st_size)
        except OSError:
            self._inode, self._offset = None, 0

    @staticmethod
    def _line_end(path: Path, offset: int) -> int:
        """Offset just past the line starting at `offset` (so the tail resumes strictly after it)."""
        with path.open("rb") as fh:
            fh.seek(offset)
            line = fh.readline()
        return offset + len(line) if line.endswith(b"\n") else offset

    def _read(self, path: Path, inode: int, budget: int, *, rotated: bool) -> tuple[list[dict[str, Any]], int]:
        """Entries of the complete lines after the current offset, reading about `budget` bytes.

        A line longer than `budget` is still read whole (up to `MAX_LINE_BYTES`,
        beyond which it is consumed as it is, so the tail always advances). A
        rotated file is final, so its unterminated last line counts too.
        Returns the entries and the bytes consumed.
        """
        try:
            with path.open("rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                fh.seek(self._offset)
                data = fh.read(max(budget, 1))
                while b"\n" not in data and len(data) < MAX_LINE_BYTES:
                    more = fh.read(min(_CHUNK, MAX_LINE_BYTES - len(data)))
                    if not more:
                        break
                    data += more
        except OSError:
            return [], 0
        if not data:
            return [], 0
        end = data.rfind(b"\n") + 1
        if (end == 0 and len(data) >= MAX_LINE_BYTES) or (rotated and self._offset + len(data) >= size):
            end = len(data)
        out: list[dict[str, Any]] = []
        offset = self._offset
        for raw in data[:end].split(b"\n"):
            if offset >= self._offset + end:
                break
            entry = _visible_entry(inode, offset, raw, self._filter, self._redactor)
            if entry is not None:
                out.append(entry)
            offset += len(raw) + 1
        self._offset += end
        return out, end

    def poll(self, budget: int = TAIL_READ_BYTES) -> tuple[list[dict[str, Any]], bool]:
        """Entries appended since the previous poll, oldest first, reading at most `budget` bytes.

        After a rotation the file being followed (now `.1`, or older after
        several rotations) is drained completely, then each newer sibling in
        order, then the live file. Returns the entries and whether more is
        already waiting (the budget ran out).
        """
        out: list[dict[str, Any]] = []
        while budget > 0:
            files = log_files(self._dir)
            if not files or files[0][0].name != LOG_NAME:
                return out, False
            position = next((i for i, (_, inode) in enumerate(files) if inode == self._inode), None)
            if position is None:
                # Never followed a file yet, or ours rotated out of retention:
                # resume at the oldest retained file still unread.
                position = 0 if self._inode is None else len(files) - 1
                self._inode, self._offset = files[position][1], 0
            path, inode = files[position]
            try:
                size = path.stat().st_size
            except OSError:
                return out, False
            if position == 0 and size < self._offset:
                self._offset = 0  # truncated in place
            entries, consumed = self._read(path, inode, budget, rotated=position > 0)
            out.extend(entries)
            budget -= consumed
            if position == 0:
                return out, budget <= 0
            if self._offset < size:
                return out, True
            self._inode, self._offset = files[position - 1][1], 0
        return out, True


__all__ = ["LOG_NAME", "LogFilter", "LogTail", "log_files", "parse_cursor", "parse_entry", "parse_level", "read_page"]
