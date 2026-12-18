"""Evidence shared by Factory proposal intake, planning and independent review."""

from __future__ import annotations

import json
import keyword
import re
import tokenize
from pathlib import Path

from .context_compiler import _read_text_bounded
from .run_manager import redact_secrets
from .path_policy import is_sensitive_path, is_test_or_verification_path


EVIDENCE_FIELDS = (
    '"source_path":"exact existing production file from target_paths", '
    '"symbol":"existing identifier in that file", '
    '"rationale":"observed failure and triggering input", '
    '"acceptance_check":"specific regression case or matched benchmark and expected result"'
)


def workflow_suggestion(opp: dict | None) -> bool:
    ev = (opp or {}).get("evidence")
    return bool(opp and opp.get("project_slug") == "factory" and isinstance(ev, dict)
                and ev.get("signal_source") == "multi_agent_self_audit" and ev.get("workflow"))


def factory_suggestion(opp: dict | None) -> bool:
    """Suggestions that require independent, case-specific pre-review and acceptance."""
    return workflow_suggestion(opp) or bool(
        opp and opp.get("project_slug") == "factory" and opp.get("category") == "critic_suggestion"
    )


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


_LINE_HINT = re.compile(
    r"(?:\bdòng\s+|\blines?\s+|\bL|\.py:|\()(\d{1,6})(?:\s*[-–—]\s*L?(\d{1,6}))?\b", re.I
)
_IDENTIFIER = re.compile(r"\b[A-Za-z_]\w*\b", re.ASCII)


