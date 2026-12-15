#!/usr/bin/env python3
"""
Resource Registry Auto-Enrichment v3 (Fast Concurrent Edition)
==============================================================
Fetches objective metrics from GitHub Core API (5,000 req/hr via `gh auth token`
or GITHUB_TOKEN), npm API, and PyPI API concurrently.
Never hits the slow GitHub Search API rate limit!

Usage:
  python3 scripts/enrich-registry.py                 # Enrich all resources (~4-8s!)
  python3 scripts/enrich-registry.py --id gstack     # Enrich one
  python3 scripts/enrich-registry.py --dry-run
"""

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from resource_drift import (
    compute_project_drifts,
    compute_version_drift,
    evaluate_advisories,
    is_enrichable_resource,
    normalize_github_advisories,
    parse_semver_tuple as _parse_semver_tuple,
)
from resource_scoring import compute_combined_score

SF_ROOT = Path(os.environ.get("SF_ROOT") or Path(__file__).resolve().parent.parent)
REGISTRY = SF_ROOT / "shared/resource-registry/registry.json"
CACHE_PATH = Path(
    os.environ.get("SF_ENRICH_CACHE")
    or "/Volumes/WD_BLACK/System/Caches/github-resource-discovery/enrich-http-cache.json"
)
_CACHE_LOCK = threading.Lock()
_HTTP_CACHE: dict[str, dict[str, Any]] = {}
_CACHE_DIRTY = False
_USE_CACHE = True
_ENRICH_STATS = {
    "not_modified_304": 0,
    "network_200": 0,
    "stale_fallbacks": 0,
    "rate_limit_remaining": None,
}
_PERMISSIVE_LICENSES = frozenset({
    "mit", "apache-2.0", "bsd-2-clause", "bsd-3-clause", "isc", "0bsd", "unlicense", "mpl-2.0", "cc0-1.0",
})


def load_http_cache() -> None:
    global _HTTP_CACHE
    if not _USE_CACHE or not CACHE_PATH.is_file():
        return
    try:
        raw = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            with _CACHE_LOCK:
                _HTTP_CACHE = raw
    except (OSError, json.JSONDecodeError):
        pass


def save_http_cache() -> None:
    global _CACHE_DIRTY
    if not _USE_CACHE or not _CACHE_DIRTY:
        return
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _CACHE_LOCK:
            # Cap cache entries to keep file compact on WD_BLACK
            if len(_HTTP_CACHE) > 600:
                sorted_keys = sorted(
                    _HTTP_CACHE.keys(),
                    key=lambda k: float(_HTTP_CACHE[k].get("fetched_at") or 0.0),
                    reverse=True,
                )[:500]
                payload = {k: _HTTP_CACHE[k] for k in sorted_keys}
            else:
                payload = dict(_HTTP_CACHE)
        tmp = CACHE_PATH.with_name(f".{CACHE_PATH.name}.tmp.{os.getpid()}")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, CACHE_PATH)
        _CACHE_DIRTY = False
    except OSError:
        pass


def get_github_token() -> str:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        return token.strip()
    try:
        res = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=5)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return ""


# ── Score Functions ────────────────────────────────────────

def score_stars(stars: int) -> float:
    if stars >= 50000: return 10.0
    if stars >= 20000: return 9.0
    if stars >= 10000: return 8.0
    if stars >= 5000: return 7.0
    if stars >= 1000: return 5.5
    if stars >= 200: return 4.0
    if stars >= 50: return 2.5
    return 1.5


def score_downloads(weekly: int) -> float:
    if weekly >= 5_000_000: return 10.0
    if weekly >= 1_000_000: return 9.5
    if weekly >= 200_000: return 8.5
    if weekly >= 50_000: return 7.5
    if weekly >= 10_000: return 6.0
    if weekly >= 1_000: return 4.5
    if weekly >= 100: return 2.5
    return 1.5


def score_freshness(last_commit: str) -> float | None:
    if not last_commit:
        return None
    try:
        last = datetime.fromisoformat(last_commit.replace("Z", "+00:00"))
        days = (datetime.now(timezone.utc) - last).days
        if days <= 7: return 10.0
        if days <= 30: return 8.8
        if days <= 90: return 7.2
        if days <= 180: return 5.5
        if days <= 365: return 3.5
        return 1.5
    except Exception:
        return None


def score_community_ratio(stars: int, open_issues: int) -> float | None:
    """Fast Core-API maintenance proxy: open issues relative to community adoption."""
    if stars <= 0:
        return None
    ratio = open_issues / max(stars, 1)
    if ratio <= 0.005: return 10.0
    if ratio <= 0.015: return 8.5
    if ratio <= 0.04: return 7.0
    if ratio <= 0.10: return 5.0
    return 3.0


def score_contributors(count: int) -> float:
    if count >= 100: return 10.0
    if count >= 30: return 8.5
    if count >= 10: return 7.0
    if count >= 3: return 5.0
    return 3.0


def score_language_quality(lang: str, topics: list, has_types: bool = False) -> float:
    lang_lower = (lang or "").lower()
    if lang_lower == "typescript" or has_types:
        return 10.0
    if "typescript" in [t.lower() for t in (topics or [])]:
        return 8.5
    if lang_lower in ("python", "rust", "go", "shell", "markdown"):
        return 8.0
    return 6.0


def score_license(license_name: str) -> float:
    permissive = {"mit", "apache-2.0", "bsd-2-clause", "bsd-3-clause", "isc", "0bsd", "unlicense", "mpl-2.0"}
    copyleft = {"gpl-2.0", "gpl-3.0", "lgpl-2.1", "lgpl-3.0", "agpl-3.0"}
    if not license_name:
        return 4.0
    ln = license_name.lower().strip()
    if ln in permissive or "mit" in ln or "apache" in ln or "bsd" in ln:
        return 10.0
    if ln in copyleft or "gpl" in ln:
        return 6.0
    return 4.0


def score_release_freq(releases_per_year: float) -> float:
    if releases_per_year >= 15: return 10.0
    if releases_per_year >= 8: return 8.5
    if releases_per_year >= 3: return 7.0
    if releases_per_year >= 1: return 5.0
    return 3.0


