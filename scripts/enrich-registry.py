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
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

SF_ROOT = Path(os.environ.get("SF_ROOT") or Path(__file__).resolve().parent.parent)
REGISTRY = SF_ROOT / "shared/resource-registry/registry.json"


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
    return round(score, 1), breakdown


# ── HTTP Fetchers ──────────────────────────────────────────

def fetch_json_with_headers(url: str, token: str = "", timeout: int = 10):
    headers = {"User-Agent": "SoftwareFactory-Enricher/3.0"}
    if "api.github.com" in url:
        headers["Accept"] = "application/vnd.github.v3+json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return json.loads(resp.read()), hdrs
    except Exception:
        return None, {}


def extract_github_owner_repo(url: str) -> tuple[str | None, str | None]:
    if not url or "github.com/" not in url:
        return None, None
    cleaned = url.replace("git+", "").replace("git://", "https://").rstrip("/")
    m = re.search(r"github\.com[:/]([^/\s]+)/([^/\s#?]+)", cleaned)
    if m:
        owner, repo = m.group(1), m.group(2)
        if repo.endswith(".git"):
            repo = repo[:-4]
        return owner, repo
    return None, None


def fetch_github_metrics(owner: str, repo: str, token: str = "") -> dict:
    """Fast Core-API-only GitHub fetcher (3 lightweight calls per repo, 5,000 req/hr)."""
    base = f"https://api.github.com/repos/{owner}/{repo}"
    metrics = {}

    data, _ = fetch_json_with_headers(base, token=token)
    if not isinstance(data, dict) or "stargazers_count" not in data:
        return metrics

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

    # Contributors count via Link header
    contribs, hdrs = fetch_json_with_headers(f"{base}/contributors?per_page=1&anon=true", token=token)
    link = hdrs.get("link", "")
    m_last = re.search(r'[?&]page=(\d+)>;\s*rel="last"', link)
    if m_last:
        metrics["contributors"] = int(m_last.group(1))
    elif isinstance(contribs, list):
        metrics["contributors"] = len(contribs)

    # Releases/year (recent 20 releases)
    releases, _ = fetch_json_with_headers(f"{base}/releases?per_page=20", token=token)
    if isinstance(releases, list):
        metrics["total_releases"] = len(releases)
        now = datetime.now(timezone.utc)
        recent_year = 0
        for rel in releases:
            pub = rel.get("published_at") or rel.get("created_at") or ""
            try:
                dt = datetime.fromisoformat(pub.replace("Z", "+00:00"))
                if (now - dt).days <= 365:
                    recent_year += 1
            except Exception:
                pass
        metrics["releases_per_year"] = recent_year

    return metrics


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


def compute_combined_score(r: dict) -> float | None:
    auto_score = r.get("auto_metrics", {}).get("auto_score")
    ae_score = r.get("auto_experience", {}).get("experience_score")
    man_score = r.get("experience", {}).get("experience_score")

    if man_score is not None and ae_score is not None:
        exp_layer = round(man_score * 0.55 + ae_score * 0.45, 1)
    elif man_score is not None:
        exp_layer = man_score
    elif ae_score is not None:
        exp_layer = ae_score
    else:
        exp_layer = None

    if auto_score is not None and exp_layer is not None:
        return round(auto_score * 0.4 + exp_layer * 0.6, 1)
    if exp_layer is not None:
        return round(exp_layer, 1)
    return None


def enrich_one(resource: dict, token: str = "", dry_run: bool = False) -> tuple[str, bool, str]:
    rid = resource["id"]
    url = resource.get("url", "")
    metrics = {}

    owner, repo = extract_github_owner_repo(url)
    if owner and repo:
        metrics.update(fetch_github_metrics(owner, repo, token=token))

    if rid in NPM_MAP:
        metrics.update(fetch_npm_metrics(NPM_MAP[rid]))
    if rid in PYPI_MAP:
        metrics.update(fetch_pypi_metrics(PYPI_MAP[rid]))

    auto_score, breakdown = calc_auto_score(metrics)
    if auto_score is None:
        return rid, False, f"  ⚠️  {resource['name']}: no GitHub/npm/PyPI metrics"

    parts = []
    if "stars" in metrics:
        parts.append(f"⭐ {metrics['stars']:,}")
    if metrics.get("npm_weekly_downloads"):
        parts.append(f"📥 {metrics['npm_weekly_downloads']:,}/wk")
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
        if (not resource.get("description") or resource["description"].startswith(("Reference GitHub repo", "Auto-discovered"))):
            desc = metrics.get("description") or metrics.get("pypi_description")
            if desc:
                resource["description"] = desc[:200]
        if metrics.get("language") and not resource.get("language"):
            resource["language"] = metrics["language"]
        resource["last_checked"] = datetime.now().strftime("%Y-%m-%d")
        resource["combined_score"] = compute_combined_score(resource)

    return rid, True, f"  ✅ {resource['name']:36s} → Auto {auto_score:4.1f}/10  ({', '.join(parts)})"


def main():
    parser = argparse.ArgumentParser(description="Fast concurrent GitHub/npm/PyPI enricher")
    parser.add_argument("--id", help="Enrich only this resource ID")
    parser.add_argument("--all", action="store_true", help="Enrich all resources")
    parser.add_argument("--dry-run", action="store_true", help="Preview only")
    args = parser.parse_args()

    if not REGISTRY.exists():
        print("❌ Registry not found:", REGISTRY)
        sys.exit(1)

    token = get_github_token()
    data = json.loads(REGISTRY.read_text())
    resources = data["resources"]
    targets = [r for r in resources if r["id"] == args.id] if args.id else resources

    if args.id and not targets:
        print(f"❌ Resource '{args.id}' not found")
        sys.exit(1)

    print("🏭 Resource Registry Auto-Enrichment v3 (Concurrent)")
    print(f"   GitHub Auth : {'✅ Token active (5,000 req/hr)' if token else '⚠️ Unauthenticated (60 req/hr)'}")
    print(f"   Targets     : {len(targets)} resources\n")

    enriched = 0
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(enrich_one, r, token, args.dry_run): r for r in targets}
        for fut in as_completed(futs):
            _, ok, msg = fut.result()
            print(msg)
            if ok:
                enriched += 1

    if not args.dry_run:
        data["last_updated"] = datetime.now().strftime("%Y-%m-%d")
        data["last_enriched"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        REGISTRY.write_text(json.dumps(data, ensure_ascii=False, indent=2))
        print(f"\n✅ Enriched {enriched}/{len(targets)} resources. Saved to registry.")
    else:
        print(f"\n📋 DRY RUN complete: {enriched}/{len(targets)}.")


if __name__ == "__main__":
    main()
