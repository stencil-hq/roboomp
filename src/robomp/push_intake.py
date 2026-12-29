"""Push intake: digests of background profiles that an application sends itself (RFC 002).

A digest becomes an intake item like a pulled one, with two differences: no
backend holds a claim on it (its `claim_id` is empty, so nothing is renewed or
acknowledged), and at most one waits per repository.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from robomp.db import Database
from robomp.trace_summary import scrub_text

log = logging.getLogger(__name__)

DIGEST_KIND = "digest"
MAX_REPORT_BYTES = 128 << 10
# A report's quotes, newlines and non-ASCII characters take more room as JSON.
MAX_BODY_BYTES = 4 * MAX_REPORT_BYTES
# Of the report, what the prompt quotes; the agent reads the rest from a file.
_PROMPT_REPORT_CHARS = 24_000
# Earlier items listed in the prompt.
_EARLIER_LIMIT = 30

DigestOutcome = Literal["queued", "replaced", "duplicate"]


class ProfileDigest(BaseModel):
    """The request body of RFC 002. Unknown fields are ignored, so that senders can add some."""

    model_config = ConfigDict(strict=True, frozen=True)

    v: Literal[1]
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    app: str = Field(min_length=1, max_length=64)
    build: str = Field(min_length=1, max_length=128)
    target: str = Field(min_length=1, max_length=64)
    since: int = Field(ge=0)
    until: int = Field(ge=0, lt=1 << 40)
    report: str = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> ProfileDigest:
        if self.until < self.since:
            raise ValueError("until is before since")
        if len(self.report.encode("utf-8", errors="replace")) > MAX_REPORT_BYTES:
            raise ValueError(f"report is larger than {MAX_REPORT_BYTES} bytes")
        return self


def queue_digest(db: Database, repo: str, digest: ProfileDigest) -> DigestOutcome:
    """Queue a run on `digest`, or put it in place of one no run has started on.

    Not atomic by itself: call it from the event loop, without awaiting in between.
    """
    if db.has_intake_item(repo, DIGEST_KIND, digest.id):
        return "duplicate"
    diagnostic = {
        "kind": DIGEST_KIND,
        "app": scrub_text(digest.app),
        "version": scrub_text(digest.build),
        "target": scrub_text(digest.target),
        "since": digest.since,
        "until": digest.until,
        "report": scrub_text(digest.report),
    }
    payload: dict[str, Any] = {"action": DIGEST_KIND, "diagnostic": diagnostic}
    if db.replace_queued_digest(repo, item_key=digest.id, payload=payload):
        log.info("intake digest replaced", extra={"repo": repo})
        return "replaced"

    opaque = hashlib.sha256(f"{repo}:{DIGEST_KIND}:{digest.id}".encode()).hexdigest()[:10]
    key = f"{repo}#intake:{DIGEST_KIND}:{opaque}"
    delivery_id = f"intake:{DIGEST_KIND}:{uuid.uuid4().hex[:16]}"
    db.upsert_intake_item(
        key=key,
        repo=repo,
        kind=DIGEST_KIND,
        item_key=digest.id,
        claim_id="",
        lease_until=0,
        delivery_id=delivery_id,
        workspace_id=f"diag-{opaque}",
    )
    db.record_event(
        delivery_id=delivery_id,
        event_type="intake",
        repo=repo,
        issue_key=key,
        payload=payload | {"intake_key": key},
    )
    log.info("intake digest queued", extra={"repo": repo, "delivery": delivery_id, "key": key})
    return "queued"


def _day(timestamp: object) -> str:
    return datetime.fromtimestamp(timestamp if isinstance(timestamp, int) else 0, UTC).strftime("%Y-%m-%d %H:%M")


def _earlier_outcomes(db: Database, repo: str) -> str:
    """What came of the repository's earlier digests and profiles, newest first."""
    lines: list[str] = []
    for item in db.list_intake_items(limit=500, repo=repo):
        if item.kind not in (DIGEST_KIND, "performance") or item.state not in ("done", "dismissed", "pending_ack"):
            continue
        note = " ".join((item.ack_note or "").split())
        if item.pr_url:
            lines.append(f"- {item.pr_url}{f': {note}' if note else ''}")
        elif note:
            lines.append(f"- Not changed ({item.ack_resolution or 'dismissed'}): {note}")
        if len(lines) == _EARLIER_LIMIT:
            break
    return "\n".join(lines)


def digest_prompt_fields(db: Database, repo: str, diagnostic: Mapping[str, Any], *, report_path: str) -> dict[str, Any]:
    """The `diagnostic` scope of `kickoff_digest.md`."""
    report = str(diagnostic.get("report") or "")
    excerpt = report
    if len(report) > _PROMPT_REPORT_CHARS:
        excerpt = report[:_PROMPT_REPORT_CHARS].rpartition("\n")[0] + "\n\n(cut here; the file has the rest)"
    return {
        "app": str(diagnostic.get("app") or "app"),
        "version": str(diagnostic.get("version") or "unknown"),
        "target": str(diagnostic.get("target") or "unknown"),
        "period": f"{_day(diagnostic.get('since'))} to {_day(diagnostic.get('until'))} UTC",
        "report": excerpt,
        "report_path": report_path,
        "earlier": _earlier_outcomes(db, repo),
    }


__all__ = ["DIGEST_KIND", "MAX_BODY_BYTES", "DigestOutcome", "ProfileDigest", "digest_prompt_fields", "queue_digest"]