def calc_auto_score(metrics: dict) -> tuple[float | None, dict]:
    base_weights = {
        "stars": 0.22,
        "downloads": 0.14,
        "freshness": 0.22,
        "issues_health": 0.12,
        "contributors": 0.12,
        "typescript": 0.06,
        "license": 0.05,
        "release_frequency": 0.07,
    }

    breakdown = {}
    if "stars" in metrics:
        breakdown["stars"] = score_stars(metrics["stars"])
    if metrics.get("npm_weekly_downloads"):
        breakdown["downloads"] = score_downloads(metrics["npm_weekly_downloads"])
    fresh = score_freshness(metrics.get("last_commit", ""))
    if fresh is not None:
        breakdown["freshness"] = fresh
    if "stars" in metrics and "open_issues" in metrics:
        ih = score_community_ratio(metrics["stars"], metrics["open_issues"])
        if ih is not None:
            breakdown["issues_health"] = ih
    if metrics.get("contributors", 0) > 0:
        breakdown["contributors"] = score_contributors(metrics["contributors"])
    if metrics.get("language") or metrics.get("topics") or metrics.get("npm_has_types"):
        breakdown["typescript"] = score_language_quality(
            metrics.get("language", ""), metrics.get("topics", []), metrics.get("npm_has_types", False)
        )
    if metrics.get("license"):
        breakdown["license"] = score_license(metrics["license"])
    if "releases_per_year" in metrics:
        breakdown["release_frequency"] = score_release_freq(metrics["releases_per_year"])

    if not breakdown:
        return None, {}

    total_w = sum(base_weights[k] for k in breakdown)
    score = sum(breakdown[k] * base_weights[k] for k in breakdown) / total_w
    if metrics.get("archived"):
        score = max(1.0, score - 2.5)
    if str(metrics.get("highest_cve_severity") or "").lower() == "critical":
        score = max(1.0, score - 1.0)
    return round(score, 1), breakdown


def update_star_history(resource: dict, stars: int, today_str: str) -> tuple[list[dict], int | None, str]:
    """Maintain rolling star snapshots (max 26) and compute weekly star velocity + momentum."""
    hist = list(resource.get("star_history") or [])
    cleaned: list[dict] = []
    for item in hist:
        if isinstance(item, dict) and item.get("date") and isinstance(item.get("stars"), (int, float)):
            cleaned.append({"date": str(item["date"])[:10], "stars": int(item["stars"])})
    if cleaned and cleaned[-1]["date"] == today_str:
        cleaned[-1]["stars"] = int(stars)
    else:
        cleaned.append({"date": today_str, "stars": int(stars)})
    cleaned = cleaned[-26:]

    velocity_weekly: int | None = None
    if len(cleaned) >= 2:
        try:
            d_now = datetime.strptime(cleaned[-1]["date"], "%Y-%m-%d")
            # Compare against snapshot closest to 7-30 days ago (or oldest available)
            ref = cleaned[0]
            for cand in reversed(cleaned[:-1]):
                d_c = datetime.strptime(cand["date"], "%Y-%m-%d")
                if (d_now - d_c).days >= 1:
                    ref = cand
                    if (d_now - d_c).days >= 7:
                        break
            d_ref = datetime.strptime(ref["date"], "%Y-%m-%d")
            days = max(1, (d_now - d_ref).days)
            delta = int(cleaned[-1]["stars"]) - int(ref["stars"])
            velocity_weekly = int(round((delta / days) * 7.0))
        except ValueError:
            velocity_weekly = None

    if resource.get("auto_metrics", {}).get("data", {}).get("archived"):
        momentum = "archived"
    elif velocity_weekly is None:
        momentum = "baseline"
    elif velocity_weekly >= 50:
        momentum = "rising"
    elif velocity_weekly > 0:
        momentum = "steady"
    else:
        momentum = "cooling"
    return cleaned, velocity_weekly, momentum


# ── HTTP Fetchers ──────────────────────────────────────────

_HTTP_TLS_LOCAL = __import__("threading").local()
_SHARED_SSL_CTX = __import__("ssl").create_default_context()


def _get_pooled_conn(scheme: str, host: str, port: int | None, timeout: int):
    import http.client
    pool: dict[tuple[str, str, int | None], Any] = getattr(_HTTP_TLS_LOCAL, "conns", None)
    if pool is None:
        pool = {}
        _HTTP_TLS_LOCAL.conns = pool
    key = (scheme, host, port)
    conn = pool.get(key)
    if conn is not None:
        return conn, pool, key
    if scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=_SHARED_SSL_CTX)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    pool[key] = conn
    return conn, pool, key


