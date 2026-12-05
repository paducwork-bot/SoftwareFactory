"""Phase 3 Budgeted Context Compiler & Documentation Optimization (v4.0.1).

Compiles deterministic, token-budgeted context packs from Engineering Intelligence
(`project-os/`, Feature Spec, Context Card, Blast Radius / repairPaths source excerpts,
open review notes, and recent Conversation turns for mid-conversation CLI switching AC-14).

Never dumps lockfiles, `node_modules/`, build dirs, or secret files into Agent context.
Provides concrete token-budget benchmarks against the Phase 1 empirical baseline
(`223,221` input tokens measured on `language-extension/chat.response`).
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Callable

from .path_policy import is_sensitive_path
from .proactive_observer import detect_doc_staleness
from .run_manager import redact_secrets

COMPILER_VERSION = "v3-smart-compacted"
PHASE1_PILOT_BASELINE_TOKENS = 223_221  # Empirical Phase 1 measurement on chat.response

_SYMBOL_LINE_RE = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?(?:def|class|function|interface|type|const\s+[A-Za-z0-9_]+\s*=\s*(?:async\s*)?\(|CREATE\s+TABLE)\b"
)


def estimate_tokens(text: str) -> int:
    """UTF-8-aware deterministic token estimator (~4 bytes per token; accurate for Vietnamese & code)."""
    if not text:
        return 0
    return max(1, (len(text.encode("utf-8")) + 3) // 4)


def _file_sha256_short(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except OSError:
        return ""


def _read_capped(path: Path, max_chars: int) -> tuple[str, bool]:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "", False
    redacted = redact_secrets(raw)
    if len(redacted) <= max_chars:
        return redacted, False
    return redacted[:max_chars] + "\n... [truncated by ContextCompiler]", True


def _extract_smart_code_excerpt(path: Path, max_chars: int) -> tuple[str, bool]:
    """Extract symbol outline + core implementation body instead of only leading license/import headers."""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "", False
    redacted = redact_secrets(raw)
    if len(redacted) <= max_chars:
        return redacted, False

    lines = redacted.splitlines()
    # Collect symbol declarations with line numbers
    outline: list[str] = []
    first_symbol_idx: int | None = None
    for idx, line in enumerate(lines, start=1):
        if _SYMBOL_LINE_RE.match(line):
            if first_symbol_idx is None:
                first_symbol_idx = idx - 1
            outline.append(f"L{idx}: {line.strip()[:110]}")
            if len(outline) >= 18:
                break

    parts: list[str] = []
    budget_left = max_chars
    if outline:
        outline_block = "// Outline:\n" + "\n".join(outline)
        if len(outline_block) <= int(max_chars * 0.45):
            parts.append(outline_block)
            budget_left -= len(outline_block) + 2

    start_idx = first_symbol_idx if (first_symbol_idx is not None and first_symbol_idx > 3) else 0
    body_lines: list[str] = []
    acc = 0
    for idx in range(start_idx, len(lines)):
        ln = f"L{idx + 1}: {lines[idx]}" if start_idx > 0 else lines[idx]
        if acc + len(ln) + 1 > max(200, budget_left - 48):
            break
        body_lines.append(ln)
        acc += len(ln) + 1
    if body_lines:
        parts.append("\n".join(body_lines))
    return "\n\n".join(parts) + "\n... [smart-excerpt by ContextCompiler]", True


def _compact_older_history(older_msgs: list[dict[str, Any]], max_chars: int = 1200) -> str:
    """Condense older conversation turns beyond the recent window into a structured compact digest."""
    if not older_msgs:
        return ""
    bullets: list[str] = []
    total = 0
    for msg in older_msgs:
        sender = str(msg.get("sender") or "human")
        meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
        first_line = " ".join(redact_secrets(str(msg.get("content") or "")).strip().splitlines()[:2]).strip()
        if not first_line:
            continue
        tag = ""
        if meta.get("is_final_plan"):
            tag = " [PLAN]"
        elif msg.get("linked_work_id"):
            tag = f" [wi:{msg['linked_work_id']}]"
        item = f"- {sender}{tag}: {first_line[:140]}"
        if total + len(item) + 1 > max_chars:
            bullets.append(f"- ... ({len(older_msgs) - len(bullets)} earlier turns compacted)")
            break
        bullets.append(item)
        total += len(item) + 1
    return "\n".join(bullets)


class ContextCompiler:
    """Budget-capped Context Compiler powered by Project OS & Feature Map SoT."""

    def __init__(
        self,
        *,
        compiler_version: str = COMPILER_VERSION,
        status_provider: Callable[[str], str] | None = None,
    ) -> None:
        self.compiler_version = compiler_version
        self.status_provider = status_provider

    def compile_context(
        self,
        *,
        project_dir: Path | str,
        project_slug: str,
        feature_id: str | None = None,
        execution_profile: str = "review",
        conversation_history: list[dict[str, Any]] | None = None,
        token_budget: int = 6000,
        custom_instructions: str = "",
        pinned_files: list[str] | None = None,
        excluded_files: list[str] | None = None,
        live_status_summary: str = "",
    ) -> dict[str, Any]:
        """Assemble a strictly budgeted context pack and return provenance & token stats."""
        pdir = Path(project_dir)
        char_budget = max(1200, int(token_budget) * 4)
        sections: list[str] = []
        refs: list[dict[str, Any]] = []
        truncated_sections: list[str] = []
        used_chars = 0
        excluded_set = {str(p).strip().lstrip("./") for p in (excluded_files or []) if str(p).strip()}

        # Reserve guaranteed budget for Operator Instructions FIRST so earlier sections can never starve them!
        reserved_instr_chars = 0
        redacted_instr = redact_secrets(custom_instructions).strip() if custom_instructions.strip() else ""
        if redacted_instr:
            reserved_instr_chars = min(len(redacted_instr) + 40, max(400, int(char_budget * 0.18)))

        def _append_section(name: str, header: str, body: str, max_share: float = 0.35, *, use_reserved: bool = False) -> None:
            nonlocal used_chars
            avail_budget = char_budget if use_reserved else max(0, char_budget - reserved_instr_chars)
            remaining = avail_budget - used_chars
            if remaining < 200 or not body.strip():
                if body.strip():
                    truncated_sections.append(name)
                return
            cap = min(remaining, max(300, int(char_budget * max_share)))
            content = body.strip()
            was_cut = False
            if len(content) > cap:
                content = content[:cap] + "\n... [budget-capped]"
                was_cut = True
            block = f"### {header}\n{content}"
            sections.append(block)
            used_chars += len(block) + 2
            if was_cut:
                truncated_sections.append(name)

        # 1) Feature Spec (highest priority when feature-scoped)
        spec: dict[str, Any] = {}
        if feature_id:
            spec_p = pdir / "project-os" / "verification" / "features" / f"{feature_id}.json"
            if spec_p.is_file():
                try:
                    spec = json.loads(spec_p.read_text(encoding="utf-8"))
                    refs.append({
                        "kind": "feature_spec",
                        "path": f"project-os/verification/features/{feature_id}.json",
                        "sha256": _file_sha256_short(spec_p),
                    })
                    spec_lines = [
                        f"- Feature: `{feature_id}` (owner={spec.get('owner', '')}, profile={execution_profile})",
                        f"- RepairPaths: {', '.join(spec.get('repairPaths') or [])}",
                        f"- Test: {spec.get('test') or '(none)'}",
                        "- Flow nodes:",
                    ]
                    for n in (spec.get("flow") or [])[:12]:
                        spec_lines.append(f"  * `{n.get('id')}` -> `{n.get('path')}`: {n.get('check', '')}")
                    spec_lines.append("- Scenarios:")
                    for sc in (spec.get("scenarios") or [])[:8]:
                        spec_lines.append(f"  * `{sc.get('id')}` [{sc.get('lane')}]: {sc.get('expect', '')}")
                    _append_section("feature_spec", f"Feature Spec ({feature_id})", "\n".join(spec_lines), max_share=0.25)
                except (OSError, json.JSONDecodeError):
                    pass

        # 2) Conversation Transfer Summary with Automatic Older-Turn Compaction (AC-14)
        if conversation_history:
            conv_lines: list[str] = []
            recent_window = 10
            if len(conversation_history) > recent_window:
                compacted = _compact_older_history(conversation_history[:-recent_window], max_chars=min(1200, char_budget // 8))
                if compacted:
                    conv_lines.append("**Compacted Earlier Context:**\n" + compacted)
            tail = conversation_history[-recent_window:]
            for msg in tail:
                sender = msg.get("sender", "human")
                adapter = msg.get("adapter_id") or ""
                model = msg.get("model") or ""
                meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
                agent_name = str(meta.get("agent_name") or "").strip()
                phase = str(meta.get("phase") or "").strip()
                who = sender
                if sender == "agent" and agent_name:
                    who = f"agent:{agent_name}" + (f"/{phase}" if phase else "")
                adapter_tag = f"{adapter}/{model}" if (adapter and model) else (adapter or model)
                link = f" [wi:{msg['linked_work_id']}]" if msg.get("linked_work_id") else ""
                per_msg_cap = (
                    1400
                    if (meta.get("is_final_plan") or meta.get("needs_user_input") or phase in ("synthesis", "clarification"))
                    else 600
                )
                txt = redact_secrets(str(msg.get("content") or "")).strip()[:per_msg_cap]
                conv_lines.append(f"- **{who}**{f' ({adapter_tag})' if adapter_tag else ''}{link}: {txt}")
            _append_section(
                "conversation_history",
                f"Persistent Conversation History ({len(tail)} recent + {max(0, len(conversation_history) - len(tail))} compacted)",
                "\n".join(conv_lines),
                max_share=0.28,
            )

        # 3) Feature Context Card
        if spec.get("context"):
            ctx_p = pdir / str(spec["context"])
            if ctx_p.is_file() and not is_sensitive_path(str(spec["context"])):
                txt, cut = _read_capped(ctx_p, min(4000, char_budget // 4))
                refs.append({"kind": "context_card", "path": str(spec["context"]), "sha256": _file_sha256_short(ctx_p)})
                _append_section("context_card", f"Feature Context Card (`{spec['context']}`)", txt, max_share=0.20)
                if cut and "context_card" not in truncated_sections:
                    truncated_sections.append("context_card")

        # 4) Live Dashboard / Project Telemetry & Project OS Current State
        status_md = str(live_status_summary or "").strip()
        if not status_md and self.status_provider is not None:
            try:
                status_md = str(self.status_provider(project_slug) or "").strip()
            except Exception:
                status_md = ""
        if status_md:
            refs.append({"kind": "live_status", "path": "dashboard/live-status", "sha256": hashlib.sha256(status_md.encode("utf-8")).hexdigest()[:16]})
            status_title = (
                "Live SoftwareFactory Dashboard Status"
                if project_slug == "factory"
                else f"Live Project Status ({project_slug})"
            )
            _append_section(
                "live_status",
                status_title,
                redact_secrets(status_md),
                max_share=0.24 if project_slug == "factory" else 0.12,
            )

        cs_p = pdir / "project-os" / "current-state.md"
        if cs_p.is_file() and "project-os/current-state.md" not in excluded_set:
            txt, _ = _read_capped(cs_p, min(2800, char_budget // 5))
            refs.append({"kind": "project_os", "path": "project-os/current-state.md", "sha256": _file_sha256_short(cs_p)})
            _append_section("current_state", f"Project State ({project_slug})", txt, max_share=0.15)
        elif project_slug == "factory":
            for rel_doc, kind, title, share in (
                ("factory.yaml", "factory_manifest", "Factory Manifest (`factory.yaml`)", 0.16),
                ("AGENTS.md", "factory_rules", "Factory Agent Rules (`AGENTS.md`)", 0.12),
            ):
                if rel_doc in excluded_set:
                    continue
                doc_p = pdir / rel_doc
                if doc_p.is_file():
                    txt, _ = _read_capped(doc_p, min(2600, char_budget // 5))
                    refs.append({"kind": kind, "path": rel_doc, "sha256": _file_sha256_short(doc_p)})
                    _append_section(kind, title, txt, max_share=share)

        # 5) Open Human Review Notes (never miss operator feedback!)
        if feature_id:
            rev_p = pdir / "project-os" / "verification" / "reviews" / f"{feature_id}.review.json"
            if rev_p.is_file():
                try:
                    rev = json.loads(rev_p.read_text(encoding="utf-8"))
                    open_notes = [n for n in (rev.get("humanReview", {}).get("notes") or []) if n.get("status") == "open"]
                    if open_notes:
                        note_lines = [
                            f"- [{n.get('severity')}] {n.get('targetType')}:{n.get('targetId')}: {n.get('text')}"
                            for n in open_notes[:10]
                        ]
                        refs.append({"kind": "review_notes", "path": f"project-os/verification/reviews/{feature_id}.review.json", "sha256": _file_sha256_short(rev_p)})
                        _append_section("open_notes", "Open Human Review Notes", "\n".join(note_lines), max_share=0.12)
                except (OSError, json.JSONDecodeError):
                    pass

        # 6) Key Flow Node & Pinned Source Excerpts (symbol-aware smart extraction, zero secrets)
        candidate_files: list[str] = []
        for pf in (pinned_files or []):
            clean = str(pf).strip().lstrip("./")
            if clean and clean not in candidate_files:
                candidate_files.append(clean)
        for node in (spec.get("flow") or []):
            rel = str(node.get("path") or "").strip().lstrip("./")
            if rel and rel not in candidate_files:
                candidate_files.append(rel)

        if candidate_files and (char_budget - reserved_instr_chars - used_chars) > 600:
            seen_src: set[str] = set()
            src_chunks: list[str] = []
            for rel in candidate_files:
                if rel in seen_src or rel in excluded_set or is_sensitive_path(rel):
                    continue
                fp = (pdir / rel).resolve()
                try:
                    fp.relative_to(pdir.resolve())
                except ValueError:
                    continue
                if not fp.is_file():
                    continue
                seen_src.add(rel)
                per_file_cap = max(500, min(2000, (char_budget - reserved_instr_chars - used_chars) // 3))
                snippet, _ = _extract_smart_code_excerpt(fp, per_file_cap)
                refs.append({"kind": "source_file", "path": rel, "sha256": _file_sha256_short(fp)})
                src_chunks.append(f"#### `{rel}`\n```\n{snippet}\n```")
                if len(src_chunks) >= 5:
                    break
            if src_chunks:
                _append_section("source_excerpts", "Key Feature Source Excerpts", "\n\n".join(src_chunks), max_share=0.30)

        if redacted_instr:
            _append_section("instructions", "Operator Instructions", redacted_instr, max_share=0.18, use_reserved=True)

        # 7) Active SoftwareFactory Tools, Plugins & MCP Connectors (compact, secret-free)
        try:
            import tool_connectors as _tc  # noqa: PLC0415
            tools_md = _tc.build_active_tools_context(project_slug=project_slug, max_chars=700)
            if tools_md:
                _append_section("active_tools", "Connected Factory Tools & MCP", tools_md, max_share=0.08)
        except Exception:
            pass

        compiled_text = "\n\n".join(sections)
        est_tokens = estimate_tokens(compiled_text)
        digest = hashlib.sha256(compiled_text.encode("utf-8")).hexdigest()

        return {
            "compiler_version": self.compiler_version,
            "prompt_context": compiled_text,
            "context_tokens_est": est_tokens,
            "budget_tokens": int(token_budget),
            "within_budget": est_tokens <= int(token_budget) + 64,
            "context_digest": digest,
            "injected_context_refs": refs,
            "truncated_sections": truncated_sections,
        }

    def benchmark_vs_baseline(
        self,
        compiled: dict[str, Any],
        *,
        baseline_tokens: int = PHASE1_PILOT_BASELINE_TOKENS,
    ) -> dict[str, Any]:
        est = int(compiled.get("context_tokens_est") or 0)
        saved = max(0, baseline_tokens - est)
        pct = round((saved / baseline_tokens) * 100.0, 2) if baseline_tokens > 0 else 0.0
        return {
            "baseline_tokens": baseline_tokens,
            "compiled_tokens_est": est,
            "tokens_saved": saved,
            "reduction_pct": pct,
            "compiler_version": compiled.get("compiler_version", self.compiler_version),
        }

    @staticmethod
    def analyze_documentation_health(project_dir: Path | str, *, stale_days: int = 14) -> dict[str, Any]:
        """Proposal-only Documentation Optimization report (never mutates repo files)."""
        pdir = Path(project_dir)
        issues = detect_doc_staleness(pdir, stale_days=stale_days)
        return {
            "project_dir": str(pdir),
            "stale_days_threshold": stale_days,
            "issues_count": len(issues),
            "issues": issues,
        }
