"""Phase 3 Persistent Project Agent Chat & Feature Mini-Chat (AC-13, AC-14 — v4.0.1).

Design invariants:
  - Decouples `conversations` (persistent Engineering thread stored in SQLite) from
    `conversation_adapter_sessions` (per-adapter native CLI session IDs).
  - AC-13: One Conversation holds lightweight Q&A turns AND multiple linked `work_items`
    & `runs` (`origin_surface='chat'`, `work_items.conversation_id = conversation_id`).
  - AC-14: Switching CLI adapters mid-conversation preserves 100% of `chat_messages`,
    records separate rows in `conversation_adapter_sessions`, and uses `ContextCompiler`
    to reconstruct compact budgeted context for the newly selected adapter (or resumes
    native session when returning to an adapter that supports `supports_native_resume`).
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any, Callable

from .capabilities import select_adapter
from .chat_policy import resumable_session
from .context_compiler import ContextCompiler
from .contracts import (
    DiskHeadroomMode,
    ExecutionProfile,
    is_real_cli_session_id,
    new_id,
    utc_now_iso,
)
from .db import ControlPlaneDB
from .governance_store import GovernanceStore
from .goal_chat import run_goal_loop
from .planning_chat import (
    build_context_only_fallback_prompt,
    has_time_budget_for_retry,
    is_headless_permission_denied_failure,
    is_session_resume_not_found_failure,
    normalize_model_name,
    resolve_effective_model,
    responder_has_builtin_session_retry,
    run_planning_discussion,
    sanitize_planning_config_models,
)
from .run_manager import redact_secrets


def _parse_json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (json.JSONDecodeError, TypeError, ValueError):
        return {}


def _redact_metadata(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _redact_metadata(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_metadata(v) for v in value]
    return redact_secrets(value) if isinstance(value, str) else value


def _hydrate_conversation(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["session_mode"] = str(d.get("session_mode") or "standard")
    d["planning_config"] = sanitize_planning_config_models(_parse_json_obj(d.get("planning_config_json")))
    return d


def _hydrate_message(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["model"] = normalize_model_name(d.get("model"), max_len=120)
    d["metadata"] = _parse_json_obj(d.get("metadata_json"))
    return d

_ACTION_INTENT_RE = re.compile(
    r"\b(fix|repair|implement|build|refactor|run\s+review|review\s+feature|patch|sửa\s+lỗi|triển\s+khai)\b",
    re.I,
)
_QA_NEGATION_RE = re.compile(
    r"^\s*(explain|describe|how\s+does|what\s+does|why\s+does|tell\s+me|don'?t\s+(?:fix|build|edit|implement|patch)|"
    r"do\s+not\s+(?:fix|build|edit|implement|patch)|giải\s+thích|phân\s+tích|đừng\s+(?:sửa|build|code|triển\s+khai)|"
    r"chỉ\s+(?:hỏi|xem|giải\s+thích|phân\s+tích))\b",
    re.I,
)


def normalize_chat_execution_mode(raw_mode: str | None) -> str:
    """Normalize chat mode into ('review', 'auto', 'turbo', 'planning', 'plan_single', 'goal', 'work_item').

    - 'review'      : Request Review (read-only analysis & proposal; aliases: request_review, qa, plan)
    - 'auto'        : Balanced workspace execution (read/edit files & run safe commands directly via CLI)
    - 'turbo'       : Full autonomous execution without permission prompts (aliases: full_auto, yolo)
    - 'planning'    : Multi-agent Planning Group debate (2–3 agents, read-only)
    - 'plan_single' : Codex-style single-model read-only Plan turn using active model
    - 'goal'        : Codex-style autonomous Goal loop (execute -> verify -> iterate until achieved)
    - 'work_item'   : Explicit internal/legacy Control Plane Work Item dispatch only
    """
    m = str(raw_mode or "").strip().lower()
    if m == "planning":
        return "planning"
    if m in ("plan_single", "plan-single"):
        return "plan_single"
    if m == "goal":
        return "goal"
    if m == "work_item":
        return "work_item"
    if m in ("review", "request_review", "request-review", "readonly", "read-only", "qa", "plan"):
        return "review"
    if m in ("turbo", "full_auto", "full-auto", "yolo", "danger"):
        return "turbo"
    if m == "auto":
        return "auto"
    raise ValueError("Chế độ chat không hợp lệ.")


def classify_chat_intent(content: str, explicit_mode: str = "auto") -> tuple[str, str]:
    """Return `(route_mode, execution_profile)` where route_mode in ('qa', 'work_item')."""
    if explicit_mode in ("qa", "work_item"):
        prof = ExecutionProfile.FIX.value if explicit_mode == "work_item" else ExecutionProfile.INVESTIGATE.value
        return explicit_mode, prof
    txt = (content or "").strip()
    if _QA_NEGATION_RE.search(txt):
        return "qa", ExecutionProfile.INVESTIGATE.value
    if _ACTION_INTENT_RE.search(txt):
        if re.search(r"\b(run\s+review|review\s+feature)\b", txt, re.I):
            return "work_item", ExecutionProfile.REVIEW.value
        if re.search(r"\b(build|implement|triển\s+khai)\b", txt, re.I):
            return "work_item", ExecutionProfile.BUILD.value
        return "work_item", ExecutionProfile.FIX.value
    return "qa", ExecutionProfile.INVESTIGATE.value


class ChatService:
    """Manages Persistent Project Conversations, Feature Mini-Chats, and CLI Adapter Handoff."""

    def __init__(
        self,
        db: ControlPlaneDB,
        gov_store: GovernanceStore,
        context_compiler: ContextCompiler,
        *,
        governor: Any = None,
    ) -> None:
        self.db = db
        self.gov = gov_store
        self.compiler = context_compiler
        self.governor = governor

    def _fetch_hydrated_conversation(self, conn: Any, conversation_id: str) -> dict[str, Any] | None:
        row = conn.execute(
            """
            SELECT c.*,
                   p.slug AS project_slug,
                   p.display_name AS project_display_name,
                   p.status AS project_status
              FROM conversations c
              LEFT JOIN projects_ref p ON p.project_id = c.project_id
             WHERE c.id = ?
            """,
            (conversation_id,),
        ).fetchone()
        return _hydrate_conversation(row) if row else None

    def create_conversation(
        self,
        *,
        project_id: str,
        feature_id: str | None = None,
        title: str = "",
        active_adapter: str = "",
        session_mode: str = "standard",
        planning_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cid = new_id("conv")
        now = utc_now_iso()
        mode_clean = "planning" if str(session_mode or "").strip().lower() == "planning" else "standard"
        cfg_json = json.dumps(sanitize_planning_config_models(planning_config), ensure_ascii=False)
        final_title = redact_secrets(title.strip()) or (
            f"Feature Chat: {feature_id}"
            if feature_id
            else ("Planning Group Chat" if mode_clean == "planning" else "Project Agent Chat")
        )
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            conn.execute(
                """
                INSERT INTO conversations(
                    id, project_id, feature_id, title, active_adapter,
                    session_mode, planning_config_json, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                (cid, project_id, feature_id, final_title, active_adapter, mode_clean, cfg_json, now, now),
            )
            return self._fetch_hydrated_conversation(conn, cid)

    def update_conversation_planning_config(
        self,
        conversation_id: str,
        *,
        session_mode: str | None = None,
        planning_config: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        now = utc_now_iso()
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            existing = conn.execute("SELECT * FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
            if not existing:
                return None
            next_mode = (
                "planning"
                if str(session_mode).strip().lower() == "planning"
                else "standard"
            ) if session_mode is not None else str(existing["session_mode"] or "standard")
            next_cfg_json = (
                json.dumps(sanitize_planning_config_models(planning_config), ensure_ascii=False)
                if planning_config is not None
                else str(existing["planning_config_json"] or "{}")
            )
            conn.execute(
                """
                UPDATE conversations
                   SET session_mode = ?, planning_config_json = ?, updated_at = ?
                 WHERE id = ?
                """,
                (next_mode, next_cfg_json, now, conversation_id),
            )
            return self._fetch_hydrated_conversation(conn, conversation_id)

    def list_conversations(
        self,
        *,
        project_id: str,
        feature_id: str | None = None,
        status: str = "active",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses = ["project_id = ?", "status = ?"]
        params: list[Any] = [project_id, status]
        if feature_id is not None:
            clauses.append("feature_id = ?")
            params.append(feature_id)
        params.append(max(1, min(200, int(limit))))
        with self.db.connection() as conn:
            rows = conn.execute(
                f"""
                WITH target_convs AS (
                    SELECT c.*
                      FROM conversations c
                     WHERE {' AND '.join(clauses)}
                     ORDER BY c.updated_at DESC
                     LIMIT ?
                ),
                msg_counts AS (
                    SELECT conversation_id, COUNT(*) AS cnt
                      FROM chat_messages
                     WHERE conversation_id IN (SELECT id FROM target_convs)
                     GROUP BY conversation_id
                ),
                wi_counts AS (
                    SELECT conversation_id, COUNT(*) AS cnt
                      FROM work_items
                     WHERE conversation_id IN (SELECT id FROM target_convs)
                     GROUP BY conversation_id
                ),
                last_done_jobs AS (
                    SELECT conversation_id, MAX(finished_at) AS last_completed_at
                      FROM chat_jobs
                     WHERE conversation_id IN (SELECT id FROM target_convs)
                       AND status = 'completed'
                       AND finished_at IS NOT NULL
                     GROUP BY conversation_id
                )
                SELECT c.*,
                       COALESCE(mc.cnt, 0) AS message_count,
                       COALESCE(wc.cnt, 0) AS work_item_count,
                       lj.last_completed_at AS last_completed_at
                  FROM target_convs c
                  LEFT JOIN msg_counts mc ON mc.conversation_id = c.id
                  LEFT JOIN wi_counts wc ON wc.conversation_id = c.id
                  LEFT JOIN last_done_jobs lj ON lj.conversation_id = c.id
                 ORDER BY c.updated_at DESC
                """,
                params,
            ).fetchall()
            return [_hydrate_conversation(r) for r in rows]

    def list_all_conversations(
        self,
        *,
        status: str = "active",
        limit: int = 200,
        query: str = "",
    ) -> list[dict[str, Any]]:
        clauses = ["c.status = ?"]
        params: list[Any] = [status]
        q = (query or "").strip()
        if q:
            like = f"%{q}%"
            clauses.append("(c.title LIKE ? OR p.slug LIKE ? OR p.display_name LIKE ?)")
            params.extend([like, like, like])
        params.append(max(1, min(500, int(limit))))
        with self.db.connection() as conn:
            rows = conn.execute(
                f"""
                WITH target_convs AS (
                    SELECT c.*,
                           p.slug AS project_slug,
                           p.display_name AS project_display_name,
                           p.status AS project_status
                      FROM conversations c
                      JOIN projects_ref p ON p.project_id = c.project_id
                     WHERE {' AND '.join(clauses)}
                     ORDER BY c.updated_at DESC
                     LIMIT ?
                ),
                msg_counts AS (
                    SELECT conversation_id, COUNT(*) AS cnt
                      FROM chat_messages
                     WHERE conversation_id IN (SELECT id FROM target_convs)
                     GROUP BY conversation_id
                ),
                wi_counts AS (
                    SELECT conversation_id, COUNT(*) AS cnt
                      FROM work_items
                     WHERE conversation_id IN (SELECT id FROM target_convs)
                     GROUP BY conversation_id
                ),
                last_done_jobs AS (
                    SELECT conversation_id, MAX(finished_at) AS last_completed_at
                      FROM chat_jobs
                     WHERE conversation_id IN (SELECT id FROM target_convs)
                       AND status = 'completed'
                       AND finished_at IS NOT NULL
                     GROUP BY conversation_id
                )
                SELECT c.*,
                       COALESCE(mc.cnt, 0) AS message_count,
                       COALESCE(wc.cnt, 0) AS work_item_count,
                       lj.last_completed_at AS last_completed_at
                  FROM target_convs c
                  LEFT JOIN msg_counts mc ON mc.conversation_id = c.id
                  LEFT JOIN wi_counts wc ON wc.conversation_id = c.id
                  LEFT JOIN last_done_jobs lj ON lj.conversation_id = c.id
                 ORDER BY c.updated_at DESC
                """,
                params,
            ).fetchall()
            return [_hydrate_conversation(r) for r in rows]

    def rename_conversation(self, conversation_id: str, title: str) -> dict[str, Any] | None:
        clean = redact_secrets((title or "").strip())[:120]
        if not clean:
            raise ValueError("Conversation title cannot be empty")
        now = utc_now_iso()
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            cur = conn.execute(
                "UPDATE conversations SET title = ?, updated_at = ? WHERE id = ?",
                (clean, now, conversation_id),
            )
            if cur.rowcount == 0:
                return None
            return self._fetch_hydrated_conversation(conn, conversation_id)

    def archive_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        now = utc_now_iso()
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            cur = conn.execute(
                "UPDATE conversations SET status = 'archived', updated_at = ? WHERE id = ?",
                (now, conversation_id),
            )
            if cur.rowcount == 0:
                return None
            return self._fetch_hydrated_conversation(conn, conversation_id)

    def delete_empty_conversation(self, conversation_id: str) -> bool:
        """Safely delete an orphan conversation ONLY if it has zero messages, jobs, sessions, and work items."""
        cid = str(conversation_id or "").strip()
        if not cid:
            return False
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            exists = conn.execute("SELECT 1 FROM conversations WHERE id = ?", (cid,)).fetchone()
            if not exists:
                return False
            for tbl in ("chat_messages", "conversation_adapter_sessions", "work_items"):
                cnt = conn.execute(f"SELECT COUNT(*) AS c FROM {tbl} WHERE conversation_id = ?", (cid,)).fetchone()
                if cnt and int(cnt["c"] or 0) > 0:
                    return False
            has_chat_jobs = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chat_jobs'"
            ).fetchone()
            if has_chat_jobs:
                cnt_jobs = conn.execute(
                    "SELECT COUNT(*) AS c FROM chat_jobs WHERE conversation_id = ?", (cid,)
                ).fetchone()
                if cnt_jobs and int(cnt_jobs["c"] or 0) > 0:
                    return False
            cur = conn.execute("DELETE FROM conversations WHERE id = ?", (cid,))
            return cur.rowcount > 0

    def get_conversation_detail(self, conversation_id: str) -> dict[str, Any] | None:
        with self.db.connection() as conn:
            conv = self._fetch_hydrated_conversation(conn, conversation_id)
            if not conv:
                return None
            msgs = conn.execute(
                "SELECT * FROM chat_messages WHERE conversation_id = ? ORDER BY id ASC",
                (conversation_id,),
            ).fetchall()
            sessions = conn.execute(
                "SELECT * FROM conversation_adapter_sessions WHERE conversation_id = ? ORDER BY last_used_at DESC",
                (conversation_id,),
            ).fetchall()
            wis = conn.execute(
                "SELECT * FROM work_items WHERE conversation_id = ? ORDER BY created_at ASC",
                (conversation_id,),
            ).fetchall()
            wi_ids = [w["id"] for w in wis]
            runs: list[dict[str, Any]] = []
            if wi_ids:
                ph = ",".join("?" for _ in wi_ids)
                rrows = conn.execute(
                    f"SELECT * FROM runs WHERE work_item_id IN ({ph}) ORDER BY created_at ASC",
                    wi_ids,
                ).fetchall()
                runs = [dict(r) for r in rrows]
            return {
                "conversation": conv,
                "messages": [_hydrate_message(m) for m in msgs],
                "adapter_sessions": [dict(s) for s in sessions],
                "work_items": [dict(w) for w in wis],
                "runs": runs,
            }

    def _permission_retry_count(self, conversation_id: str) -> int:
        """Count persisted permission-denied agent turns when a responder omitted the counter."""
        try:
            with self.db.connection() as conn:
                row = conn.execute(
                    """SELECT COUNT(*) AS n FROM chat_messages
                       WHERE conversation_id = ? AND sender = 'agent'
                         AND (metadata_json LIKE '%\"error_kind\":\"permission_denied\"%'
                              OR metadata_json LIKE '%\"permission_denied\"%'
                              OR metadata_json LIKE '%\"headless_permission_denied\"%')""",
                    (conversation_id,),
                ).fetchone()
                return max(0, int(row["n"] if row else 0))
        except Exception:
            return 0

    def append_message(
        self,
        *,
        conversation_id: str,
        sender: str,
        content: str,
        adapter_id: str | None = None,
        model: str = "",
        metadata: dict[str, Any] | None = None,
        linked_work_id: str | None = None,
        linked_run_id: str | None = None,
    ) -> dict[str, Any]:
        if sender not in ("human", "agent", "system"):
            raise ValueError(f"Invalid sender: {sender!r}")
        now = utc_now_iso()
        safe_content = redact_secrets(content)
        model_clean = normalize_model_name(model, max_len=120)
        meta_json = json.dumps(_redact_metadata(metadata or {}), ensure_ascii=False)
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            cur = conn.execute(
                """
                INSERT INTO chat_messages(
                    conversation_id, sender, content, adapter_id, model, metadata_json,
                    linked_work_id, linked_run_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    conversation_id,
                    sender,
                    safe_content,
                    adapter_id,
                    model_clean,
                    meta_json,
                    linked_work_id,
                    linked_run_id,
                    now,
                ),
            )
            conn.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conversation_id))
            row = conn.execute("SELECT * FROM chat_messages WHERE id = ?", (cur.lastrowid,)).fetchone()
            return _hydrate_message(row)

    def _upsert_adapter_session(
        self,
        *,
        conversation_id: str,
        adapter_id: str,
        native_session_id: str,
        context_digest: str,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            conn.execute(
                """
                INSERT INTO conversation_adapter_sessions(
                    conversation_id, adapter_id, native_session_id, context_digest, last_used_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(conversation_id, adapter_id) DO UPDATE SET
                    native_session_id = excluded.native_session_id,
                    context_digest = excluded.context_digest,
                    last_used_at = excluded.last_used_at
                """,
                (conversation_id, adapter_id, native_session_id, context_digest, now),
            )
            conn.execute(
                "UPDATE conversations SET active_adapter = ?, updated_at = ? WHERE id = ?",
                (adapter_id, now, conversation_id),
            )
            row = conn.execute(
                "SELECT * FROM conversation_adapter_sessions WHERE conversation_id = ? AND adapter_id = ?",
                (conversation_id, adapter_id),
            ).fetchone()
            return dict(row)

    def _insert_adapter_session_if_absent(
        self,
        *,
        conversation_id: str,
        adapter_id: str,
        native_session_id: str,
        context_digest: str,
    ) -> dict[str, Any]:
        """Atomic CAS insert for recovery: never clobbers a row written concurrently by another turn."""
        now = utc_now_iso()
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            cur = conn.execute(
                """
                INSERT INTO conversation_adapter_sessions(
                    conversation_id, adapter_id, native_session_id, context_digest, last_used_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(conversation_id, adapter_id) DO NOTHING
                """,
                (conversation_id, adapter_id, native_session_id, context_digest, now),
            )
            if cur.rowcount > 0:
                conn.execute(
                    "UPDATE conversations SET active_adapter = ?, updated_at = ? WHERE id = ?",
                    (adapter_id, now, conversation_id),
                )
            row = conn.execute(
                "SELECT * FROM conversation_adapter_sessions WHERE conversation_id = ? AND adapter_id = ?",
                (conversation_id, adapter_id),
            ).fetchone()
            return dict(row)

    def _get_adapter_session(
        self,
        *,
        conversation_id: str,
        adapter_id: str,
    ) -> dict[str, Any] | None:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM conversation_adapter_sessions WHERE conversation_id = ? AND adapter_id = ?",
                (conversation_id, adapter_id),
            ).fetchone()
            return dict(row) if row else None

    def _clear_stale_adapter_session_if_matching(
        self,
        *,
        conversation_id: str,
        adapter_id: str,
        expected_session_id: str,
    ) -> bool:
        stale_sid = str(expected_session_id or "").strip()
        if not stale_sid:
            return False
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            cur = conn.execute(
                """
                DELETE FROM conversation_adapter_sessions
                 WHERE conversation_id = ?
                   AND adapter_id = ?
                   AND native_session_id = ?
                """,
                (conversation_id, adapter_id, stale_sid),
            )
            return cur.rowcount > 0

    def send_planning_message(
        self,
        *,
        conversation_id: str,
        content: str,
        planning_config: dict[str, Any] | None = None,
        feature_id: str | None = None,
        token_budget: int = 6000,
        agent_responder: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        execution_responder: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        cancel_event: threading.Event | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        governor: Any = None,
        deadline_mono: float | None = None,
    ) -> dict[str, Any]:
        """Run a multi-agent Planning Group Chat debate inside this persistent conversation."""
        return run_planning_discussion(
            chat_service=self,
            conversation_id=conversation_id,
            content=content,
            planning_config=planning_config,
            feature_id=feature_id,
            token_budget=token_budget,
            agent_responder=agent_responder,
            execution_responder=execution_responder,
            cancel_event=cancel_event,
            on_event=on_event,
            governor=governor if governor is not None else self.governor,
            deadline_mono=deadline_mono,
        )

    def send_goal_message(
        self,
        *,
        conversation_id: str,
        content: str,
        adapter_override: str = "",
        model: str = "",
        permission_mode: str = "auto",
        goal_config: dict[str, Any] | None = None,
        feature_id: str | None = None,
        visual_mode: str | None = None,
        token_budget: int = 6000,
        qa_responder: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        cancel_event: threading.Event | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        on_goal_event: Callable[[dict[str, Any]], None] | None = None,
        deadline_mono: float | None = None,
    ) -> dict[str, Any]:
        """Run a Codex-style autonomous Goal loop inside this persistent conversation."""
        return run_goal_loop(
            chat_service=self,
            conversation_id=conversation_id,
            content=content,
            adapter_override=adapter_override,
            model=model,
            permission_mode=permission_mode,
            goal_config=goal_config,
            feature_id=feature_id,
            visual_mode=visual_mode,
            token_budget=token_budget,
            qa_responder=qa_responder,
            cancel_event=cancel_event,
            on_progress=on_progress,
            on_goal_event=on_goal_event,
            deadline_mono=deadline_mono,
        )

    def send_message(
        self,
        *,
        conversation_id: str,
        content: str,
        mode: str = "auto",
        adapter_override: str = "",
        model: str = "",
        execution_profile: str | None = None,
        feature_id: str | None = None,
        visual_mode: str | None = None,
        token_budget: int = 6000,
        qa_responder: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        work_item_executor: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        planning_config: dict[str, Any] | None = None,
        planning_responder: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        execution_responder: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        goal_config: dict[str, Any] | None = None,
        cancel_event: threading.Event | None = None,
        on_planning_event: Callable[[dict[str, Any]], None] | None = None,
        on_goal_event: Callable[[dict[str, Any]], None] | None = None,
        deadline_mono: float | None = None,
    ) -> dict[str, Any]:
        """Process a persistent chat turn: adaptive adapter selection, AC-14 handoff, direct CLI execution modes."""
        if not isinstance(content, str) or not content.strip():
            raise ValueError("Tin nhắn không được để trống.")
        raw_mode = str(mode).strip().lower()
        norm_mode = normalize_chat_execution_mode(raw_mode)
        if norm_mode == "planning":
            return self.send_planning_message(
                conversation_id=conversation_id,
                content=content,
                planning_config=planning_config,
                feature_id=feature_id,
                token_budget=token_budget,
                agent_responder=planning_responder,
                execution_responder=execution_responder,
                cancel_event=cancel_event,
                on_event=on_planning_event,
                deadline_mono=deadline_mono,
            )
        if norm_mode == "goal":
            goal_perm = str((goal_config or {}).get("permission_mode") or "auto")
            return self.send_goal_message(
                conversation_id=conversation_id,
                content=content,
                adapter_override=adapter_override,
                model=model,
                permission_mode=goal_perm,
                goal_config=goal_config,
                feature_id=feature_id,
                visual_mode=visual_mode,
                token_budget=token_budget,
                qa_responder=qa_responder,
                cancel_event=cancel_event,
                on_goal_event=on_goal_event,
                deadline_mono=deadline_mono,
            )
        detail = self.get_conversation_detail(conversation_id)
        if not detail:
            raise ValueError(f"Conversation not found: {conversation_id}")
        conv = detail["conversation"]
        if conv["status"] != "active":
            raise ValueError(f"Conversation {conversation_id} is archived")

        proj = self.db.get_project_by_id(conv["project_id"])
        if not proj:
            raise ValueError(f"Project not found: {conv['project_id']}")

        policy = self.gov.get_or_create_project_policy(proj["project_id"])
        eff_feature_id = feature_id if feature_id is not None else conv.get("feature_id")

        # 1) Select verified adapter (Project Default + System Selection + User Override)
        selected = select_adapter(
            self.db,
            project_default=str(policy.get("default_adapter") or ""),
            allowed_adapters=policy.get("allowed_adapters") or None,
            user_override=adapter_override,
            require_readonly=False,
            require_structured=False,
        )
        adapter_id = selected["adapter_id"]
        prev_adapter = str(conv.get("active_adapter") or "")
        switched_adapter = bool(prev_adapter and prev_adapter != adapter_id)

        # Direct Codex/Antigravity execution modes ('review' | 'auto' | 'turbo' | 'plan_single') never auto-hijack into Work Items;
        # only an explicit legacy `mode="work_item"` caller dispatches a Control Plane Work Item.
        is_explicit_work_item = norm_mode == "work_item"
        is_single_plan = norm_mode == "plan_single"
        exec_mode = "auto" if is_explicit_work_item else ("review" if is_single_plan else norm_mode)
        route_mode = (
            "work_item"
            if is_explicit_work_item
            else ("plan_single" if is_single_plan else ("qa" if raw_mode == "qa" else exec_mode))
        )
        inferred_profile = (
            ExecutionProfile.FIX.value
            if is_explicit_work_item
            else (ExecutionProfile.INVESTIGATE.value if exec_mode == "review" else ExecutionProfile.BUILD.value)
        )
        eff_profile = execution_profile or inferred_profile

        req_model = normalize_model_name(model, max_len=120)
        single_plan_turn_id = new_id("splan") if is_single_plan else ""
        # 2) Persist human turn first (so history always contains every user message)
        human_meta: dict[str, Any] = {}
        if is_single_plan:
            human_meta = {"mode": "plan_single", "execution_mode": "review", "planning_turn_id": single_plan_turn_id}
        elif not is_explicit_work_item:
            human_meta = {"execution_mode": exec_mode}
        human_msg = self.append_message(
            conversation_id=conversation_id,
            sender="human",
            content=content,
            adapter_id=adapter_id,
            model=req_model,
            metadata=human_meta,
        )

        # Auto-title new conversations that still have a default placeholder title
        cur_title = str(conv.get("title") or "").strip()
        if (
            not cur_title
            or cur_title in ("Project Agent Chat", "New Conversation")
            or cur_title.startswith("Engineering Thread")
        ):
            first_line = " ".join((content or "").strip().splitlines()[:1]).strip()
            if first_line:
                self.rename_conversation(conversation_id, redact_secrets(first_line)[:68])

        # Use the pre-turn snapshot. Reading all messages, runs and sessions a
        # second time only to remove the just-appended human message is redundant.
        prior_messages = detail["messages"]
        all_messages = [*prior_messages, human_msg]
        existing_sess = next(
            (row for row in detail["adapter_sessions"] if row["adapter_id"] == adapter_id), None,
        )
        existing_sid = resumable_session(existing_sess, prior_messages, selected, exec_mode)
        can_native_resume = bool(existing_sid)
        # The interactive responder adds the full current message after this
        # pack. Do not repeat it as both history and truncated instructions.
        direct_chat = qa_responder is not None and not is_explicit_work_item
        history = prior_messages if direct_chat else all_messages
        if can_native_resume:
            context_mode = "native_resume"
            native_session_id = existing_sid
            handoff_native_session_id = existing_sid
            # Optimization (P1-B): when native CLI session is warm & real, skip redundant disk + host-CLI context scan!
            if direct_chat:
                from .context_compiler import estimate_tokens as _est_tok
                compiled = {
                    "compiler_version": "v3-native-resume-fastpath",
                    "prompt_context": "",
                    "context_tokens_est": _est_tok(content),
                    "budget_tokens": int(token_budget),
                    "within_budget": True,
                    "context_digest": str(existing_sess.get("context_digest") or ""),
                    "injected_context_refs": [],
                    "truncated_sections": [],
                }
            else:
                compiled = self.compiler.compile_context(
                    project_dir=proj["canonical_path"],
                    project_slug=proj["slug"],
                    feature_id=eff_feature_id,
                    execution_profile=eff_profile,
                    resource_surface="chat",
                    conversation_history=all_messages[-4:],
                    token_budget=min(token_budget, 2500),
                    custom_instructions=content,
                )
        else:
            context_mode = "context_compiler_reconstructed"
            handoff_native_session_id = ""
            native_session_id = new_id(f"sess_{adapter_id}")
            compiled = self.compiler.compile_context(
                project_dir=proj["canonical_path"],
                project_slug=proj["slug"],
                feature_id=eff_feature_id,
                execution_profile=eff_profile,
                conversation_history=history,
                token_budget=token_budget,
                custom_instructions="" if direct_chat else content,
                resource_query=human_msg["content"] if direct_chat else "",
                resource_surface="chat",
            )

        if switched_adapter:
            self.append_message(
                conversation_id=conversation_id,
                sender="system",
                content=(
                    f"Switched CLI adapter {prev_adapter} → {adapter_id} "
                    f"({context_mode}, {compiled['context_tokens_est']} est tokens, history={len(all_messages)} turns)."
                ),
                adapter_id=adapter_id,
            )

        handoff_ctx = {
            "conversation_id": conversation_id,
            "project": proj,
            "feature_id": eff_feature_id,
            "adapter": selected,
            "adapter_id": adapter_id,
            "model": req_model,
            "native_session_id": handoff_native_session_id,
            "context_mode": context_mode,
            "switched_adapter": switched_adapter,
            "compiled_context": compiled,
            "content": content,
            "human_message_id": human_msg["id"],
            "execution_profile": eff_profile,
            "execution_mode": exec_mode,
            "plan_mode": "single" if is_single_plan else "",
            "visual_mode": (visual_mode or "").strip().lower(),
        }

        if deadline_mono is not None:
            handoff_ctx["deadline_mono"] = deadline_mono

        # 4) Direct interactive CLI execution (Request Review / Auto / Turbo)
        if not is_explicit_work_item:
            model_used = req_model
            skip_session_upsert = False
            recovery_attempted = False
            headless_perm_retried = False
            resp: dict[str, Any] = {}
            msg_metadata: dict[str, Any] = {"execution_mode": exec_mode}
            if is_single_plan:
                msg_metadata.update({
                    "mode": "plan_single",
                    "plan_engine": "single",
                    "planning_turn_id": single_plan_turn_id,
                    "is_final_plan": False,
                })
            if qa_responder is not None:
                resp = qa_responder(handoff_ctx)
                is_strictly_readonly_turn = (
                    exec_mode == "review"
                    and eff_profile in (ExecutionProfile.INVESTIGATE.value, ExecutionProfile.REVIEW.value)
                )
                stale_sid_used = (
                    handoff_native_session_id
                    if (can_native_resume and is_real_cli_session_id(handoff_native_session_id))
                    else ""
                )
                if (
                    stale_sid_used
                    and is_strictly_readonly_turn
                    and not responder_has_builtin_session_retry(qa_responder)
                    and is_session_resume_not_found_failure(resp)
                    and not (cancel_event is not None and cancel_event.is_set())
                ):
                    has_budget, rem_budget = has_time_budget_for_retry(resp, deadline_mono=deadline_mono)
                    if has_budget:
                        self._clear_stale_adapter_session_if_matching(
                            conversation_id=conversation_id,
                            adapter_id=adapter_id,
                            expected_session_id=stale_sid_used,
                        )
                        if not (cancel_event is not None and cancel_event.is_set()):
                            compiled = self.compiler.compile_context(
                                project_dir=proj["canonical_path"],
                                project_slug=proj["slug"],
                                feature_id=eff_feature_id,
                                execution_profile=eff_profile,
                                conversation_history=history,
                                token_budget=token_budget,
                                resource_query=human_msg["content"],
                                resource_surface="chat",
                            )
                            context_mode = "context_compiler_reconstructed"
                            handoff_native_session_id = ""
                            native_session_id = new_id(f"sess_{adapter_id}")
                            retry_handoff_ctx = {
                                **handoff_ctx,
                                "native_session_id": "",
                                "context_mode": context_mode,
                                "compiled_context": compiled,
                                "session_recovery_attempt": 1,
                            }
                            if rem_budget is not None:
                                retry_handoff_ctx["remaining_budget_seconds"] = rem_budget
                            recovery_attempted = True
                            resp = qa_responder(retry_handoff_ctx)
                if (
                    not recovery_attempted
                    and is_strictly_readonly_turn
                    and is_headless_permission_denied_failure(resp)
                    and not (cancel_event is not None and cancel_event.is_set())
                    and self._permission_retry_count(conversation_id) == 0
                ):
                    has_budget, rem_budget = has_time_budget_for_retry(resp, deadline_mono=deadline_mono)
                    if has_budget:
                        if not str(compiled.get("prompt_context") or "").strip():
                            compiled = self.compiler.compile_context(
                                project_dir=proj["canonical_path"],
                                project_slug=proj["slug"],
                                feature_id=eff_feature_id,
                                execution_profile=eff_profile,
                                conversation_history=history,
                                token_budget=token_budget,
                                resource_query=human_msg["content"],
                                resource_surface="chat",
                            )
                        denied_perms: list[str] = []
                        for _c in (resp, resp.get("metadata") if isinstance(resp.get("metadata"), dict) else {}):
                            _pd = _c.get("permission_denied")
                            if isinstance(_pd, dict):
                                for _p in _pd.get("permissions") or ():
                                    _ps = str(_p or "").strip()
                                    if _ps and _ps not in denied_perms:
                                        denied_perms.append(_ps)
                        fallback_compiled = {
                            **compiled,
                            "prompt_context": build_context_only_fallback_prompt(
                                str(compiled.get("prompt_context") or ""),
                                denied_perms,
                            ),
                        }
                        context_mode = "context_only_permission_fallback"
                        handoff_native_session_id = ""
                        native_session_id = new_id(f"sess_{adapter_id}")
                        retry_handoff_ctx = {
                            **handoff_ctx,
                            "native_session_id": "",
                            "context_mode": context_mode,
                            "compiled_context": fallback_compiled,
                            "context_only_retry": True,
                            "permission_retry_count": 1,
                        }
                        if rem_budget is not None:
                            retry_handoff_ctx["remaining_budget_seconds"] = rem_budget
                        recovery_attempted = True
                        headless_perm_retried = True
                        resp = qa_responder(retry_handoff_ctx)
                reply_text = str(resp.get("reply") or "")
                resp_sid = str(resp.get("native_session_id") or "").strip()
                skip_session_upsert = bool(resp.get("cancelled")) or bool(resp.get("interrupted")) or (resp.get("ok") is False)
                if not skip_session_upsert:
                    if resp.get("reset_session") and not is_real_cli_session_id(resp_sid):
                        native_session_id = new_id(f"sess_{adapter_id}")
                    elif resp_sid:
                        native_session_id = resp_sid
                model_used = resolve_effective_model(resp.get("model"), req_model, max_len=120)
                if isinstance(resp.get("metadata"), dict):
                    msg_metadata.update(resp["metadata"])
            else:
                reply_text = (
                    f"[{adapter_id} · {exec_mode} · {context_mode}] Compiled context ready "
                    f"({compiled['context_tokens_est']} est tokens, refs={len(compiled['injected_context_refs'])}) "
                    f"for `{proj['slug']}`" + (f"/{eff_feature_id}" if eff_feature_id else "") + "."
                )
            cancelled = bool(resp.get("cancelled")) or bool(cancel_event and cancel_event.is_set())
            interrupted = bool(resp.get("interrupted"))
            failed = (resp.get("ok") is False or msg_metadata.get("status") == "error" or not reply_text.strip())
            msg_metadata["execution_mode"] = exec_mode
            if headless_perm_retried:
                msg_metadata["permission_retry_count"] = max(1, int(msg_metadata.get("permission_retry_count") or 0))
                if not (failed or cancelled or interrupted):
                    msg_metadata["headless_permission_recovered"] = True
                elif not (cancelled or interrupted):
                    msg_metadata.setdefault("error_family", "headless_permission_denied")
                    msg_metadata.setdefault("error_kind", "permission_denied")
            elif failed and is_headless_permission_denied_failure(resp):
                msg_metadata.setdefault("error_family", "headless_permission_denied")
                msg_metadata.setdefault("error_kind", "permission_denied")
            # Some CLI responders report permission_denied without the retry count.
            # Derive the count from durable *prior* turns. The first denial stays at
            # zero so the UI offers one deliberate retry, then suppresses loops.
            if msg_metadata.get("error_kind") == "permission_denied":
                supplied = msg_metadata.get("permission_retry_count")
                if isinstance(supplied, bool) or not isinstance(supplied, int) or supplied < 1:
                    msg_metadata["permission_retry_count"] = self._permission_retry_count(conversation_id)
            if cancelled or interrupted or failed:
                msg_metadata["status"] = "cancelled" if cancelled else ("interrupted" if interrupted else "error")
                skip_session_upsert = not (failed and resp.get("reset_session") and not (cancelled or interrupted))
                if not skip_session_upsert:
                    native_session_id = new_id(f"sess_{adapter_id}")
            if qa_responder is None:
                msg_metadata["dry_run"] = True
            if is_single_plan:
                clarification = re.search(r"(?i)\[PLAN_STATUS:\s*NEED_USER_INPUT\]\s*$", reply_text)
                if clarification:
                    msg_metadata["needs_user_input"] = True
                    reply_text = reply_text[:clarification.start()].rstrip() or "Cần làm rõ yêu cầu trước khi lập kế hoạch."
                msg_metadata["is_final_plan"] = bool(
                    qa_responder is not None and not (failed or cancelled or interrupted)
                    and not msg_metadata.get("needs_user_input")
                )
            agent_msg = self.append_message(
                conversation_id=conversation_id,
                sender="agent",
                content=reply_text,
                adapter_id=adapter_id,
                model=model_used,
                metadata=msg_metadata,
            )
            if skip_session_upsert:
                sess_row = (
                    self._get_adapter_session(conversation_id=conversation_id, adapter_id=adapter_id)
                    if recovery_attempted
                    else existing_sess
                )
            elif recovery_attempted:
                sess_row = self._insert_adapter_session_if_absent(
                    conversation_id=conversation_id,
                    adapter_id=adapter_id,
                    native_session_id=native_session_id,
                    context_digest=compiled["context_digest"],
                )
            else:
                sess_row = self._upsert_adapter_session(
                    conversation_id=conversation_id,
                    adapter_id=adapter_id,
                    native_session_id=native_session_id,
                    context_digest=compiled["context_digest"],
                )
            return {
                "ok": not (failed or cancelled or interrupted),
                "cancelled": cancelled,
                "interrupted": interrupted,
                "error": str(msg_metadata.get("error_kind") or "cli_error") if failed else "",
                "route_mode": route_mode,
                "execution_mode": exec_mode,
                "adapter_id": adapter_id,
                "model": model_used,
                "switched_adapter": switched_adapter,
                "context_mode": msg_metadata.get("context_mode") or context_mode,
                "context_tokens_est": compiled["context_tokens_est"],
                "adapter_session": sess_row,
                "human_message": human_msg,
                "agent_message": agent_msg,
                "work_item": None,
                "run": None,
            }

        # Execution route -> Create Work Item linked to conversation_id (AC-13)
        if work_item_executor is not None:
            exec_res = work_item_executor(handoff_ctx)
            wi = exec_res.get("work_item")
            run = exec_res.get("run")
            native_session_id = str(exec_res.get("native_session_id") or native_session_id)
            summary_txt = str(
                exec_res.get("reply")
                or f"Dispatched `{eff_profile}` Work Item {wi['id'] if wi else ''}"
                + (f" (run {run['id']})" if run else "")
            )
        else:
            wi = self.db.create_work_item(
                project_id=proj["project_id"],
                feature_id=eff_feature_id,
                execution_profile=eff_profile,
                title=content.strip()[:120] or f"Chat {eff_profile}",
                origin_surface="chat",
                conversation_id=conversation_id,
            )
            run = None
            summary_txt = (
                f"Created `{eff_profile}` Work Item `{wi['id']}` in persistent thread "
                f"(adapter={adapter_id}, {context_mode}, {compiled['context_tokens_est']} est tokens)."
            )

        agent_msg = self.append_message(
            conversation_id=conversation_id,
            sender="agent",
            content=summary_txt,
            adapter_id=adapter_id,
            model=req_model,
            linked_work_id=wi["id"] if wi else None,
            linked_run_id=run["id"] if run else None,
        )
        sess_row = self._upsert_adapter_session(
            conversation_id=conversation_id,
            adapter_id=adapter_id,
            native_session_id=native_session_id,
            context_digest=compiled["context_digest"],
        )
        return {
            "ok": True,
            "route_mode": "work_item",
            "adapter_id": adapter_id,
            "switched_adapter": switched_adapter,
            "context_mode": context_mode,
            "context_tokens_est": compiled["context_tokens_est"],
            "adapter_session": sess_row,
            "human_message": human_msg,
            "agent_message": agent_msg,
            "work_item": wi,
            "run": run,
        }