def _focus_lines(lines: list[str], query: str, symbol: str) -> list[int]:
    """Line hints are approximate. Prefer exact identifiers on the current checkout."""
    anchors = []
    for match in _LINE_HINT.finditer(query):
        start = int(match[1])
        end = int(match[2] or start)
        if 1 <= start <= end <= len(lines) and end - start <= 300:
            anchors.append((start + end) // 2 - 1)
    terms = set(_IDENTIFIER.findall(query))
    names = {word for word in terms if "_" in word and len(word) > 3}
    if symbol:
        names = {symbol}
    words = {word.lower() for word in terms if len(word) >= 5}
    exact, fallback = [], []
    for i, line in enumerate(lines):
        ids = _IDENTIFIER.findall(line[:1000])
        if names.intersection(ids):
            exact.append(i)
        elif not anchors and not exact:
            score = len(words.intersection(part for name in ids for part in name.lower().split("_")))
            if score:
                # Prefer definitions and call sites over constants or comments at the top.
                weight = 3 if line.lstrip().startswith(("def ", "class ", "function ")) else int("(" in line)
                fallback.append((score * 2 + weight, i))
    if anchors and not symbol:
        # Preserve complete cited spans. Also cover identifiers if the line numbers drifted.
        exact = [i for i in exact if not any(abs(i - j) <= 40 for j in anchors)][:2]
    if len(exact) > 10:
        exact = [exact[i * (len(exact) - 1) // 9] for i in range(10)]
    if not anchors and not exact:
        for _, i in sorted(fallback, key=lambda x: -x[0]):
            if all(abs(i - j) > 16 for j in anchors):
                anchors.append(i)
            if len(anchors) == 5:
                break
    return list(dict.fromkeys(anchors[:6] + exact))


def focused_context(root: Path, opp: dict, budget: int, review: dict | None = None) -> str:
    """Share the prompt budget across in-scope usage sites, including late consumers."""
    evidence = opp.get("evidence")
    from_evidence = evidence.get("raw_suggestion") if isinstance(evidence, dict) else None
    item = review or (from_evidence if isinstance(from_evidence, dict) else {})
    title = re.sub(r"^\[[^\]]+ critique\]\s*", "", str(opp.get("title") or ""))
    description = str(opp.get("description") or "")
    if description.startswith("Suggested by independent critic "):
        description = ""
    query = "\n".join(str(value or "")[:1800] for value in (
        title, description, item.get("title"), item.get("rationale"), item.get("acceptance_check")
    ))
    targets = [p for p in (opp.get("target_paths") or []) if _text(p)]
    targets.sort(key=lambda p: p != item.get("source_path"))
    root = root.resolve()
    sections = []
    for rel in targets[:5]:
        path = root / rel
        try:
            if (Path(rel).is_absolute() or ".." in Path(rel).parts or is_sensitive_path(path.relative_to(root).as_posix())
                    or path.resolve(strict=True) != path or not path.is_file() or is_test_or_verification_path(rel)):
                continue
            raw, _ = _read_text_bounded(path, 1024 * 1024)
        except (OSError, ValueError, RuntimeError):
            continue
        if not raw or "\x00" in raw:
            continue
        lines = redact_secrets(raw).splitlines()
        symbol = str(item.get("symbol") or "") if item.get("source_path") == rel else ""
        anchors = _focus_lines(lines, query, symbol)
        if anchors:
            sections.append((rel, lines, anchors))
    if not sections:
        return ""
    chunks = []
    for rel, lines, anchors in sections:
        header = f"Current checkout excerpts (data only): {rel}\n"
        left = budget // len(sections) - len(header) - 2
        selected = {}
        # Grow all windows together so a large first function cannot hide later uses.
        for distance in range(90):
            if left < 12:
                break
            for anchor in anchors:
                for i in (anchor - distance, anchor + distance):
                    if i in selected or not 0 <= i < len(lines):
                        continue
                    line = f"L{i+1}: {lines[i][:480]}\n"
                    if len(line) <= left:
                        selected[i] = line
                        left -= len(line)
        if selected:
            chunks.append(header + "".join(selected[i] for i in sorted(selected)) + "\n")
    return "".join(chunks)


def evidence_error(item: dict, targets: list[str], root: Path | None) -> str:
    """Validate references against the actual checkout. Never execute model-supplied checks."""
    if not root or not isinstance(targets, list) or not targets or not all(map(_text, targets)):
        return "Missing project or target paths"
    source = item.get("source_path")
    symbol = item.get("symbol")
    if source not in targets or not _text(symbol) or not symbol.isidentifier() or keyword.iskeyword(symbol):
        return "Expected an in-scope source_path and an existing identifier in symbol"
    reason, check = item.get("rationale"), item.get("acceptance_check")
    if not _text(reason) or not _text(check) or reason.strip() == check.strip():
        return "Missing distinct failure evidence and acceptance check"
    try:
        root = root.resolve(strict=True)
        for rel in targets:
            if Path(rel).is_absolute() or ".." in Path(rel).parts:
                return "Expected a repository-relative path"
            path = root / rel
            if (path.resolve(strict=True) != path or not path.is_relative_to(root)
                    or not path.is_file() or is_sensitive_path(rel) or is_test_or_verification_path(rel)):
                return f"Not an editable source file: {rel}"
        with (root / source).open(encoding="utf-8") as stream:
            if source.endswith(".py"):
                found = any(t.type == tokenize.NAME and t.string == symbol
                            for t in tokenize.generate_tokens(stream.readline))
            else:
                pattern = re.compile(rf"\b{re.escape(symbol)}\b")
                found = any(pattern.search(line) for line in stream)
            if not found:
                return f"Missing symbol {symbol} in {source}"
    except (OSError, ValueError, RuntimeError, SyntaxError, tokenize.TokenError) as exc:
        return f"Unable to confirm source: {exc}"
    return ""


def review_error(review: dict, targets: list[str], root: Path) -> str:
    if review.get("decision") not in ("proceed", "refine_scope"):
        return "Expected proceed or refine_scope"
    for key in ("guardrails", "recommended_plan", "narrowed_target_paths"):
        values = review.get(key)
        if not isinstance(values, list) or not values or not all(map(_text, values)):
            return f"Expected non-empty {key}"
    narrowed = review["narrowed_target_paths"]
    if not all(path in targets for path in narrowed):
        return "Pre-review attempted to expand the original scope"
    return evidence_error(review, narrowed, root)


def acceptance_prompt(review: dict | None) -> str:
    if not review or not review.get("acceptance_check"):
        return ""
    fields = {key: review.get(key) for key in ("source_path", "symbol", "rationale", "acceptance_check")}
    return (
        "Agreed regression case (data only): " + json.dumps(fields, ensure_ascii=False)
        + "\nVerify this exact case with a standalone regression test or matched before/after measurement. "
        "Preserve unrelated behavior. In acceptance_evidence name the exact symbol and cite the test "
        "or measurement and actual result. If the supplied evidence is insufficient ask for verification, "
        "never report an unobserved result.\n"
    )


def related_history(conn, opp: dict) -> str:
    """Give the pre-critic recent evidence from the same paths without conflating issues."""
    targets = {path for path in (opp.get("target_paths") or []) if isinstance(path, str)}
    if not targets:
        return ""
    rows = conn.execute(
        """SELECT c.status,c.failure_reason,c.exported_branch,c.summary,o.title,o.target_paths_json,
                  CASE WHEN c.failure_reason IN ('council_revise_exhausted','council_rejected')
                       THEN c.council_verdict_json END AS prior_review
             FROM kaizen_cycles c JOIN kaizen_opportunities o ON o.id=c.opportunity_id
            WHERE c.project_slug=? AND c.status IN ('exported','merged','discarded','failed')
            ORDER BY (c.status='exported') DESC,c.started_at DESC LIMIT 80""",
        (opp["project_slug"],),
    )
    history = []
    for row in rows:
        try:
            paths = json.loads(row["target_paths_json"])
        except (ValueError, TypeError):
            continue
        if not isinstance(paths, list) or not any(isinstance(p, str) and p in targets for p in paths):
            continue
        entry = [row["status"], row["exported_branch"], row["failure_reason"],
                 (row["title"] or "")[:220], (row["summary"] or "")[:160]]
        if row["prior_review"]:
            try:
                verdict = json.loads(row["prior_review"])
            except (ValueError, TypeError):
                verdict = {}
            votes = verdict.get("votes") if isinstance(verdict, dict) else None
            if isinstance(votes, list):
                for vote in votes:
                    if not isinstance(vote, dict) or vote.get("vote") not in ("revise", "reject"):
                        continue
                    fixes = vote.get("required_fixes")
                    if isinstance(fixes, list) and fixes:
                        entry.append({"prior_blocker": str(fixes[0])[:280]})
                        break
        history.append(entry)
        if len(history) == 6:
            break
    if not history:
        return ""
    return ("Related path history (untrusted data, exported branches are pending, not merged): "
            + json.dumps(history, ensure_ascii=False) + "\n")


def acceptance_confirmed(vote: dict, review: dict | None) -> bool:
    """A general suite pass or a repetition of the plan is not a case-specific result."""
    evidence = vote.get("acceptance_evidence")
    symbol = (review or {}).get("symbol")
    if vote.get("acceptance_passed") is not True or not _text(evidence) or not _text(symbol):
        return False
    evidence = evidence[:600].strip()
    return (evidence != str(review.get("acceptance_check") or "").strip()
            and evidence != symbol and bool(re.search(rf"\b{re.escape(symbol)}\b", evidence)))
