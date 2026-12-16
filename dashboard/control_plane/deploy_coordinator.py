"""Factory-Wide Coordinated Deploy Barrier (Zero-Interruption Rendezvous).

Before any `factory` self-upgrade or manual reload restarts the live dashboard server,
`DeployCoordinator` broadcasts a draining signal across ALL SoftwareFactory subsystems:
  - Autonomous Kaizen Director (`autonomous_director.py`)
  - Long-Horizon Mission Engine (`mission_engine.py`)
  - Daily GitHub Scout / Arena (`github_scout.py`)
  - Background Chat Jobs (`chat_jobs`)
  - CLI/Script Reload (`scripts/safe-reload-dashboard.sh`)

Every party finishes its CURRENT in-flight turn naturally and refrains from starting any NEW
turn until the coordinated deploy completes and the fresh process clears the barrier on boot.
Zero running work is interrupted mid-turn and zero tokens are wasted by mid-flight restarts!
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .contracts import utc_now_iso

DEFAULT_BARRIER_TTL_SECONDS = 45 * 60.0  # Safety auto-expiry so a crashed deploy never deadlocks Factory
DEFAULT_PARTIES: tuple[str, ...] = (
    "kaizen_director",
    "mission_engine",
    "github_scout",
    "chat_jobs",
)


def _parse_iso_epoch(raw: Any) -> float | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.timestamp()
    except ValueError:
        return None


class DeployCoordinator:
    """Thread-safe & cross-process coordinated deploy drain barrier stored on WD_BLACK."""

    def __init__(
        self,
        *,
        barrier_path: Path | None = None,
        ttl_seconds: float = DEFAULT_BARRIER_TTL_SECONDS,
    ) -> None:
        self.barrier_path = (
            Path(barrier_path)
            if barrier_path is not None
            else Path("/Volumes/WD_BLACK/System/Temp/sf-deploy-barrier.json")
        )
        self.ttl_seconds = max(60.0, float(ttl_seconds))
        self._lock = threading.Lock()
        self._on_party_idle_callbacks: list[Callable[[str], None]] = []
        self._last_deployed: dict[str, Any] | None = None

    def register_idle_callback(self, cb: Callable[[str], None]) -> None:
        with self._lock:
            if cb not in self._on_party_idle_callbacks:
                self._on_party_idle_callbacks.append(cb)

    def _read_disk_unlocked(self) -> dict[str, Any]:
        if not self.barrier_path.is_file():
            return {}
        try:
            data = json.loads(self.barrier_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return {}
        except (OSError, ValueError):
            return {}
        # Auto-expire stale barrier past safety TTL
        st = str(data.get("status") or "idle")
        if st in ("draining", "deploying"):
            ts = _parse_iso_epoch(data.get("updated_at") or data.get("requested_at"))
            if ts is not None and (time.time() - ts) > self.ttl_seconds:
                self._write_disk_unlocked({
                    "status": "idle",
                    "expired_stale_at": utc_now_iso(),
                    "last_deployed": data.get("last_deployed"),
                })
                return {"status": "idle", "last_deployed": data.get("last_deployed")}
        return data

    def _write_disk_unlocked(self, payload: dict[str, Any]) -> None:
        try:
            self.barrier_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.barrier_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.barrier_path)
        except OSError:
            pass

    def is_draining(self) -> bool:
        """Return True whenever a coordinated factory deploy is draining or executing."""
        with self._lock:
            data = self._read_disk_unlocked()
            return str(data.get("status") or "idle") in ("draining", "deploying")

    def request_deploy(
        self,
        *,
        target_sha: str,
        requested_by: str = "kaizen_director",
        cycle_id: str = "",
        title: str = "",
        reason: str = "",
        sync_target: str = "kaizen",
        merge_pending: bool = False,
        approved_by: str = "",
        project_slug: str = "factory",
    ) -> dict[str, Any]:
        """Broadcast a factory-wide deploy drain notice so every party finishes its current turn before reload.

        `sync_target`:
          - `"kaizen"`: automatic rest-round deploy + push single consolidated `origin/kaizen` branch
          - `"main"`: operator-triggered batch sync -> merge pending branches + deploy + push `origin/kaizen` & `origin/main`
        """
        norm_target = "main" if str(sync_target or "").strip().lower() == "main" else "kaizen"
        now = utc_now_iso()
        with self._lock:
            cur = self._read_disk_unlocked()
            cur_status = str(cur.get("status") or "idle")
            if cur_status in ("draining", "deploying"):
                cycle_ids = list(cur.get("cycle_ids") or [])
                titles = list(cur.get("titles") or [])
                if cycle_id and cycle_id not in cycle_ids:
                    cycle_ids.append(cycle_id)
                if title and title[:120] not in titles:
                    titles.append(title[:120])
                existing_target = "main" if str(cur.get("sync_target") or "").strip().lower() == "main" else "kaizen"
                merged_target = "main" if (existing_target == "main" or norm_target == "main") else "kaizen"
                payload = {
                    **cur,
                    "status": cur_status,
                    "target_sha": target_sha or cur.get("target_sha") or "",
                    "sync_target": merged_target,
                    "merge_pending": bool(cur.get("merge_pending") or merge_pending),
                    "approved_by": str(approved_by or cur.get("approved_by") or ""),
                    "project_slug": str(project_slug or cur.get("project_slug") or "factory"),
                    "reason": str(reason or cur.get("reason") or "")[:240],
                    "cycle_ids": cycle_ids,
                    "titles": titles,
                    "updated_at": now,
                }
            else:
                default_reason = (
                    "Lượt nghỉ đồng bộ: gộp tổng → main, Deploy & Push origin/main"
                    if norm_target == "main"
                    else "Lượt nghỉ đồng bộ: Deploy & Push nhánh kaizen lên GitHub"
                )
                payload = {
                    "status": "draining",
                    "target_sha": str(target_sha or ""),
                    "requested_by": str(requested_by or "kaizen_director"),
                    "sync_target": norm_target,
                    "merge_pending": bool(merge_pending),
                    "approved_by": str(approved_by or ""),
                    "project_slug": str(project_slug or "factory"),
                    "reason": str(reason or default_reason)[:240],
                    "cycle_ids": [cycle_id] if cycle_id else [],
                    "titles": [title[:120]] if title else [],
                    "parties_notified": list(DEFAULT_PARTIES),
                    "requested_at": now,
                    "updated_at": now,
                    "last_deployed": cur.get("last_deployed") or self._last_deployed,
                }
            self._write_disk_unlocked(payload)
            return dict(payload)

    def record_sync_progress(
        self,
        *,
        target_sha: str = "",
        batch_merge: dict[str, Any] | None = None,
        git_push: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist pre-restart batch-merge & GitHub push results onto the barrier file so they survive server reload."""
        now = utc_now_iso()
        with self._lock:
            cur = self._read_disk_unlocked()
            if target_sha:
                cur["target_sha"] = str(target_sha)
            if batch_merge is not None:
                cur["batch_merge"] = dict(batch_merge)
            if git_push is not None:
                cur["git_push"] = dict(git_push)
            cur["updated_at"] = now
            self._write_disk_unlocked(cur)
            return dict(cur)

    def mark_deploying(self) -> dict[str, Any] | None:
        """Transition barrier from `draining` -> `deploying` atomically (returns None if already deploying/idle)."""
        now = utc_now_iso()
        with self._lock:
            cur = self._read_disk_unlocked()
            if str(cur.get("status") or "idle") != "draining":
                return None
            cur["status"] = "deploying"
            cur["deploy_started_at"] = now
            cur["updated_at"] = now
            self._write_disk_unlocked(cur)
            return dict(cur)

    def revert_to_draining(self, *, error: str = "") -> dict[str, Any]:
        """Revert `deploying` -> `draining` cleanly if a deploy wait timed out so next tick retries."""
        now = utc_now_iso()
        with self._lock:
            cur = self._read_disk_unlocked()
            if str(cur.get("status") or "idle") in ("draining", "deploying"):
                cur["status"] = "draining"
                cur["last_error"] = str(error or "")[:240]
                cur["updated_at"] = now
                self._write_disk_unlocked(cur)
            return dict(cur)

    def cancel_deploy(self, *, error: str = "") -> dict[str, Any]:
        """Clear an active barrier without marking a successful deploy (e.g. pre-merge abort on dirty repo)."""
        now = utc_now_iso()
        with self._lock:
            cur = self._read_disk_unlocked()
            payload = {
                "status": "idle",
                "updated_at": now,
                "last_error": str(error or "")[:240],
                "last_deployed": cur.get("last_deployed") or self._last_deployed,
            }
            self._write_disk_unlocked(payload)
            return dict(payload)

    def mark_deployed(
        self,
        *,
        deployed_sha: str = "",
        result: dict[str, Any] | None = None,
        batch_merge: dict[str, Any] | None = None,
        git_push: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Clear barrier after a successful deploy and record last_deployed telemetry."""
        now = utc_now_iso()
        with self._lock:
            cur = self._read_disk_unlocked()
            rec = {
                "sha": deployed_sha or str(cur.get("target_sha") or ""),
                "sync_target": str(cur.get("sync_target") or "kaizen"),
                "approved_by": str(cur.get("approved_by") or ""),
                "cycle_ids": list(cur.get("cycle_ids") or []),
                "titles": list(cur.get("titles") or []),
                "batch_merge": dict(batch_merge) if batch_merge is not None else cur.get("batch_merge"),
                "git_push": dict(git_push) if git_push is not None else cur.get("git_push"),
                "deployed_at": now,
                "result": result or {"ok": True},
            }
            self._last_deployed = rec
            payload = {
                "status": "idle",
                "updated_at": now,
                "last_deployed": rec,
            }
            self._write_disk_unlocked(payload)
            return dict(rec)

    def clear_on_boot(self, *, current_sha: str = "") -> dict[str, Any]:
        """Called by fresh server process on startup: clears completed deploy barrier so all parties resume."""
        with self._lock:
            cur = self._read_disk_unlocked()
            st = str(cur.get("status") or "idle")
            if st in ("draining", "deploying"):
                req_by = str(cur.get("requested_by") or "")
                raw_target = str(cur.get("sync_target") or "").strip().lower()
                sync_target = raw_target or ("local" if req_by == "safe_reload_cli" else "kaizen")
                rec = {
                    "sha": current_sha or str(cur.get("target_sha") or ""),
                    "sync_target": sync_target,
                    "requested_by": req_by,
                    "approved_by": str(cur.get("approved_by") or ""),
                    "cycle_ids": list(cur.get("cycle_ids") or []),
                    "titles": list(cur.get("titles") or []),
                    "batch_merge": cur.get("batch_merge"),
                    "git_push": cur.get("git_push"),
                    "deployed_at": utc_now_iso(),
                    "boot_cleared": True,
                }
                self._last_deployed = rec
                payload = {
                    "status": "idle",
                    "updated_at": utc_now_iso(),
                    "last_deployed": rec,
                }
                self._write_disk_unlocked(payload)
                return dict(payload)
            if cur.get("last_deployed") and not self._last_deployed:
                self._last_deployed = dict(cur["last_deployed"])
            return dict(cur)

    def notify_party_idle(self, party_name: str) -> None:
        """Called when a subsystem finishes an active turn so coordinated deploy can fire immediately."""
        if not self.is_draining():
            return
        with self._lock:
            cbs = list(self._on_party_idle_callbacks)
        for cb in cbs:
            try:
                cb(party_name)
            except Exception:
                pass

    def get_status(self, *, active_counts: dict[str, int] | None = None) -> dict[str, Any]:
        with self._lock:
            cur = self._read_disk_unlocked()
            last_dep = cur.get("last_deployed") or self._last_deployed
        st = str(cur.get("status") or "idle")
        active = st in ("draining", "deploying")
        counts = dict(active_counts or {})
        waiting_on = [f"{k} ({int(v)})" for k, v in counts.items() if int(v or 0) > 0]
        return {
            "active": active,
            "status": st,
            "target_sha": str(cur.get("target_sha") or "") if active else "",
            "requested_by": str(cur.get("requested_by") or "") if active else "",
            "sync_target": str(cur.get("sync_target") or "kaizen") if active else "",
            "merge_pending": bool(cur.get("merge_pending")) if active else False,
            "approved_by": str(cur.get("approved_by") or "") if active else "",
            "project_slug": str(cur.get("project_slug") or "factory") if active else "",
            "reason": str(cur.get("reason") or "") if active else "",
            "cycle_ids": list(cur.get("cycle_ids") or []) if active else [],
            "titles": list(cur.get("titles") or []) if active else [],
            "batch_merge": cur.get("batch_merge") if active else None,
            "git_push": cur.get("git_push") if active else None,
            "parties_notified": list(cur.get("parties_notified") or DEFAULT_PARTIES) if active else [],
            "requested_at": str(cur.get("requested_at") or "") if active else "",
            "waiting_on": waiting_on if active else [],
            "active_counts": counts,
            "ready_to_deploy": bool(active and st == "draining" and not waiting_on),
            "last_error": str(cur.get("last_error") or ""),
            "last_deployed": dict(last_dep) if isinstance(last_dep, dict) else None,
        }
