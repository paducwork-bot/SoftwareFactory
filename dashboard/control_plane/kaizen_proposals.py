"""Evidence shared by Factory proposal intake, planning and independent review."""

from __future__ import annotations

import json
import keyword
import re
import tokenize
from pathlib import Path

from .path_policy import is_sensitive_path, is_test_or_verification_path


EVIDENCE_FIELDS = (
    '"source_path":"exact existing production file from target_paths", '
    '"symbol":"existing identifier in that file", '
    '"rationale":"observed failure and triggering input", '
    '"acceptance_check":"specific regression case or matched benchmark and expected result"'
)


def factory_suggestion(opp: dict | None) -> bool:
    return bool(opp and opp.get("project_slug") == "factory" and opp.get("category") == "critic_suggestion")


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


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
