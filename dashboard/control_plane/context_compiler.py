"""Phase 3 Budgeted Context Compiler & Documentation Optimization (v4.0.1).

Compiles deterministic, token-budgeted context packs from Engineering Intelligence
(`project-os/`, Feature Spec, Context Card, Blast Radius / repairPaths source excerpts,
open review notes, and recent Conversation turns for mid-conversation CLI switching AC-14).

Never dumps lockfiles, `node_modules/`, build dirs, or secret files into Agent context.
Provides concrete token-budget benchmarks against the Phase 1 empirical baseline
(`223,221` input tokens measured on `language-extension/chat.response`).
"""

from __future__ import annotations

from . import resource_feedback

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
_SAFE_FEATURE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _strip_dot_slash(p: str) -> str:
    s = p
    while s.startswith("./"):
        s = s[2:]
    return s


def estimate_tokens(text: str) -> int:
    """UTF-8-aware deterministic token estimator (~4 bytes per token; accurate for Vietnamese & code)."""
    if not text:
        return 0
    return max(1, (len(text.encode("utf-8")) + 3) // 4)


_MAX_EXCERPT_READ_BYTES = 262_144  # 256 KiB hard I/O read ceiling per file for smart code excerpts
_SHA256_CHUNK_BYTES = 65_536


def _file_sha256_short(path: Path) -> str:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(_SHA256_CHUNK_BYTES)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()[:16]
    except OSError:
        return ""


def _read_text_bounded(path: Path, max_bytes: int) -> tuple[str, bool]:
    """Read at most `max_bytes` from `path` so oversized/minified files never spike RAM."""
    limit = max(1024, int(max_bytes))
    try:
        with path.open("rb") as fh:
            raw_bytes = fh.read(limit + 1)
    except OSError:
        return "", False
    hit_byte_cap = len(raw_bytes) > limit
    if hit_byte_cap:
        raw_bytes = raw_bytes[:limit]
    return raw_bytes.decode("utf-8", errors="replace"), hit_byte_cap


def _read_capped(path: Path, max_chars: int) -> tuple[str, bool]:
    # Bound I/O read at 4 bytes/char (worst-case UTF-8) + redaction headroom
    read_cap = max(4096, int(max_chars) * 4 + 1024)
    raw, hit_byte_cap = _read_text_bounded(path, read_cap)
    if not raw and not hit_byte_cap:
        return "", False
    redacted = redact_secrets(raw)
    if not hit_byte_cap and len(redacted) <= max_chars:
        return redacted, False
    return redacted[:max_chars] + "\n... [truncated by ContextCompiler]", True


def _extract_smart_code_excerpt(path: Path, max_chars: int) -> tuple[str, bool]:
    """Extract symbol outline + core implementation body with bounded file I/O."""
    read_cap = min(_MAX_EXCERPT_READ_BYTES, max(32_768, int(max_chars) * 8))
    raw, hit_byte_cap = _read_text_bounded(path, read_cap)
    if not raw and not hit_byte_cap:
        return "", False
    redacted = redact_secrets(raw)
    if not hit_byte_cap and len(redacted) <= max_chars:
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
        resource_brief_provider: Callable[..., str] | None = None,
        knowledge_brief_provider: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self.compiler_version = compiler_version
        self.status_provider = status_provider
        self.resource_brief_provider = resource_brief_provider
        self.knowledge_brief_provider = knowledge_brief_provider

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
        resource_query: str = "",
        resource_surface: str = "",
    ) -> dict[str, Any]:
        """Assemble a strictly budgeted context pack and return provenance & token stats."""
        pdir = Path(project_dir)
        pdir_resolved = pdir.resolve()
        byte_budget = max(1200, int(token_budget) * 4)
        sections: list[str] = []
        refs: list[dict[str, Any]] = []
        truncated_sections: list[str] = []
        used_bytes = 0
        excluded_set = {_strip_dot_slash(str(p).strip()) for p in (excluded_files or []) if str(p).strip()}

        # Reserve guaranteed budget for Operator Instructions FIRST so earlier sections can never starve them!
        reserved_instr_bytes = 0
        redacted_instr = redact_secrets(custom_instructions).strip() if custom_instructions.strip() else ""
        if redacted_instr:
            reserved_instr_bytes = min(len(redacted_instr.encode("utf-8")) + 40, max(400, int(byte_budget * 0.18)))

        # Independent capped reservation for curated KB brief (only when budget has ample room, never starves core sections)
        reserved_kb_bytes = min(1050, int(byte_budget * 0.08)) if (self.knowledge_brief_provider and byte_budget >= 6000) else 0

        def _append_section(name: str, header: str, body: str, max_share: float = 0.35, *, use_reserved: bool = False) -> None:
            nonlocal used_bytes
            avail_budget = byte_budget if use_reserved or name in ("active_tools", "factory_tooling_brief", "curated_knowledge_brief") else max(0, byte_budget - reserved_instr_bytes - reserved_kb_bytes)
            # Keep space for connected tools and the task-specific registry even
            # when history, live status and source excerpts fill their shares.
            if name not in ("active_tools", "factory_tooling_brief", "curated_knowledge_brief"):
                avail_budget -= min(3300, int(byte_budget * (0.18 if self.resource_brief_provider else 0.04)))
            remaining = avail_budget - used_bytes
            if remaining < 200 or not body.strip():
                if body.strip():
                    truncated_sections.append(name)
                return
            prefix = f"### {header}\n"
            cap = min(remaining - len(prefix.encode("utf-8")) - 2, max(300, int(byte_budget * max_share)))
            raw = body.strip().encode("utf-8")
            if cap < 32:
                truncated_sections.append(name)
                return
            if len(raw) > cap:
                truncated_sections.append(name)
                if name == "conversation_history":
                    marker = "[Earlier turns omitted]\n"
                    # Retain the beginning of the older digest and spend the rest on recent turns.
                    head = raw[:cap // 5] if raw.startswith(b"**Compacted Earlier Context:") else b""
                    tail_bytes = cap - len(head) - len(marker) - 1
                    content = (head.decode("utf-8", errors="ignore") + "\n" if head else "") + marker
                    content += raw[-tail_bytes:].decode("utf-8", errors="ignore")
                else:
                    marker = "\n... [budget-capped]"
                    content = raw[:cap - len(marker)].decode("utf-8", errors="ignore") + marker
            else:
                content = body.strip()
            block = prefix + content
            sections.append(block)
            used_bytes += len(block.encode("utf-8")) + 2

        # 1) Feature Spec (highest priority when feature-scoped)
        spec: dict[str, Any] = {}
        safe_fid = (
            feature_id
            if (feature_id and ".." not in feature_id and "/" not in feature_id and "\\" not in feature_id and _SAFE_FEATURE_ID_RE.match(feature_id))
            else None
        )
        if safe_fid:
            spec_p = pdir / "project-os" / "verification" / "features" / f"{safe_fid}.json"
            if spec_p.is_file():
                try:
                    spec_p.resolve().relative_to(pdir_resolved)
                    spec = json.loads(spec_p.read_text(encoding="utf-8"))
                    refs.append({
                        "kind": "feature_spec",
                        "path": f"project-os/verification/features/{safe_fid}.json",
                        "sha256": _file_sha256_short(spec_p),
                    })
                    spec_lines = [
                        f"- Feature: `{safe_fid}` (owner={spec.get('owner', '')}, profile={execution_profile})",
                        f"- RepairPaths: {', '.join(spec.get('repairPaths') or [])}",
                        f"- Test: {spec.get('test') or '(none)'}",
                        "- Flow nodes:",
                    ]
                    for n in (spec.get("flow") or [])[:12]:
                        spec_lines.append(f"  * `{n.get('id')}` -> `{n.get('path')}`: {n.get('check', '')}")
                    spec_lines.append("- Scenarios:")
                    for sc in (spec.get("scenarios") or [])[:8]:
                        spec_lines.append(f"  * `{sc.get('id')}` [{sc.get('lane')}]: {sc.get('expect', '')}")
                    _append_section("feature_spec", f"Feature Spec ({safe_fid})", "\n".join(spec_lines), max_share=0.25)
                except (OSError, ValueError, json.JSONDecodeError):
                    pass

        # 2) Conversation Transfer Summary with Automatic Older-Turn Compaction (AC-14)
        if conversation_history:
            conv_lines: list[str] = []
            recent_window = 10
            if len(conversation_history) > recent_window:
                compacted = _compact_older_history(conversation_history[:-recent_window], max_chars=min(1200, byte_budget // 8))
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
                txt = redact_secrets(str(msg.get("content") or "")).strip()
                if len(txt) > per_msg_cap:
                    half = per_msg_cap // 2
                    txt = txt[:half] + " … " + txt[-half:]
                conv_lines.append(f"- **{who}**{f' ({adapter_tag})' if adapter_tag else ''}{link}: {txt}")
            # Prefer recent decisions over the oldest entries when handing off.
            history = "\n".join(conv_lines)
            _append_section(
                "conversation_history",
                f"Persistent Conversation History ({len(tail)} recent + {max(0, len(conversation_history) - len(tail))} compacted)",
                history,
                max_share=0.28,
            )

        # 3) Feature Context Card (enforce containment inside pdir AND block symlinks to sensitive files)
        if spec.get("context"):
            raw_ctx = _strip_dot_slash(str(spec["context"]).strip())
            ctx_p = pdir / raw_ctx
            if raw_ctx and not is_sensitive_path(raw_ctx):
                try:
                    ctx_resolved = ctx_p.resolve()
                    ctx_rel_resolved = ctx_resolved.relative_to(pdir_resolved).as_posix()
                except (OSError, ValueError):
                    ctx_resolved = None
                    ctx_rel_resolved = ""
                if (
                    ctx_resolved is not None
                    and ctx_resolved.is_file()
                    and not is_sensitive_path(ctx_rel_resolved)
                ):
                    txt, cut = _read_capped(ctx_resolved, min(4000, byte_budget // 4))
                    refs.append({"kind": "context_card", "path": raw_ctx, "sha256": _file_sha256_short(ctx_resolved)})
                    _append_section("context_card", f"Feature Context Card (`{raw_ctx}`)", txt, max_share=0.20)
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
            txt, _ = _read_capped(cs_p, min(2800, byte_budget // 5))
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
                    txt, _ = _read_capped(doc_p, min(2600, byte_budget // 5))
                    refs.append({"kind": kind, "path": rel_doc, "sha256": _file_sha256_short(doc_p)})
                    _append_section(kind, title, txt, max_share=share)

        # 5) Open Human Review Notes (never miss operator feedback!)
        if safe_fid:
            rev_p = pdir / "project-os" / "verification" / "reviews" / f"{safe_fid}.review.json"
            if rev_p.is_file():
                try:
                    rev_p.resolve().relative_to(pdir_resolved)
                    rev = json.loads(rev_p.read_text(encoding="utf-8"))
                    open_notes = [n for n in (rev.get("humanReview", {}).get("notes") or []) if n.get("status") == "open"]
                    if open_notes:
                        note_lines = [
                            f"- [{n.get('severity')}] {n.get('targetType')}:{n.get('targetId')}: {n.get('text')}"
                            for n in open_notes[:10]
                        ]
                        refs.append({"kind": "review_notes", "path": f"project-os/verification/reviews/{safe_fid}.review.json", "sha256": _file_sha256_short(rev_p)})
                        _append_section("open_notes", "Open Human Review Notes", "\n".join(note_lines), max_share=0.12)
                except (OSError, ValueError, json.JSONDecodeError):
                    pass

        # 6) Key Flow Node & Pinned Source Excerpts (symbol-aware smart extraction, zero secrets)
        candidate_files: list[str] = []
        for pf in (pinned_files or []):
            clean = _strip_dot_slash(str(pf).strip())
            if clean and clean not in candidate_files:
                candidate_files.append(clean)
        for node in (spec.get("flow") or []):
            rel = _strip_dot_slash(str(node.get("path") or "").strip())
            if rel and rel not in candidate_files:
                candidate_files.append(rel)

        if candidate_files and (byte_budget - reserved_instr_bytes - used_bytes) > 600:
            seen_src: set[str] = set()
            src_chunks: list[str] = []
            for rel in candidate_files:
                if rel in seen_src or rel in excluded_set or is_sensitive_path(rel):
                    continue
                try:
                    fp = (pdir / rel).resolve()
                    rel_resolved = fp.relative_to(pdir_resolved).as_posix()
                except (OSError, ValueError):
                    continue
                if is_sensitive_path(rel_resolved):
                    continue
                if not fp.is_file():
                    continue
                seen_src.add(rel)
                per_file_cap = max(500, min(2000, (byte_budget - reserved_instr_bytes - used_bytes) // 3))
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

        # 8) Verified SoftwareFactory Capability Champions, Task-Aware Auto-Selected Resources & Anti-List
        if self.resource_brief_provider is not None:
            try:
                query_parts: list[str] = []
                if str(resource_query or "").strip():
                    query_parts.append(redact_secrets(str(resource_query)).strip()[:600])
                elif redacted_instr:
                    query_parts.append(redacted_instr[:600])
                if safe_fid:
                    query_parts.append(safe_fid)
                if conversation_history and not str(resource_query or "").strip():
                    recent_human = [
                        str(m.get("content") or "").strip()[:240]
                        for m in conversation_history[-4:]
                        if m.get("sender") == "human" and str(m.get("content") or "").strip()
                    ]
                    if recent_human:
                        query_parts.append(" ".join(recent_human[-2:]))
                brief_query = " ".join(p for p in query_parts if p).strip()[:800]
                try:
                    brief_md = str(
                        self.resource_brief_provider(
                            project_slug,
                            query=brief_query,
                            surface=f"context_compiler:{resource_surface or execution_profile}",
                            **({"target_files": [p for p in (pinned_files or []) if p not in excluded_set]}
                               if resource_surface == "director" and project_slug == "factory" else {}),
                            record_attribution=bool(brief_query),
                        )
                        or ""
                    ).strip()
                except TypeError:
                    # Fallback for legacy 1-arg mock providers
                    brief_md = str(self.resource_brief_provider(project_slug) or "").strip()
                if brief_md:
                    safe_brief = redact_secrets(brief_md)
                    # Preserve complete lines even on small budgets.
                    capacity = min(byte_budget - used_bytes - 65, max(300, int(byte_budget * 0.14)))
                    if brief_query and "\n" in safe_brief and len(safe_brief.encode()) > capacity:
                        safe_brief = safe_brief.encode()[:max(0,capacity)].decode(errors="ignore").rpartition("\n")[0]
                    before = len(sections)
                    refs.append({
                        "kind": "factory_tooling_brief",
                        "path": "shared/resource-registry/registry.json",
                        "sha256": hashlib.sha256(safe_brief.encode("utf-8")).hexdigest()[:16],
                    })
                    _append_section(
                        "factory_tooling_brief",
                        "Verified Factory Stack & Capability Champions",
                        safe_brief,
                        max_share=0.14 if brief_query else 0.10,
                    )
                    if len(sections) > before and brief_query:
                        # Downstream callers cap the assembled context a second time. Keep
                        # the compact task-specific block intact before long source excerpts.
                        section = sections.pop()
                        sections.insert(0, section)
                        refs[-1]["resource_ids"] = resource_feedback.brief_ids(section)
            except Exception:
                pass

        # 9) Curated Knowledge Base Reference Brief (strictly repo-tracked, untrusted-framed, independent cap <= 1000 chars)
        kb_index_version = ""
        if self.knowledge_brief_provider is not None:
            try:
                kb_query = " ".join(
                    p for p in (
                        redact_secrets(str(resource_query or "")).strip()[:400],
                        redacted_instr[:300] if not str(resource_query or "").strip() else "",
                        safe_fid or "",
                    )
                    if p
                ).strip()[:600]
                kb_res = self.knowledge_brief_provider(
                    project_slug=project_slug,
                    query=kb_query,
                    target_paths=[p for p in (pinned_files or []) if p not in excluded_set],
                    surface=f"context_compiler:{resource_surface or execution_profile}",
                    max_chars=min(1000, max(240, byte_budget - used_bytes - 80)),
                )
                if isinstance(kb_res, dict):
                    kb_index_version = str(kb_res.get("kb_index_version") or "")
                    kb_brief = redact_secrets(str(kb_res.get("brief") or "")).strip()
                    kb_refs = kb_res.get("refs") if isinstance(kb_res.get("refs"), list) else []
                    if kb_brief:
                        before_kb = len(sections)
                        _append_section(
                            "curated_knowledge_brief",
                            "Curated Factory Knowledge & Pattern Guardrails",
                            kb_brief,
                            max_share=0.10,
                            use_reserved=True,
                        )
                        if len(sections) > before_kb:
                            for kr in kb_refs[:2]:
                                if isinstance(kr, dict):
                                    refs.append({
                                        "kind": "knowledge_base_doc",
                                        "path": str(kr.get("doc_path") or ""),
                                        "sha256": str(kr.get("doc_sha256") or ""),
                                        "kb_index_version": kb_index_version,
                                    })
            except Exception:
                pass

        compiled_text = "\n\n".join(sections)
        est_tokens = estimate_tokens(compiled_text)
        digest_payload = f"{compiled_text}\n__kb_ver__={kb_index_version}" if kb_index_version else compiled_text
        digest = hashlib.sha256(digest_payload.encode("utf-8")).hexdigest()

        return {
            "compiler_version": self.compiler_version,
            "prompt_context": compiled_text,
            "context_tokens_est": est_tokens,
            "budget_tokens": int(token_budget),
            "within_budget": est_tokens <= int(token_budget) + 64,
            "context_digest": digest,
            "kb_index_version": kb_index_version,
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
