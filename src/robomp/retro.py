"""Stage-2 post-merge regression blame synthesis, service, and background tip scanner.

Runs a bounded, read-only synthesis over Stage-1 `FixDossier` packages to
extract durable `repo_notes` (invariants, sibling checklists, pitfalls, review
lessons), deduplicated through `retro_runs`.

Two capture entry points keep memory accurate:
  1. Merged-PR hook (`RetroService.schedule_merged_pr`), fired right after
     `cleanup_workspace` on `pull_request.closed` with `merged=true`.
  2. Periodic default-branch tip scanner (`RetroScheduler`), walking new
     first-parent `fix(...)` commits since `retro_sync.last_sha` so direct
     maintainer commits (including `Follows #N` follow-ups) are captured too.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from omp_rpc import HostTool, HostToolContext, RpcClient, RpcCommandError, RpcError, RpcProcessExitError, host_tool

from robomp import blame, notes, persona
from robomp.blame import (
    FixDossier,
    build_fix_dossier,
    is_fix_commit,
    recent_first_parent_commits,
    render_dossier_markdown,
    resolve_ref_sha,
)
from robomp.config import Settings
from robomp.db import Database, RepoNoteRow
from robomp.gateway_relay import agent_access
from robomp.github_backend import GitHubBackend
from robomp.github_client import GitHubError, RepoInfo
from robomp.notes import (
    RECORDABLE_ORIGIN_KINDS,
    VALID_NOTE_KINDS,
    VALID_ORIGIN_KINDS,
    RetroAction,
    RetroVerdict,
    apply_retro_verdict,
    prune_stale_notes,
)
from robomp.repo_config import NotesConfig
from robomp.sandbox import SandboxManager, _reap_slot, _slot_pids
from robomp.slot_pool import SlotPool
from robomp.worker import _build_extra_env

log = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class RetroOutcome:
    """Result of analyzing one fix commit through Stage 1 (+ optionally Stage 2)."""

    repo: str
    fix_sha: str
    status: (
        str  # skipped_duplicate | skipped_non_code | skipped_low_signal | dry_run | recorded | skipped_verdict | failed
    )
    trigger_reason: str | None = None
    origin_kind: str | None = None
    note_id: int | None = None
    archived_note_ids: tuple[int, ...] = ()
    summary: str = ""
    dossier_markdown: str = ""


class RetroSynthesizer(Protocol):
    """Callable Stage-2 backend turning a `FixDossier` into a `RetroVerdict`."""

    def synthesize(
        self,
        *,
        dossier: FixDossier,
        existing_notes: Sequence[RepoNoteRow],
        repo_dir: Path,
        default_branch: str,
        notes_config: NotesConfig,
        slot_uid: int | None = None,
    ) -> RetroVerdict: ...


def build_record_retro_verdict_tool(captured: list[RetroVerdict]) -> HostTool[Any, Any]:
    """Build the single terminal host tool exposed to the Stage-2 retro agent."""

    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        origin_kind = str(args.get("origin_kind") or "").strip()
        if origin_kind not in VALID_ORIGIN_KINDS:
            raise RpcCommandError(
                f"invalid origin_kind {origin_kind!r}; expected one of {sorted(VALID_ORIGIN_KINDS)}",
                error={"message": f"invalid origin_kind {origin_kind!r}"},
            )
        should_record = bool(args.get("should_record", False))
        summary = str(args.get("summary") or "").strip()
        if not summary:
            raise RpcCommandError(
                "record_retro_verdict requires a non-empty 'summary'.",
                error={"message": "summary is required"},
            )
        if should_record and origin_kind not in RECORDABLE_ORIGIN_KINDS:
            raise RpcCommandError(
                f"origin_kind {origin_kind!r} must set should_record=false (non-regression).",
                error={"message": f"origin_kind {origin_kind!r} cannot be recorded"},
            )

        action: RetroAction | None = None
        target_note_id: int | None = None
        kind: Any = None
        title = ""
        body = ""
        paths: tuple[str, ...] = ()
        symbols: tuple[str, ...] = ()

        if should_record:
            raw_action = str(args.get("action") or "create").strip()
            if raw_action not in ("create", "update", "reinforce"):
                raise RpcCommandError(
                    f"action must be 'create', 'update', or 'reinforce'; got {raw_action!r}.",
                    error={"message": "invalid action"},
                )
            action = raw_action  # type: ignore[assignment]
            raw_target = args.get("target_note_id")
            if action in ("update", "reinforce"):
                if not isinstance(raw_target, int) or isinstance(raw_target, bool) or raw_target <= 0:
                    raise RpcCommandError(
                        f"action={action!r} requires a positive integer 'target_note_id'.",
                        error={"message": "target_note_id required"},
                    )
                target_note_id = raw_target
            raw_kind = str(args.get("kind") or "").strip()
            if action == "create" or raw_kind:
                if raw_kind not in VALID_NOTE_KINDS:
                    raise RpcCommandError(
                        f"kind must be one of {sorted(VALID_NOTE_KINDS)}; got {raw_kind!r}.",
                        error={"message": "invalid kind"},
                    )
                kind = raw_kind
            title = str(args.get("title") or "").strip()
            body = str(args.get("body") or "").strip()
            if action in ("create", "update") and (not title or not body):
                raise RpcCommandError(
                    f"action={action!r} requires non-empty 'title' and 'body'.",
                    error={"message": "title and body required"},
                )
            raw_paths = args.get("paths") or []
            if not isinstance(raw_paths, list):
                raise RpcCommandError(
                    "'paths' must be an array of repo-relative paths.", error={"message": "invalid paths"}
                )
            paths = tuple(str(p).strip() for p in raw_paths if isinstance(p, str) and p.strip())
            raw_symbols = args.get("symbols") or []
            if not isinstance(raw_symbols, list):
                raise RpcCommandError(
                    "'symbols' must be an array of symbol names.", error={"message": "invalid symbols"}
                )
            symbols = tuple(str(s).strip() for s in raw_symbols if isinstance(s, str) and s.strip())

        verdict = RetroVerdict(
            origin_kind=origin_kind,
            should_record=should_record,
            summary=summary,
            action=action,
            target_note_id=target_note_id,
            kind=kind,
            title=title,
            body=body,
            paths=paths,
            symbols=symbols,
        )
        captured.append(verdict)
        return f"recorded retro verdict ({origin_kind}, should_record={should_record})"

    return host_tool(
        name="record_retro_verdict",
        description=(
            "Submit the final regression-blame retro verdict for this fix commit. "
            "Call exactly once. Default should_record=false unless a durable, reusable "
            "invariant, sibling-path checklist, pitfall, or review lesson was discovered."
        ),
        parameters={
            "type": "object",
            "properties": {
                "origin_kind": {
                    "type": "string",
                    "enum": sorted(VALID_ORIGIN_KINDS),
                    "description": "Classification of how the fixed bug originated.",
                },
                "should_record": {
                    "type": "boolean",
                    "description": "True only when a reusable note should be created, updated, or reinforced.",
                },
                "summary": {
                    "type": "string",
                    "description": "One-sentence factual summary of what regressed/missed and why.",
                },
                "action": {
                    "type": "string",
                    "enum": ["create", "update", "reinforce"],
                    "description": "When should_record=true: prefer 'update'/'reinforce' on an existing overlapping note.",
                },
                "target_note_id": {
                    "type": "integer",
                    "description": "Existing note id to update or reinforce when action is 'update' or 'reinforce'.",
                },
                "kind": {
                    "type": "string",
                    "enum": sorted(VALID_NOTE_KINDS),
                    "description": "Note category when creating or updating a note.",
                },
                "title": {
                    "type": "string",
                    "description": "Short scannable title (<=100 chars) when action is 'create' or 'update'.",
                },
                "body": {
                    "type": "string",
                    "description": "Concise 2-4 line actionable note (Rule / Why / Check, <=500 chars).",
                },
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Exact repo-relative file paths or directory prefixes (trailing '/') this note applies to.",
                },
                "symbols": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Key function/class/config symbol names referenced by the note.",
                },
            },
            "required": ["origin_kind", "should_record", "summary"],
            "additionalProperties": False,
        },
        execute=execute,
    )


def _slot_isolation_required(settings: Settings) -> bool:
    """Whether `omp` subprocesses must drop privileges to a non-root slot UID."""
    return settings.slot_isolation == "enabled" or (settings.slot_isolation == "auto" and os.geteuid() == 0)


def idle_slot_uid(settings: Settings) -> int | None:
    """Pick an idle slot UID for one-shot CLI invocations when no shared `SlotPool` is running.

    Walks light slots highest-first (opposite `SlotPool`'s FIFO checkout order),
    then work slots, skipping any UID with active processes so a CLI command
    never shares a UID with a live agent. Raises if every configured slot is busy.
    """
    if not _slot_isolation_required(settings):
        return None
    candidates = (*reversed(settings.light_slot_uids), *reversed(settings.work_slot_uids))
    if not candidates:
        return None
    for uid in candidates:
        if not _slot_pids(uid):
            return uid
    raise RuntimeError("all slot UIDs currently have active processes; retry when a slot is idle")


def _prepare_retro_scratch(scratch_root: Path, slot_uid: int | None) -> tuple[Path, dict[str, str]]:
    """Create an empty slot-private cwd, TMPDIR, and XDG tree for a toolless retro subprocess."""
    cwd_dir = scratch_root / "cwd"
    tmpdir = scratch_root / "tmp"
    xdg_root = scratch_root / "xdg"
    xdg_data = xdg_root / "data"
    xdg_state = xdg_root / "state"
    xdg_cache = xdg_root / "cache"
    for directory in (cwd_dir, tmpdir, xdg_data / "omp", xdg_state / "omp", xdg_cache / "omp"):
        directory.mkdir(parents=True, exist_ok=True)

    if slot_uid is not None and os.geteuid() == 0:
        # Parent `_retro` dir only needs traverse (`+x`) so the slot UID can
        # reach its private 0700 subdir without listing sibling runs.
        try:
            scratch_root.parent.chmod(0o711)
        except OSError:
            pass
        for root, dirs, files in os.walk(scratch_root):
            root_path = Path(root)
            os.chown(root_path, slot_uid, slot_uid)
            for name in dirs:
                os.chown(root_path / name, slot_uid, slot_uid)
            for name in files:
                os.chown(root_path / name, slot_uid, slot_uid)
        scratch_root.chmod(0o700)
        cwd_dir.chmod(0o700)
        tmpdir.chmod(0o700)

    env = {
        "TMPDIR": str(tmpdir),
        "TMP": str(tmpdir),
        "TEMP": str(tmpdir),
        "XDG_DATA_HOME": str(xdg_data),
        "XDG_STATE_HOME": str(xdg_state),
        "XDG_CACHE_HOME": str(xdg_cache),
    }
    return cwd_dir, env


class OmpRetroSynthesizer:
    """Stage-2 synthesizer driving a toolless, slot-isolated `omp --mode rpc` subprocess."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def synthesize(
        self,
        *,
        dossier: FixDossier,
        existing_notes: Sequence[RepoNoteRow],
        repo_dir: Path,
        default_branch: str,
        notes_config: NotesConfig,
        slot_uid: int | None = None,
    ) -> RetroVerdict:
        del repo_dir  # Stage-2 sees only the dossier; never expose repo files or git metadata to omp.
        if _slot_isolation_required(self._settings) and slot_uid is None:
            raise RuntimeError("refusing to run retro omp subprocess without slot_uid under active slot isolation")

        profile = self._settings.for_repo(dossier.repo)
        repo_info = RepoInfo(
            full_name=dossier.repo,
            default_branch=default_branch,
            clone_url="",
            private=False,
        )
        dossier_md = render_dossier_markdown(dossier, existing_notes=existing_notes)
        system_prompt = persona.system_append_retro(repo=repo_info, profile=profile)
        kickoff_prompt = persona.kickoff_retro(repo=repo_info, dossier=dossier_md, profile=profile)

        model_pool = notes_config.models or self._settings.model_pool_for_repo(dossier.repo)
        chosen_model = random.choice(model_pool) if model_pool else self._settings.pick_model_for_repo(dossier.repo)
        chosen_thinking = notes_config.thinking or "medium"
        chosen_provider = self._settings.provider_for_repo(dossier.repo)

        captured: list[RetroVerdict] = []
        verdict_tool = build_record_retro_verdict_tool(captured)

        # Ephemeral empty scratch tree: no git worktree, no repo files, no
        # built-in tools, dropped to the acquired slot UID.
        tmp_parent = self._settings.workspace_root / "_retro"
        tmp_parent.mkdir(parents=True, exist_ok=True)
        scratch_root = Path(tempfile.mkdtemp(prefix=f"{dossier.fix_sha[:10]}-", dir=str(tmp_parent)))
        try:
            cwd_dir, slot_env = _prepare_retro_scratch(scratch_root, slot_uid)
            rpc_env = _build_extra_env(self._settings)
            rpc_env.update(slot_env)

            with (
                agent_access(self._settings) as gateway_vars,
                RpcClient(
                    executable=self._settings.omp_command,
                    cwd=cwd_dir,
                    env=rpc_env | gateway_vars,
                    user=slot_uid,
                    group=slot_uid if slot_uid is not None else None,
                    extra_groups=[self._settings.slot_group] if slot_uid is not None else None,
                    tools=(),
                    no_session=True,
                    no_skills=True,
                    no_rules=True,
                    no_ui=True,
                    no_title=True,
                    model=chosen_model,
                    provider=chosen_provider,
                    thinking=chosen_thinking if chosen_thinking != "off" else None,
                    append_system_prompt=system_prompt,
                    custom_tools=(verdict_tool,),
                    extra_args=("--no-extensions",),
                    request_timeout=min(self._settings.request_timeout_seconds, notes_config.task_timeout_seconds),
                    startup_timeout=60.0,
                    max_event_history=self._settings.max_event_history,
                ) as client,
            ):
                client.prompt_and_wait(kickoff_prompt, timeout=notes_config.task_timeout_seconds)
                if not captured:
                    client.prompt_and_wait(
                        "You have not called `record_retro_verdict` yet. Call `record_retro_verdict` once now and stop.",
                        timeout=min(60.0, notes_config.task_timeout_seconds),
                    )
        finally:
            shutil.rmtree(scratch_root, ignore_errors=True)

        if not captured:
            return RetroVerdict(
                origin_kind="inconclusive",
                should_record=False,
                summary="retro agent ended without submitting a verdict",
            )
        return captured[-1]