def fetch_json_with_headers(url: str, token: str = "", timeout: int = 10):
    global _CACHE_DIRTY
    is_github = "api.github.com" in url
    cached_entry = None
    if _USE_CACHE and is_github:
        with _CACHE_LOCK:
            cached_entry = _HTTP_CACHE.get(url)

    headers = {
        "User-Agent": "SoftwareFactory-Enricher/4.0",
        "Connection": "keep-alive",
    }
    if is_github:
        headers["Accept"] = "application/vnd.github+json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if cached_entry and cached_entry.get("etag"):
            headers["If-None-Match"] = str(cached_entry["etag"])

    cur_url = url
    for _hop in range(3):
        parsed = urllib.parse.urlsplit(cur_url)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        redirected = False
        for attempt in range(2):
            conn = None
            pool = None
            key = None
            try:
                conn, pool, key = _get_pooled_conn(parsed.scheme or "https", parsed.hostname or "", parsed.port, timeout)
                conn.request("GET", path, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                hdrs = {k.lower(): v for k, v in resp.getheaders()}
                if is_github and hdrs.get("x-ratelimit-remaining", "").isdigit():
                    with _CACHE_LOCK:
                        _ENRICH_STATS["rate_limit_remaining"] = int(hdrs["x-ratelimit-remaining"])
                if resp.status in (301, 302, 307, 308) and hdrs.get("location"):
                    cur_url = urllib.parse.urljoin(cur_url, hdrs["location"])
                    headers.pop("If-None-Match", None)
                    redirected = True
                    break
                if resp.status == 304 and cached_entry is not None:
                    with _CACHE_LOCK:
                        _ENRICH_STATS["not_modified_304"] += 1
                    return cached_entry.get("data"), dict(cached_entry.get("headers") or {})
                if resp.status >= 400:
                    if resp.status in (401, 403, 429):
                        print(f"  ⚠️  HTTP {resp.status} fetching {cur_url}", file=sys.stderr)
                        if cached_entry is not None:
                            with _CACHE_LOCK:
                                _ENRICH_STATS["stale_fallbacks"] += 1
                            return cached_entry.get("data"), dict(cached_entry.get("headers") or {})
                    return None, {}
                data = json.loads(raw)
                with _CACHE_LOCK:
                    _ENRICH_STATS["network_200"] += 1
                    if _USE_CACHE and is_github:
                        keep_hdrs = {}
                        if "link" in hdrs:
                            keep_hdrs["link"] = hdrs["link"]
                        _HTTP_CACHE[url] = {
                            "etag": hdrs.get("etag", ""),
                            "fetched_at": time.time(),
                            "data": data,
                            "headers": keep_hdrs,
                        }
                        _CACHE_DIRTY = True
                return data, hdrs
            except Exception:
                if pool is not None and key is not None:
                    old = pool.pop(key, None)
                    if old is not None:
                        try:
                            old.close()
                        except Exception:
                            pass
                if attempt == 1:
                    if cached_entry is not None:
                        with _CACHE_LOCK:
                            _ENRICH_STATS["stale_fallbacks"] += 1
                        return cached_entry.get("data"), dict(cached_entry.get("headers") or {})
                    return None, {}
        if not redirected:
            break
    return None, {}


def extract_github_owner_repo(url: str) -> tuple[str | None, str | None]:
    if not url or "github.com" not in url:
        return None, None
    cleaned = url.replace("git+", "").replace("git://", "https://").rstrip("/")
    m = re.search(r"github\.com[:/]([^/\s]+)/([^/\s#?]+)", cleaned)
    if m:
        owner, repo = m.group(1), m.group(2)
        if repo.endswith(".git"):
            repo = repo[:-4]
        return owner, repo
    return None, None


def extract_npm_package(url: str) -> str | None:
    if not url or "npmjs.com/package/" not in url:
        return None
    m = re.search(r"npmjs\.com/package/((?:@[^/\s#?]+/)?[^/\s#?]+)", url)
    return urllib.parse.unquote(m.group(1)) if m else None


def extract_pypi_package(url: str) -> str | None:
    if not url or "pypi.org/project/" not in url:
        return None
    m = re.search(r"pypi\.org/project/([^/\s#?]+)", url)
    return urllib.parse.unquote(m.group(1)) if m else None


def infer_resource_type(name: str, description: str, topics: list[str], url: str = "") -> str:
    topic_set = {str(t).lower().strip() for t in (topics or [])}
    blob = f"{name} {description} {' '.join(topic_set)} {url}".lower()

    skill_topics = {
        "agent-skill", "agent-skills", "claude-skill", "claude-skills",
        "claude-code", "mcp", "mcp-server", "model-context-protocol",
        "cursor-rules", "codex", "agent-plugin",
    }
    if topic_set & skill_topics or re.search(r"\b(agent[- ]skills?|mcp[- ]server|claude[- ]code|cursor[- ]rules)\b", blob):
        return "agent-skill"
    if any(k in topic_set for k in ("template", "boilerplate", "starter", "scaffold")) or re.search(r"\b(boilerplate|starter[- ]template|project[- ]template)\b", blob):
        return "template"
    if "awesome-" in name.lower() or "awesome-" in url.lower() or (topic_set & {"awesome", "awesome-list", "roadmap", "cheatsheet", "curated-list"}):
        return "reference"
    if (topic_set & {"framework", "meta-framework", "sdk", "orchestration", "control-plane"}) or re.search(r"\b(framework|control plane|orchestrat(or|ion)|sdk)\b", blob):
        return "framework"
    if topic_set & {"saas", "baas", "cloud-service", "managed-service"}:
        return "service"
    return "tool"


def fetch_github_metrics(owner: str, repo: str, token: str = "") -> dict:
    """Fast Core-API-only GitHub fetcher (3 lightweight calls per repo, 5,000 req/hr)."""
    base = f"https://api.github.com/repos/{owner}/{repo}"
    metrics = {}

    data, _ = fetch_json_with_headers(base, token=token)
    if not isinstance(data, dict) or "stargazers_count" not in data:
        return metrics

    metrics["repo_name"] = data.get("name") or repo
    metrics["owner"] = (data.get("owner") or {}).get("login") or owner
    metrics["stars"] = data.get("stargazers_count", 0)
    metrics["forks"] = data.get("forks_count", 0)
    metrics["open_issues"] = data.get("open_issues_count", 0)
    metrics["language"] = data.get("language") or ""
    metrics["topics"] = data.get("topics") or []
    metrics["license"] = data.get("license", {}).get("spdx_id", "") if data.get("license") else ""
    metrics["created_at"] = data.get("created_at", "")
    metrics["last_commit"] = data.get("pushed_at", "")
    metrics["description"] = data.get("description") or ""
    metrics["archived"] = bool(data.get("archived", False))
    metrics["size_kb"] = data.get("size", 0)
    metrics["default_branch"] = str(data.get("default_branch") or "main")

    # Contributors count via Link header
    contribs, hdrs = fetch_json_with_headers(f"{base}/contributors?per_page=1&anon=true", token=token)
    link = hdrs.get("link", "")
    m_last = re.search(r'[?&]page=(\d+)>;\s*rel="last"', link)
    if m_last:
        metrics["contributors"] = int(m_last.group(1))
    elif isinstance(contribs, list):
        metrics["contributors"] = len(contribs)

    # Releases/year (recent 20 releases) + latest release metadata
    releases, _ = fetch_json_with_headers(f"{base}/releases?per_page=20", token=token)
    if isinstance(releases, list):
        metrics["total_releases"] = len(releases)
        now = datetime.now(timezone.utc)
        recent_year = 0
        latest_stable = None
        for rel in releases:
            if not rel.get("draft") and latest_stable is None and not rel.get("prerelease"):
                latest_stable = rel
            pub = rel.get("published_at") or rel.get("created_at") or ""
            try:
                dt = datetime.fromisoformat(pub.replace("Z", "+00:00"))
                if (now - dt).days <= 365:
                    recent_year += 1
            except Exception:
                pass
        if latest_stable is None and releases:
            latest_stable = releases[0]
        metrics["releases_per_year"] = recent_year
        if isinstance(latest_stable, dict):
            metrics["latest_release_tag"] = str(latest_stable.get("tag_name") or "").strip()
            metrics["latest_release_date"] = str(
                latest_stable.get("published_at") or latest_stable.get("created_at") or ""
            )[:10]
            metrics["latest_release_url"] = str(latest_stable.get("html_url") or "")
            body_txt = " ".join(str(latest_stable.get("body") or "").split())[:220]
            if body_txt:
                metrics["latest_release_notes"] = body_txt

    # Active committers & commit pulse over last 90 days (bus factor & true liveness!)
    since_90d = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
    commits_90d, _ = fetch_json_with_headers(f"{base}/commits?since={since_90d}&per_page=30", token=token)
    if isinstance(commits_90d, list):
        metrics["recent_commits_90d"] = len(commits_90d)
        authors: set[str] = set()
        for c in commits_90d:
            if not isinstance(c, dict):
                continue
            au = (c.get("author") or {}).get("login") if isinstance(c.get("author"), dict) else None
            if not au:
                au = ((c.get("commit") or {}).get("author") or {}).get("email")
            if au:
                authors.add(str(au).lower())
        metrics["active_committers_90d"] = len(authors)

    # Public GitHub Security Advisories (structured GHSA/CVE metadata for version-range matching)
    if token:
        advisories, _ = fetch_json_with_headers(f"{base}/security-advisories?per_page=10", token=token)
        if isinstance(advisories, list):
            normalized = normalize_github_advisories(advisories, limit=10)
            metrics["security_advisories"] = normalized
            metrics["repo_advisories_count"] = len(normalized)

    return metrics


def _load_factory_projects_catalog() -> list[dict[str, Any]]:
    """Load current SoftwareFactory projects from projects-registry.json for automatic apply-fit matching."""
    pr_path = SF_ROOT / "dashboard" / "data" / "projects-registry.json"
    if not pr_path.is_file():
        return []
    try:
        raw = json.loads(pr_path.read_text(encoding="utf-8"))
        projs = raw.get("projects", raw) if isinstance(raw, dict) else raw
        if not isinstance(projs, list):
            return []
        out = []
        for p in projs:
            if not isinstance(p, dict) or not p.get("name"):
                continue
            if p.get("status") == "archived":
                continue
            out.append({
                "name": str(p["name"]),
                "status": str(p.get("status") or "paused"),
                "category": str(p.get("category") or ""),
                "tech": [str(t).lower() for t in (p.get("tech") or p.get("stack") or []) if str(t).strip()],
                "description": str(p.get("description") or ""),
            })
        return out
    except (OSError, json.JSONDecodeError):
        return []


_DOMAIN_FIT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "chrome-extension": ("chrome-extension", "browser-extension", "plasmo", "manifest v3", "content script", "userscript", "greasemonkey"),
    "translation": ("translate", "translator", "dictionary", "wordnet", "ecdict", "subtitle", "bilingual", "i18n", "vocabulary"),
    "browser-cdp": ("playwright", "puppeteer", "cdp", "stealth browser", "cloudflare bypass", "headless chrome", "anti-bot", "browser automation", "web scraping", "har capture"),
    "visual-ui": ("visual regression", "screenshot diff", "dom snapshot", "shadcn", "dashboard ui", "design system", "lightweight-charts", "trading chart"),
    "ai-agent": ("agent-skill", "agent-skills", "claude-code", "codex", "mcp server", "mcp", "control plane", "orchestration", "multi-agent", "skill.md", "ai app builder", "coding agent"),
    "media-video": ("youtube", "tiktok", "douyin", "video", "audio", "voice isolator", "denoiser", "film", "ffmpeg", "speech", "speaking", "onnx"),
    "mobile-app": ("app store", "google play", "ios", "android", "expo", "react native", "mobile app"),
    "telegram-bot": ("telegram", "mtproto", "zalo", "telegram-bot", "social media"),
    "exam-learning": ("ielts", "exam", "quiz", "flashcard", "speaking", "language learning"),
}


def _has_word(blob: str, kw: str) -> bool:
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", blob))


def _strip_md_noise(line: str) -> str:
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", line)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip(" -*•\t")
    return s


def synthesize_deep_summary(
    *,
    resource: dict[str, Any],
    repo_metrics: dict[str, Any],
    readme_text: str = "",
    tree_paths: list[str] | None = None,
    pkg_json: dict[str, Any] | None = None,
    pyproject_text: str = "",
    projects_catalog: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Extract readable README + code-structure summary and current/future SoftwareFactory apply hints."""
    paths = [str(p) for p in (tree_paths or [])]
    pkg = pkg_json if isinstance(pkg_json, dict) else {}
    readme = str(readme_text or "")[:24000]
    desc = str(repo_metrics.get("description") or resource.get("description") or "").strip()
    topics = [str(t).lower() for t in (repo_metrics.get("topics") or resource.get("tags") or []) if str(t).strip()]
    lang = str(repo_metrics.get("language") or resource.get("language") or "").strip()

    # 1) Clean TL;DR from README intro paragraphs (filtering HTML/badges/TOC)
    intro_paras: list[str] = []
    in_code_block = False
    for raw_ln in readme.splitlines()[:140]:
        st = raw_ln.strip()
        if st.startswith("```"):
            in_code_block = not in_code_block
            continue
        if in_code_block or not st:
            continue
        if st.startswith(("#", "|", ">", "---", "===", "![", "[![", "<img", "<p align", "<div", "</", "<!--")):
            continue
        if st.startswith(("-", "*", "•")) and len(intro_paras) >= 1:
            continue
        clean = _strip_md_noise(st)
        cl = clean.lower()
        if (
            len(clean) >= 35
            and not cl.startswith(("license", "table of contents", "english |", "中文", "sign up for"))
            and not any(ad in cl for ad in ("sponsor", "waitlist", "discord.gg", "apimart", "低价", "api 平台", "中文用户请看"))
        ):
            intro_paras.append(clean)
            if len(intro_paras) >= 2:
                break
    tldr = " ".join(intro_paras)[:320] if intro_paras else (desc[:320] or f"GitHub resource ({resource.get('name', resource.get('id'))})")
    if desc and desc.lower() not in tldr.lower() and len(desc) + len(tldr) < 340:
        tldr = f"{desc}. {tldr}" if not desc.endswith(".") else f"{desc} {tldr}"

    # 2) Extract concrete capabilities from README feature bullets & headings
    capabilities: list[str] = []
    seen_cap: set[str] = set()
    in_code_block = False
    for raw_ln in readme.splitlines()[:260]:
        st = raw_ln.strip()
        if st.startswith("```"):
            in_code_block = not in_code_block
            continue
        if in_code_block:
            continue
        if re.match(r"^[-*•]\s+", st):
            clean = _strip_md_noise(st)
            if 18 <= len(clean) <= 160 and "http" not in clean.lower():
                k = clean[:32].lower()
                if k not in seen_cap:
                    seen_cap.add(k)
                    capabilities.append(clean)
                    if len(capabilities) >= 5:
                        break
    if len(capabilities) < 3:
        for raw_ln in readme.splitlines()[:260]:
            st = raw_ln.strip()
            if re.match(r"^##\s+", st):
                h = _strip_md_noise(st.lstrip("# "))
                if h and h.lower() not in {"installation", "install", "usage", "license", "contributing", "acknowledgments", "table of contents", "quickstart", "getting started", "faq"}:
                    k = h[:32].lower()
                    if k not in seen_cap:
                        seen_cap.add(k)
                        capabilities.append(h)
                        if len(capabilities) >= 5:
                            break

    # 3) Inspect real code footprint from Git tree & manifests
    ignore_top = {".github", ".vscode", "docs", "doc", "examples", "assets", "public", "test", "tests", "__tests__"}
    dir_counts: dict[str, int] = {}
    for p in paths:
        if "/" in p:
            top = p.split("/", 1)[0]
            if not top.startswith(".") and top.lower() not in ignore_top:
                dir_counts[top] = dir_counts.get(top, 0) + 1
    main_dirs = [f"{d}/ ({c})" for d, c in sorted(dir_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:6]]

    entry_re = re.compile(
        r"(^|/)(cli|main|index|server|app|orchestrator|runtime|plugin|mcp[^/]*)\.(py|ts|tsx|js|mjs|go|rs)$|(^|/)SKILL\.md$",
        re.IGNORECASE,
    )
    entrypoints = [p for p in paths if entry_re.search(p)][:6]
    lower_paths = [p.lower() for p in paths]
    has_skill_md = any(p == "skill.md" or p.endswith("/skill.md") for p in lower_paths)
    has_mcp = any("mcp" in p for p in lower_paths) or any("mcp" in t for t in topics)
    has_cli = bool(pkg.get("bin")) or "[project.scripts]" in pyproject_text or any(p.startswith(("cli/", "bin/", "cmd/")) for p in lower_paths)
    has_ui = any(p.endswith((".tsx", ".vue", ".svelte")) or "dashboard" in p or "components/" in p for p in lower_paths)
    has_api = any("routes/" in p or "api/" in p or "server." in p or "migrations/" in p for p in lower_paths)

    code_footprint = {
        "files_count": len(paths),
        "main_dirs": main_dirs,
        "entrypoints": entrypoints,
        "has_cli": has_cli,
        "has_mcp": has_mcp,
        "has_skill_md": has_skill_md,
        "has_api": has_api,
        "has_ui": has_ui,
    }

    # 4) Extract quick-start / install command from README code blocks or manifests
    quick_cmd = ""
    cmd_re = re.compile(
        r"^(?:npx|pnpm(?:\s+add|\s+install|\s+dlx)?|npm\s+(?:i|install)|uv\s+(?:add|pip\s+install|tool\s+install)|"
        r"pip\s+install|brew\s+install|git\s+clone|docker\s+compose|claude\s+plugin)\s+.+",
        re.IGNORECASE,
    )
    in_cb = False
    for raw_ln in readme.splitlines()[:280]:
        st = raw_ln.strip()
        if st.startswith("```"):
            in_cb = not in_cb
            continue
        if in_cb:
            cleaned_cmd = st.lstrip("$ ").strip()
            if cmd_re.match(cleaned_cmd) and len(cleaned_cmd) <= 140:
                quick_cmd = cleaned_cmd
                break
    if not quick_cmd:
        quick_cmd = str(resource.get("install_method") or (f"git clone {resource.get('url')}" if resource.get("url") else ""))

    # 5) Determine best apply mode & concise actionable steps
    rtype = str(resource.get("type") or "tool")
    if rtype == "agent-skill" or has_skill_md:
        apply_mode = "agent_skill_plugin"
        steps = [
            "Audit SKILL.md bằng Zero-Trust Gate (chống prompt/Unicode injection)",
            "Cài hoặc symlink vào plugin AI Agent trên WD_BLACK và chọn slice phù hợp",
            "Thử nghiệm trên 1 task chuẩn trong dự án rồi theo dõi chất lượng output",
        ]
    elif rtype in ("blueprint", "reference") or (len(paths) >= 120 and (has_ui or has_api)):
        apply_mode = "pattern_blueprint"
        steps = [
            "Đọc thẻ Blueprint / bản đồ thư mục trọng yếu để chọn đúng cơ chế cần học",
            "Áp dụng clean-room vào nhánh/feature mục tiêu của dự án (không copy nguyên repo)",
            "Giữ nguyên chuẩn WD_BLACK & viết test xác minh tương đương hành vi",
        ]
    elif has_cli or has_mcp or pkg.get("name"):
        apply_mode = "hybrid_tool_and_pattern" if len(paths) >= 80 else "direct_cli_or_pkg"
        steps = [
            "Chạy Zero-Trust Safety Audit + Sandbox Arena trước khi tích hợp",
            f"Cài trên WD_BLACK ({quick_cmd[:90] or 'wrapper trong /Volumes/WD_BLACK/System/Tools'})",
            "Gọi qua CLI/MCP/wrapper trong dự án mục tiêu và đo lại hiệu năng thực tế",
        ]
    else:
        apply_mode = "pattern_blueprint"
        steps = [
            "Nghiên cứu entrypoints chính & cơ chế cốt lõi từ repo",
            "Mở cổng Planning Chat để thiết kế tích hợp gọn vào dự án mục tiêu",
        ]

    # 6) Match against CURRENT SoftwareFactory projects + infer FUTURE use cases (word-boundary accurate!)
    full_blob = " ".join([
        str(resource.get("name") or ""),
        desc,
        tldr,
        " ".join(topics),
        " ".join(capabilities),
        " ".join(paths[:120]),
        lang,
    ]).lower()

    matched_domains: list[str] = []
    for dom, kws in _DOMAIN_FIT_KEYWORDS.items():
        if sum(1 for kw in kws if _has_word(full_blob, kw)) >= 1:
            matched_domains.append(dom)

    projs = projects_catalog if projects_catalog is not None else _load_factory_projects_catalog()
    applicable_projects: list[dict[str, Any]] = []
    already_used = set((resource.get("auto_experience") or {}).get("projects_list") or [])

    for p in projs:
        p_blob = f"{p['name']} {p['category']} {' '.join(p['tech'])} {p['description']}".lower()
        reasons: list[str] = []
        score = 0
        for dom in matched_domains:
            dom_kws = _DOMAIN_FIT_KEYWORDS[dom]
            if (
                any(_has_word(p_blob, kw) for kw in dom_kws)
                or (dom == "ai-agent" and p["category"] == "ai")
                or (dom == "media-video" and any(k in p_blob for k in ("video", "speak", "audio", "content")))
                or (dom == "mobile-app" and any(k in p_blob for k in ("expo", "mobile", "ios", "android")))
                or (dom == "translation" and any(k in p_blob for k in ("dict", "language", "ielts", "speak")))
            ):
                score += 3
                reasons.append(dom)
        if p["status"] == "active" and score > 0:
            score += 2
        if p["name"] in already_used:
            score += 1
            reasons.append("đang dùng")
        if score >= 3:
            applicable_projects.append({
                "project": p["name"],
                "status": p["status"],
                "score": score,
                "reason": f"Khớp {', '.join(dict.fromkeys(reasons))[:80]}",
            })

    # Always check fit with SoftwareFactory Control Plane itself for agent/orchestration/QA/dev tools
    if any(d in matched_domains for d in ("ai-agent", "browser-cdp", "visual-ui")) or has_skill_md or has_mcp:
        applicable_projects.append({
            "project": "factory",
            "status": "active",
            "score": 6 if ("ai-agent" in matched_domains or has_skill_md or has_mcp) else 4,
            "reason": "Áp dụng trực tiếp cho SoftwareFactory Control Plane & AI Agents",
        })

    applicable_projects.sort(key=lambda x: (-x["score"], 0 if x["status"] == "active" else 1, x["project"]))

    future_use_cases: list[str] = []
    domain_labels = {
        "chrome-extension": "Chrome Extension / Userscript",
        "translation": "Dịch thuật / Từ điển / Phụ đề đa ngôn ngữ",
        "browser-cdp": "Browser Automation / Anti-bot CDP / Web Capture",
        "visual-ui": "Dashboard UI / Visual Diff / Design System",
        "ai-agent": "AI Agent Orchestration / Skills / MCP Control Plane",
        "media-video": "Media / Video / Audio / Voice AI",
        "mobile-app": "iOS / Android / Expo Mobile App",
        "telegram-bot": "Telegram / Social Automation Bot",
        "exam-learning": "EdTech / Luyện thi / Học tập tương tác",
    }
    for d in matched_domains:
        if d in domain_labels:
            future_use_cases.append(domain_labels[d])
    for t in topics[:4]:
        if len(t) >= 3 and t not in ("tool", "github-ref", "auto-discovered", "installed") and len(future_use_cases) < 6:
            if not any(t in uc.lower() for uc in future_use_cases):
                future_use_cases.append(t)

    return {
        "tldr": tldr,
        "key_capabilities": capabilities[:5],
        "code_footprint": code_footprint,
        "how_to_apply": {
            "mode": apply_mode,
            "quick_start_cmd": quick_cmd[:180],
            "steps": steps,
        },
        "applicable_projects": applicable_projects[:4],
        "future_use_cases": future_use_cases[:6],
        "analyzed_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }


def fetch_github_deep_context(owner: str, repo: str, default_branch: str = "main", token: str = "") -> tuple[str, list[str], dict[str, Any], str]:
    """Fetch README.md + recursive Git Tree + package.json/pyproject.toml via ETag-cached GitHub API (0-disk!)."""
    base = f"https://api.github.com/repos/{owner}/{repo}"
    readme_text = ""
    tree_paths: list[str] = []
    pkg_json: dict[str, Any] = {}
    pyproject_text = ""

    # 1) README via official /readme endpoint (handles README.md / readme.rst / etc.)
    rd_resp, _ = fetch_json_with_headers(f"{base}/readme", token=token)
    if isinstance(rd_resp, dict) and rd_resp.get("content"):
        try:
            readme_text = base64.b64decode(str(rd_resp["content"]), validate=False).decode("utf-8", errors="replace")[:32768]
        except Exception:
            readme_text = ""

    # 2) Recursive Git Tree (top 1500 file paths, zero clone!)
    tr_resp, _ = fetch_json_with_headers(
        f"{base}/git/trees/{urllib.parse.quote(default_branch or 'main')}?recursive=1",
        token=token,
    )
    if isinstance(tr_resp, dict) and isinstance(tr_resp.get("tree"), list):
        tree_paths = [
            str(n.get("path") or "")
            for n in tr_resp["tree"]
            if isinstance(n, dict) and n.get("type") == "blob" and n.get("path")
        ][:1500]

    # 3) Root package.json / pyproject.toml if present in tree
    lower_set = {p.lower(): p for p in tree_paths}
    if "package.json" in lower_set:
        pk_resp, _ = fetch_json_with_headers(f"{base}/contents/{urllib.parse.quote(lower_set['package.json'])}", token=token)
        if isinstance(pk_resp, dict) and pk_resp.get("content"):
            try:
                raw = base64.b64decode(str(pk_resp["content"]), validate=False).decode("utf-8", errors="replace")
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    pkg_json = parsed
            except Exception:
                pass
    if "pyproject.toml" in lower_set:
        py_resp, _ = fetch_json_with_headers(f"{base}/contents/{urllib.parse.quote(lower_set['pyproject.toml'])}", token=token)
        if isinstance(py_resp, dict) and py_resp.get("content"):
            try:
                pyproject_text = base64.b64decode(str(py_resp["content"]), validate=False).decode("utf-8", errors="replace")[:16384]
            except Exception:
                pass

    return readme_text, tree_paths, pkg_json, pyproject_text


def probe_github_package_ref(owner: str, repo: str, token: str = "") -> dict[str, Any]:
    """Auto-detect npm/PyPI package name from GitHub root package.json or pyproject.toml (cached via ETag)."""
    ref: dict[str, Any] = {"npm": "", "pypi": "", "probed": True}
    base = f"https://api.github.com/repos/{owner}/{repo}/contents"
    pkg_resp, _ = fetch_json_with_headers(f"{base}/package.json", token=token)
    if isinstance(pkg_resp, dict) and pkg_resp.get("content"):
        try:
            raw = base64.b64decode(str(pkg_resp["content"]), validate=False).decode("utf-8", errors="replace")
            pkg = json.loads(raw)
            if isinstance(pkg, dict) and pkg.get("name") and not pkg.get("private"):
                ref["npm"] = str(pkg["name"]).strip()
        except Exception:
            pass
    py_resp, _ = fetch_json_with_headers(f"{base}/pyproject.toml", token=token)
    if isinstance(py_resp, dict) and py_resp.get("content"):
        try:
            raw = base64.b64decode(str(py_resp["content"]), validate=False).decode("utf-8", errors="replace")
            m = re.search(r'(?m)^\s*name\s*=\s*["\']([A-Za-z0-9_.-]+)["\']', raw)
            if m:
                ref["pypi"] = m.group(1).strip()
        except Exception:
            pass
    return ref


def fetch_npm_metrics(package_name: str) -> dict:
    metrics = {}
    encoded = urllib.parse.quote(package_name, safe="@/")
    dl, _ = fetch_json_with_headers(f"https://api.npmjs.org/downloads/point/last-week/{encoded}")
    if isinstance(dl, dict) and "downloads" in dl:
        metrics["npm_weekly_downloads"] = dl["downloads"]
    meta, _ = fetch_json_with_headers(f"https://registry.npmjs.org/{encoded}/latest")
    if isinstance(meta, dict) and "version" in meta:
        metrics["npm_latest_version"] = meta["version"]
        if meta.get("types") or meta.get("typings"):
            metrics["npm_has_types"] = True
    return metrics


def fetch_pypi_metrics(package_name: str) -> dict:
    metrics = {}
    data, _ = fetch_json_with_headers(f"https://pypi.org/pypi/{urllib.parse.quote(package_name)}/json")
    if isinstance(data, dict) and "info" in data:
        info = data["info"]
        metrics["pypi_latest_version"] = info.get("version", "")
        if info.get("summary"):
            metrics["pypi_description"] = info["summary"]
    return metrics


NPM_MAP = {
    "plasmo-framework": "plasmo",
    "hono-framework": "hono",
    "turborepo": "turbo",
    "vitest": "vitest",
    "playwright": "@playwright/test",
    "tailwindcss": "tailwindcss",
    "expo": "expo",
    "wrangler": "wrangler",
    "biomejs": "@biomejs/biome",
    "supabase": "@supabase/supabase-js",
    "nextjs": "next",
}

PYPI_MAP = {
    "cloakbrowser": "cloakbrowser",
    "patchright": "patchright",
    "fastapi": "fastapi",
}


def enrich_one(resource: dict, token: str = "", dry_run: bool = False) -> tuple[str, bool, str]:
    rid = resource["id"]
    url = resource.get("url", "")
    metrics = {}
    prev_data = (resource.get("auto_metrics") or {}).get("data") or {}
    prev_license = str(prev_data.get("license") or "").strip()

    owner, repo = extract_github_owner_repo(url)
    if owner and repo:
        metrics.update(fetch_github_metrics(owner, repo, token=token))

    pkg_ref = resource.get("package_ref") if isinstance(resource.get("package_ref"), dict) else {}
    npm_pkg = pkg_ref.get("npm") or NPM_MAP.get(rid) or extract_npm_package(url)
    pypi_pkg = pkg_ref.get("pypi") or PYPI_MAP.get(rid) or extract_pypi_package(url)

    # Auto-detect npm/PyPI package name once for unmapped GitHub tools/frameworks/services
    pkg_json_deep: dict[str, Any] = {}
    pyproject_deep = ""
    deep_summary = None
    if owner and repo and resource.get("leverage_tier") != "baseline":
        try:
            readme_txt, tree_paths, pkg_json_deep, pyproject_deep = fetch_github_deep_context(
                owner,
                repo,
                default_branch=str(metrics.get("default_branch") or "main"),
                token=token,
            )
            deep_summary = synthesize_deep_summary(
                resource=resource,
                repo_metrics=metrics,
                readme_text=readme_txt,
                tree_paths=tree_paths,
                pkg_json=pkg_json_deep,
                pyproject_text=pyproject_deep,
            )
            if not npm_pkg and pkg_json_deep.get("name") and not pkg_json_deep.get("private"):
                npm_pkg = str(pkg_json_deep["name"]).strip()
            if not pypi_pkg and pyproject_deep:
                m_py = re.search(r'(?m)^\s*name\s*=\s*["\']([A-Za-z0-9_.-]+)["\']', pyproject_deep)
                if m_py:
                    pypi_pkg = m_py.group(1).strip()
            if not dry_run and not pkg_ref.get("probed"):
                resource["package_ref"] = {"npm": npm_pkg or "", "pypi": pypi_pkg or "", "probed": True}
        except Exception:
            deep_summary = None

    if (
        owner and repo
        and not npm_pkg and not pypi_pkg
        and not pkg_ref.get("probed")
        and resource.get("type") in ("tool", "framework", "service")
    ):
        probed = probe_github_package_ref(owner, repo, token=token)
        if not dry_run:
            resource["package_ref"] = probed
        npm_pkg = probed.get("npm") or ""
        pypi_pkg = probed.get("pypi") or ""

    if npm_pkg:
        metrics.update(fetch_npm_metrics(npm_pkg))
    if pypi_pkg:
        metrics.update(fetch_pypi_metrics(pypi_pkg))

    package_names = [p for p in (npm_pkg, pypi_pkg) if p]
    if package_names:
        metrics["package_names"] = package_names

    # Compare latest version against versions actually used in each project
    ae = resource.get("auto_experience") if isinstance(resource.get("auto_experience"), dict) else {}
    project_versions = ae.get("project_versions") if isinstance(ae.get("project_versions"), dict) else {}
    used_versions = list(ae.get("versions_used") or [])
    latest_ver = (
        metrics.get("npm_latest_version")
        or metrics.get("pypi_latest_version")
        or metrics.get("latest_release_tag")
        or ""
    )
    if latest_ver:
        metrics["version_drift"] = compute_version_drift(
            used_versions, str(latest_ver), project_versions=project_versions
        )
        metrics["project_drifts"] = compute_project_drifts(project_versions, str(latest_ver))
    else:
        metrics["version_drift"] = "unknown"
        metrics["project_drifts"] = []

    # Filter GHSA security advisories against locally installed project versions (no false alarms on patched/unused repos)
    if "security_advisories" in metrics:
        adv_eval = evaluate_advisories(
            metrics["security_advisories"],
            package_names=package_names,
            project_versions=project_versions,
            used_versions=used_versions,
        )
        metrics["applicable_advisories"] = adv_eval["applicable_advisories"]
        metrics["security_advisories_count"] = adv_eval["security_advisories_count"]
        metrics["highest_cve_severity"] = adv_eval["highest_cve_severity"]
        metrics["repo_advisories_count"] = adv_eval["repo_advisories_count"]

    # License change detection (e.g., permissive -> proprietary/copyleft)
    cur_license = str(metrics.get("license") or "").strip()
    if prev_license and cur_license and prev_license.lower() != cur_license.lower():
        if prev_license.lower() in _PERMISSIVE_LICENSES and cur_license.lower() not in _PERMISSIVE_LICENSES:
            metrics["license_changed"] = True
            metrics["previous_license"] = prev_license

    rname = str(resource.get("name") or rid)
    auto_score, breakdown = calc_auto_score(metrics)
    if auto_score is None:
        return rid, False, f"  ⚠️  {rname}: no GitHub/npm/PyPI metrics"

    today_str = datetime.now().strftime("%Y-%m-%d")
    star_history = resource.get("star_history") or []
    star_vel_wk = None
    momentum = "baseline"
    if "stars" in metrics:
        star_history, star_vel_wk, momentum = update_star_history(resource, int(metrics["stars"]), today_str)
        if star_vel_wk is not None:
            metrics["star_velocity_weekly"] = star_vel_wk
        metrics["momentum"] = momentum

    parts = []
    if "stars" in metrics:
        vel_txt = f" (+{star_vel_wk}/wk)" if (star_vel_wk is not None and star_vel_wk > 0) else ""
        parts.append(f"⭐ {metrics['stars']:,}{vel_txt}")
    if metrics.get("npm_weekly_downloads"):
        parts.append(f"📥 {metrics['npm_weekly_downloads']:,}/wk")
    if metrics.get("latest_release_tag"):
        parts.append(f"🏷️ {metrics['latest_release_tag']}")
    if metrics.get("last_commit"):
        parts.append(f"📅 {metrics['last_commit'][:10]}")

    if not dry_run:
        resource["auto_metrics"] = {
            "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "data": metrics,
            "auto_score": auto_score,
            "score_breakdown": breakdown,
        }
        if "stars" in metrics:
            resource["stars"] = metrics["stars"]
            resource["star_history"] = star_history
        if metrics.get("owner") and not resource.get("author"):
            resource["author"] = metrics["owner"]
        if (not resource.get("description") or resource["description"].startswith(("Reference GitHub repo", "Auto-discovered"))):
            desc = metrics.get("description") or metrics.get("pypi_description")
            if desc:
                resource["description"] = desc[:200]
        if metrics.get("language") and not resource.get("language"):
            resource["language"] = metrics["language"]
        if not resource.get("tags"):
            topics = [str(t).lower().strip() for t in metrics.get("topics", []) if str(t).strip()][:6]
            if not topics and metrics.get("language"):
                topics = [metrics["language"].lower()]
            if topics:
                resource["tags"] = topics
        if deep_summary is not None:
            resource["deep_summary"] = deep_summary
            if not resource.get("recommended_for") and deep_summary.get("future_use_cases"):
                resource["recommended_for"] = list(deep_summary["future_use_cases"][:6])
        if resource.get("type_source") == "auto":
            resource["type"] = infer_resource_type(
                resource.get("name", ""),
                resource.get("description", ""),
                metrics.get("topics", []) or resource.get("tags", []),
                url,
            )
        resource["last_checked"] = today_str
        resource["combined_score"] = compute_combined_score(resource)

    return rid, True, f"  ✅ {rname:36s} → Auto {auto_score:4.1f}/10  ({', '.join(parts)})"


def main():
    global _USE_CACHE
    parser = argparse.ArgumentParser(description="Fast concurrent GitHub/npm/PyPI enricher with WD_BLACK ETag cache")
    parser.add_argument("--id", help="Enrich only this resource ID")
    parser.add_argument("--all", action="store_true", help="Enrich all resources")
    parser.add_argument("--only-missing", action="store_true", help="Enrich only resources missing auto_score")
    parser.add_argument("--no-cache", action="store_true", help="Bypass WD_BLACK ETag cache")
    parser.add_argument("--dry-run", action="store_true", help="Preview only")
    args = parser.parse_args()

    if args.no_cache:
        _USE_CACHE = False
    load_http_cache()

    if not REGISTRY.exists():
        print("❌ Registry not found:", REGISTRY)
        sys.exit(1)

    token = get_github_token()
    data = json.loads(REGISTRY.read_text())
    resources = data["resources"]
    if args.id:
        targets = [r for r in resources if r["id"] == args.id]
        run_mode = "single"
    elif args.only_missing:
        targets = [
            r for r in resources
            if (r.get("auto_metrics") or {}).get("auto_score") is None and is_enrichable_resource(r)
        ]
        run_mode = "only_missing"
    else:
        targets = [r for r in resources if is_enrichable_resource(r) or r["id"] in NPM_MAP or r["id"] in PYPI_MAP]
        run_mode = "full"

    if args.id and not targets:
        print(f"❌ Resource '{args.id}' not found")
        sys.exit(1)

    print("🏭 Resource Registry Auto-Enrichment v4 (Concurrent + ETag Cache + Drift/CVE)")
    print(f"   GitHub Auth : {'✅ Token active (5,000 req/hr)' if token else '⚠️ Unauthenticated (60 req/hr)'}")
    print(f"   ETag Cache  : {'✅ ' + str(CACHE_PATH) if _USE_CACHE else 'disabled'}")
    print(f"   Targets     : {len(targets)} resources\n")

    failed_ids = {r["id"] for r in targets}
    enriched = 0
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(enrich_one, r, token, args.dry_run): r for r in targets}
        for fut in as_completed(futs):
            res_obj = futs[fut]
            try:
                _, ok, msg = fut.result()
                print(msg)
                if ok:
                    enriched += 1
                    failed_ids.discard(res_obj["id"])
            except Exception as exc:
                rid = res_obj.get("id", "unknown") if isinstance(res_obj, dict) else "unknown"
                print(f"  ❌ {rid}: enrich error: {exc}", file=sys.stderr)

    save_http_cache()

    if not args.dry_run:
        now_stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        data["last_updated"] = datetime.now().strftime("%Y-%m-%d")
        # Never overwrite last_enriched / last_full_enriched when a targeted/only-missing run enriches 0 resources!
        if enriched > 0:
            data["last_enriched"] = now_stamp
            if run_mode == "full":
                data["last_full_enriched"] = now_stamp
        data["last_enrich_stats"] = {
            **dict(_ENRICH_STATS),
            "mode": run_mode,
            "enriched": enriched,
            "targets": len(targets),
            "failed_ids": sorted(failed_ids),
            "skipped": len(resources) - len(targets) if run_mode == "full" else 0,
            "cache_path": str(CACHE_PATH),
        }
        tmp_reg = REGISTRY.with_name(f".{REGISTRY.name}.tmp.{os.getpid()}")
        try:
            tmp_reg.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp_reg, REGISTRY)
        finally:
            if tmp_reg.exists():
                try:
                    tmp_reg.unlink()
                except OSError:
                    pass
        print(
            f"\n✅ Enriched {enriched}/{len(targets)} resources "
            f"(304 ETag hits: {_ENRICH_STATS['not_modified_304']}, 200 calls: {_ENRICH_STATS['network_200']}, "
            f"rate-limit rem: {_ENRICH_STATS['rate_limit_remaining']}). Saved to registry."
        )
    else:
        print(f"\n📋 DRY RUN complete: {enriched}/{len(targets)}.")


if __name__ == "__main__":
    main()