class RetroService:
    """Coordinates Stage-1 blame dossiers, Stage-2 synthesis, pruning, and tip scans."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        github: GitHubBackend,
        sandbox: SandboxManager,
        synthesizer: RetroSynthesizer | None = None,
        slot_pool: SlotPool | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._github = github
        self._sandbox = sandbox
        self._synthesizer: RetroSynthesizer = synthesizer or OmpRetroSynthesizer(settings)
        self._slot_pool: SlotPool | None = slot_pool
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._inflight_shas: set[tuple[str, str]] = set()

    def analyze_commit(
        self,
        repo: str,
        fix_sha: str,
        *,
        repo_dir: Path,
        default_branch: str = "main",
        trigger_override: str | None = None,
        force: bool = False,
        dry_run: bool = False,
        slot_uid: int | None = None,
    ) -> RetroOutcome:
        """Synchronously run Stage 1 (+ Stage 2 unless `dry_run` or low-signal) for one commit."""
        profile = self._settings.for_repo(repo)
        notes_cfg = profile.notes
        resolved = resolve_ref_sha(repo_dir, fix_sha)
        if resolved is None:
            return RetroOutcome(repo=repo, fix_sha=fix_sha, status="failed", summary=f"unknown git rev {fix_sha!r}")

        if not force and not dry_run and self._db.has_retro_run(repo, resolved):
            return RetroOutcome(repo=repo, fix_sha=resolved, status="skipped_duplicate")

        dossier = build_fix_dossier(
            repo_dir,
            repo,
            resolved,
            db=self._db,
            bot_login=self._settings.bot_login,
            config=notes_cfg,
            trigger_override=trigger_override,
        )
        if dossier is None:
            if not dry_run:
                self._db.record_retro_run(
                    repo=repo,
                    fix_sha=resolved,
                    fix_subject="(non-code or root commit)",
                    culprit_sha=None,
                    culprit_subject=None,
                    culprit_author=None,
                    trigger_reason=trigger_override or "scan",
                    origin_kind="skipped_low_signal",
                    summary="no code-file hunks to analyze",
                )
            return RetroOutcome(repo=repo, fix_sha=resolved, status="skipped_non_code")

        existing_notes = notes.relevant_notes_for_paths(self._db, repo, dossier.code_files, limit=8)
        dossier_md = render_dossier_markdown(dossier, existing_notes=existing_notes)

        if dossier.trigger_reason is None:
            top = dossier.culprits[0] if dossier.culprits else None
            if not dry_run:
                self._db.record_retro_run(
                    repo=repo,
                    fix_sha=dossier.fix_sha,
                    fix_subject=dossier.fix_subject,
                    culprit_sha=top.sha if top else None,
                    culprit_subject=top.subject if top else None,
                    culprit_author=top.author if top else None,
                    trigger_reason="low_signal",
                    origin_kind="skipped_low_signal",
                    summary="below Stage-2 trigger threshold",
                )
            return RetroOutcome(
                repo=repo,
                fix_sha=dossier.fix_sha,
                status="skipped_low_signal",
                origin_kind="skipped_low_signal",
                dossier_markdown=dossier_md,
            )

        if dry_run:
            return RetroOutcome(
                repo=repo,
                fix_sha=dossier.fix_sha,
                status="dry_run",
                trigger_reason=dossier.trigger_reason,
                summary=dossier.fix_subject,
                dossier_markdown=dossier_md,
            )

        effective_slot_uid = slot_uid if slot_uid is not None else idle_slot_uid(self._settings)
        try:
            verdict = self._synthesizer.synthesize(
                dossier=dossier,
                existing_notes=existing_notes,
                repo_dir=repo_dir,
                default_branch=default_branch,
                notes_config=notes_cfg,
                slot_uid=effective_slot_uid,
            )
        except (RpcError, RpcProcessExitError, TimeoutError, Exception) as exc:
            top = dossier.culprits[0] if dossier.culprits else None
            log.warning(
                "retro synthesis failed",
                extra={"repo": repo, "sha": dossier.fix_sha[:12], "err": str(exc)},
            )
            self._db.record_retro_run(
                repo=repo,
                fix_sha=dossier.fix_sha,
                fix_subject=dossier.fix_subject,
                culprit_sha=top.sha if top else None,
                culprit_subject=top.subject if top else None,
                culprit_author=top.author if top else None,
                trigger_reason=dossier.trigger_reason,
                origin_kind="failed",
                summary=f"synthesis failed: {exc}"[:500],
            )
            return RetroOutcome(
                repo=repo,
                fix_sha=dossier.fix_sha,
                status="failed",
                trigger_reason=dossier.trigger_reason,
                origin_kind="failed",
                summary=str(exc),
            )

        note_id, archived = apply_retro_verdict(self._db, dossier, verdict, config=notes_cfg)
        return RetroOutcome(
            repo=repo,
            fix_sha=dossier.fix_sha,
            status="recorded" if note_id is not None else "skipped_verdict",
            trigger_reason=dossier.trigger_reason,
            origin_kind=verdict.origin_kind,
            note_id=note_id,
            archived_note_ids=tuple(archived),
            summary=verdict.summary,
            dossier_markdown=dossier_md,
        )

    def backfill_repo(
        self,
        repo: str,
        *,
        repo_dir: Path,
        default_branch: str = "main",
        ref: str | None = None,
        window: int = 100,
        limit: int = 15,
        force: bool = False,
        dry_run: bool = False,
    ) -> list[RetroOutcome]:
        """Scan up to `window` recent first-parent commits on `ref`, analyzing up to `limit` fixes."""
        target_ref = ref or f"origin/{default_branch}"
        if resolve_ref_sha(repo_dir, target_ref) is None:
            target_ref = "HEAD"
        commits = recent_first_parent_commits(repo_dir, target_ref, limit=window)
        outcomes: list[RetroOutcome] = []
        analyzed = 0
        for sha, subject in commits:
            if not is_fix_commit(subject):
                continue
            outcome = self.analyze_commit(
                repo,
                sha,
                repo_dir=repo_dir,
                default_branch=default_branch,
                force=force,
                dry_run=dry_run,
            )
            outcomes.append(outcome)
            if outcome.status in ("recorded", "skipped_verdict", "dry_run", "failed"):
                analyzed += 1
                if analyzed >= limit:
                    break
        if not dry_run:
            prune_stale_notes(repo_dir, self._db, repo, default_branch=default_branch, ref=target_ref)
        return outcomes

    async def scan_repo(
        self,
        repo: str,
        *,
        clone_url: str | None = None,
        default_branch: str | None = None,
    ) -> int:
        """Refresh the shared clone pool for `repo`, analyze new fix commits, and prune stale notes.

        Returns the number of commits sent through Stage-2 synthesis.
        """
        profile = self._settings.for_repo(repo)
        notes_cfg = profile.notes
        if not notes_cfg.enabled or not notes_cfg.retro_enabled:
            return 0
        if clone_url is None or default_branch is None:
            repo_info = await self._github.get_repo(repo)
            clone_url = repo_info.clone_url
            default_branch = repo_info.default_branch
        assert clone_url is not None and default_branch is not None

        pool_dir = await asyncio.to_thread(
            self._sandbox.ensure_clone,
            repo=repo,
            clone_url=clone_url,
            default_branch=default_branch,
            refresh=True,
        )
        slot_uid: int | None = None
        acquired = False
        if self._slot_pool is not None:
            slot_uid = await self._slot_pool.acquire()
            acquired = True
        try:
            return await asyncio.to_thread(
                self._scan_pool_sync, repo, pool_dir, default_branch, notes_cfg, slot_uid=slot_uid
            )
        finally:
            if acquired and self._slot_pool is not None:
                await self._slot_pool.recycle(slot_uid, _reap_slot)

    def _scan_pool_sync(
        self,
        repo: str,
        pool_dir: Path,
        default_branch: str,
        notes_cfg: NotesConfig,
        *,
        slot_uid: int | None = None,
    ) -> int:
        ref = f"origin/{default_branch}"
        head_sha = resolve_ref_sha(pool_dir, ref)
        if head_sha is None:
            ref = "HEAD"
            head_sha = resolve_ref_sha(pool_dir, ref)
        if head_sha is None:
            return 0

        watermark = self._db.retro_watermark(repo)
        if watermark is not None and watermark == head_sha:
            prune_stale_notes(pool_dir, self._db, repo, default_branch=default_branch, ref=ref)
            return 0
        if watermark is not None and resolve_ref_sha(pool_dir, watermark) is None:
            watermark = None

        commits = recent_first_parent_commits(
            pool_dir,
            ref,
            since_sha=watermark,
            limit=max(notes_cfg.max_commits_per_scan * 4, 40),
        )
        # Analyze oldest-first so notes build up chronologically and later
        # commits can consolidate onto earlier notes.
        commits.reverse()
        synthesized = 0
        for sha, subject in commits:
            if not is_fix_commit(subject):
                continue
            key = (repo.lower(), sha)
            if key in self._inflight_shas:
                continue
            self._inflight_shas.add(key)
            try:
                outcome = self.analyze_commit(
                    repo,
                    sha,
                    repo_dir=pool_dir,
                    default_branch=default_branch,
                    slot_uid=slot_uid,
                )
            finally:
                self._inflight_shas.discard(key)
            if outcome.status in ("recorded", "skipped_verdict", "failed"):
                synthesized += 1
                if synthesized >= notes_cfg.max_commits_per_scan:
                    # Watermark stops at the last inspected commit so the next
                    # tick picks up the remainder rather than skipping it.
                    self._db.set_retro_watermark(repo, sha)
                    prune_stale_notes(pool_dir, self._db, repo, default_branch=default_branch, ref=ref)
                    return synthesized

        self._db.set_retro_watermark(repo, head_sha)
        pruned = prune_stale_notes(pool_dir, self._db, repo, default_branch=default_branch, ref=ref)
        log.info(
            "retro scan complete",
            extra={
                "repo": repo,
                "head": head_sha[:12],
                "synthesized": synthesized,
                "pruned_notes": len(pruned),
            },
        )
        return synthesized

    async def notify_merged_pr(
        self,
        repo: str,
        *,
        merge_commit_sha: str,
        pr_number: int,
        pr_title: str,
        pr_author: str,
    ) -> RetroOutcome | None:
        """Run retro analysis on a freshly merged fix/bot PR after `cleanup_workspace`."""
        profile = self._settings.for_repo(repo)
        notes_cfg = profile.notes
        if not notes_cfg.enabled or not notes_cfg.retro_enabled or not merge_commit_sha:
            return None
        bot_authored = blame._author_matches_bot(pr_author, "", self._settings.bot_login)
        tracked = self._db.find_issue_by_pr(repo, pr_number) is not None
        if not (is_fix_commit(pr_title) or bot_authored or tracked):
            return None

        key = (repo.lower(), merge_commit_sha)
        if key in self._inflight_shas:
            return None
        self._inflight_shas.add(key)
        try:
            repo_info = await self._github.get_repo(repo)
            pool_dir = await asyncio.to_thread(
                self._sandbox.ensure_clone,
                repo=repo,
                clone_url=repo_info.clone_url,
                default_branch=repo_info.default_branch,
                refresh=True,
            )
            trigger = "pr_merged" if (bot_authored or tracked) else None
            slot_uid: int | None = None
            acquired = False
            if self._slot_pool is not None:
                slot_uid = await self._slot_pool.acquire()
                acquired = True
            try:
                outcome = await asyncio.to_thread(
                    self.analyze_commit,
                    repo,
                    merge_commit_sha,
                    repo_dir=pool_dir,
                    default_branch=repo_info.default_branch,
                    trigger_override=trigger,
                    slot_uid=slot_uid,
                )
            finally:
                if acquired and self._slot_pool is not None:
                    await self._slot_pool.recycle(slot_uid, _reap_slot)
            log.info(
                "retro merged pr complete",
                extra={
                    "repo": repo,
                    "pr": pr_number,
                    "sha": merge_commit_sha[:12],
                    "status": outcome.status,
                    "note_id": outcome.note_id,
                },
            )
            return outcome
        except GitHubError as exc:
            log.warning(
                "retro merged pr failed (github)",
                extra={"repo": repo, "pr": pr_number, "err": f"{exc.status} {exc.message}"},
            )
            return None
        except Exception:
            log.exception("retro merged pr failed", extra={"repo": repo, "pr": pr_number})
            return None
        finally:
            self._inflight_shas.discard(key)

    def schedule_merged_pr(self, repo: str, payload: Mapping[str, Any]) -> None:
        """Fire-and-forget retro analysis for a merged PR webhook payload."""
        pr = payload.get("pull_request")
        if not isinstance(pr, Mapping) or not bool(pr.get("merged")):
            return
        merge_sha = str(pr.get("merge_commit_sha") or "").strip()
        number = pr.get("number")
        if not merge_sha or not isinstance(number, int):
            return
        title = str(pr.get("title") or "")
        author = str(((pr.get("user") or {}) if isinstance(pr.get("user"), Mapping) else {}).get("login") or "")

        async def _run() -> None:
            await self.notify_merged_pr(
                repo,
                merge_commit_sha=merge_sha,
                pr_number=number,
                pr_title=title,
                pr_author=author,
            )

        task = asyncio.create_task(_run(), name=f"retro-pr-{number}")
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def stop_background_tasks(self, *, timeout: float = 5.0) -> None:
        """Cancel and await any in-flight merged-PR retro tasks on shutdown."""
        if not self._bg_tasks:
            return
        pending = list(self._bg_tasks)
        for task in pending:
            task.cancel()
        await asyncio.wait(pending, timeout=timeout)
        self._bg_tasks.clear()


class RetroScheduler:
    """Periodic default-branch scanner feeding `RetroService.scan_repo`."""

    def __init__(self, *, settings: Settings, service: RetroService) -> None:
        self._settings = settings
        self._service = service
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None

    @property
    def enabled(self) -> bool:
        return self._settings.retro_scan_seconds > 0

    async def start(self) -> None:
        if not self.enabled:
            log.info("retro scheduler disabled")
            return
        if self._task is not None:
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="retro-scheduler")
        log.info(
            "retro scheduler started",
            extra={"interval_seconds": self._settings.retro_scan_seconds},
        )

    async def stop(self) -> None:
        if self._task is not None:
            assert self._stop_event is not None
            self._stop_event.set()
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except TimeoutError:
                self._task.cancel()
                try:
                    await self._task
                except (asyncio.CancelledError, Exception):
                    pass
            finally:
                self._task = None
                self._stop_event = None
        await self._service.stop_background_tasks()

    async def _run(self) -> None:
        assert self._stop_event is not None
        interval = float(self._settings.retro_scan_seconds)
        # Sleep first so startup never stalls or fires immediate git fetches
        # before the worker pool and proxy settle.
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=min(interval, 60.0))
            return
        except TimeoutError:
            pass
        while not self._stop_event.is_set():
            try:
                await self.tick()
            except Exception:
                log.exception("retro scan tick failed")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except TimeoutError:
                continue

    async def tick(self) -> int:
        """Scan every allowlisted repo once. Returns total commits synthesized."""
        total = 0
        for repo in self._settings.repo_allowlist:
            try:
                total += await self._service.scan_repo(repo)
            except GitHubError as exc:
                log.warning(
                    "retro scan failed; will retry next tick",
                    extra={"repo": repo, "status": exc.status, "gh_message": exc.message},
                )
            except Exception:
                log.exception("retro scan failed for repo", extra={"repo": repo})
        return total


__all__ = [
    "OmpRetroSynthesizer",
    "RetroOutcome",
    "RetroScheduler",
    "RetroService",
    "RetroSynthesizer",
    "build_record_retro_verdict_tool",
]
