#!/usr/bin/env python3
"""Bounded, source-only evaluation of unused registry skills; executes no repo code."""

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

SF_ROOT = Path(os.environ.get('SF_ROOT') or Path(__file__).resolve().parent.parent)
STORAGE_VOLUME = Path(os.environ.get('SF_STORAGE_VOLUME', '/Volumes/WD_BLACK'))
REGISTRY = SF_ROOT / 'shared/resource-registry/registry.json'
OUTPUT_ROOT = SF_ROOT / 'shared/resource-registry/evaluations'
PROFILES = SF_ROOT / 'shared/resource-registry/agent-skill-pilot.json'
API = 'https://api.github.com'
MAX_FILE = 256 * 1024
MAX_JSON = 6 * 1024 * 1024


class ResponseTooLarge(ValueError):
    pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write_json(path, data):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(path)


def used_projects(resource):
    auto = resource.get('auto_experience') or {}
    projects = set(auto.get('projects_list') or [])
    projects.update(u['project'] for u in resource.get('usage', []) if u.get('project'))
    return sorted(projects)


def is_unused(resource):
    auto = resource.get('auto_experience') or {}
    manual = resource.get('experience') or {}
    return (resource.get('type') == 'agent-skill'
            and resource.get('verdict') == 'not_tested'
            and not used_projects(resource)
            and not auto.get('usage_spread')
            and manual.get('experience_score') is None)


def select_resources(data, ids, limit):
    if not 1 <= limit <= 4:
        raise ValueError('Pilot limit must be between 1 and 4')
    eligible = {r['id']: r for r in data['resources'] if is_unused(r)}
    if set(ids) - eligible.keys():
        raise ValueError('Unknown or already-used IDs: ' + ', '.join(sorted(set(ids) - eligible.keys())))
    selected = [eligible[k] for k in sorted(set(ids) or eligible)]
    if ids and len(selected) > limit:
        raise ValueError('Requested IDs exceed --limit')
    return selected[:limit]


def repo_slug(url):
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme != 'https' or parsed.netloc != 'github.com'
            or parsed.query or parsed.fragment):
        raise ValueError('Expected https://github.com/owner/repository')
    match = re.fullmatch(r'/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/?', parsed.path)
    if not match:
        raise ValueError('Expected a repository root URL')
    owner, repo = match.groups()
    repo = repo.removesuffix('.git')
    if owner in {'.', '..'} or repo in {'', '.', '..'}:
        raise ValueError('Invalid repository name')
    return f'{owner}/{repo}'


def safe_relative(value):
    path = PurePosixPath(value)
    if path.is_absolute() or '..' in path.parts or '\\' in value or not path.parts:
        raise ValueError('Unsafe repository path')
    return path


class _ApprovedHostRedirectHandler(urllib.request.HTTPRedirectHandler):
    ALLOWED_HOSTS = {'api.github.com', 'raw.githubusercontent.com'}

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlsplit(newurl)
        if parsed.scheme != 'https' or parsed.netloc not in self.ALLOWED_HOSTS:
            raise ValueError(f'Unapproved redirect target host: {parsed.netloc}')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class PublicReader:
    """Public requests only: no gh token, cookies, shell or repo-provided URLs."""

    def __init__(self):
        self.calls = 0
        self.bytes = 0
        self._opener = urllib.request.build_opener(_ApprovedHostRedirectHandler())

    def read(self, url, limit):
        host = urllib.parse.urlsplit(url)
        if host.scheme != 'https' or host.netloc not in {'api.github.com', 'raw.githubusercontent.com'}:
            raise ValueError('Unapproved source host')
        if self.calls >= 60 or self.bytes >= 32 * 1024 * 1024:
            raise ValueError('Pilot network budget exhausted')
        self.calls += 1
        req = urllib.request.Request(url, headers={'User-Agent': 'SoftwareFactory-SkillPilot/1.0',
                                                   'Accept': 'application/vnd.github+json'})
        with self._opener.open(req, timeout=20) as response:
            body = response.read(limit + 1)
        self.bytes += len(body)
        if len(body) > limit:
            raise ResponseTooLarge(f'Response exceeds {limit} byte limit')
        return body

    def json(self, endpoint):
        return json.loads(self.read(API + endpoint, MAX_JSON))


def check_skill(text):
    """Conservative frontmatter smoke check, not full YAML or behavioral validation."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != '---':
        return {'status': 'fail', 'reason': 'missing_frontmatter'}
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == '---'), None)
    if end is None:
        return {'status': 'fail', 'reason': 'unterminated_frontmatter'}
    header = '\n'.join(lines[1:end])
    # Multiline YAML requires a real parser; do not pretend an empty marker is valid.
    fields = {m.group(1): m.group(2).strip().strip('\"\'')
              for m in re.finditer(r'^(name|description):\s*([^\n]*)$', header, re.M)}
    if not all(fields.get(k) for k in ('name', 'description')):
        return {'status': 'fail', 'reason': 'missing_name_or_description'}
    if any(fields[k] in {'|', '>', '|-', '>-', '|+', '>+'} for k in fields):
        return {'status': 'review', 'reason': 'multiline_yaml_needs_validation'}
    if not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', fields['name']):
        return {'status': 'fail', 'reason': 'invalid_skill_name'}
    if not '\n'.join(lines[end + 1:]).strip():
        return {'status': 'fail', 'reason': 'empty_instructions'}
    return {'status': 'pass', 'name': fields['name'], 'description': fields['description']}


def review_signals(text):
    patterns = {
        'shell_pipe': r'curl[^\n]*\|\s*(?:sh|bash)|wget[^\n]*\|\s*(?:sh|bash)',
        'installer': r'\b(?:npx|pip install|npm install|bunx)\b',
        'credentials': r'\b(?:API_KEY|GITHUB_TOKEN|GH_TOKEN|SSH_AUTH_SOCK)\b|~/\.ssh',
        'privileged_action': r'\bsudo\b|docker\.sock|--privileged',
        'external_action': r'\bgit push\b|\bgh pr create\b',
        'execution_hook': r'^hooks:|^\s*command:',
    }
    return [{'rule': rule, 'line': n, 'excerpt': line[:220]}
            for n, line in enumerate(text.splitlines(), 1)
            for rule, pattern in patterns.items() if re.search(pattern, line, re.I)][:40]


def fetch_tree(reader, canonical, sha, paths):
    try:
        tree = reader.json(f'/repos/{canonical}/git/trees/{sha}?recursive=1')
        if not tree.get('truncated'):
            return {**tree, 'scope': 'repository'}
    except ResponseTooLarge:
        pass
    # Large catalogs do not need a complete recursive inventory to test one skill.
    root = reader.json(f'/repos/{canonical}/git/trees/{sha}')
    entries = list(root['tree'])
    directories = {'': root}
    truncated = bool(root.get('truncated'))
    for path in paths:
        parts = safe_relative(path).parts[:-1]
        parent = ''
        for part in parts:
            prefix = f'{parent}/{part}'.strip('/')
            if prefix not in directories:
                item = next((p for p in directories[parent]['tree']
                             if p['path'] == part and p['type'] == 'tree'), None)
                if not item:
                    break
                subtree = reader.json(f'/repos/{canonical}/git/trees/{item["sha"]}')
                directories[prefix] = subtree
                truncated |= bool(subtree.get('truncated'))
                entries.extend({**p, 'path': f'{prefix}/{p["path"]}'} for p in subtree['tree'])
            parent = prefix
    return {'scope': 'selected_directories', 'truncated': truncated, 'tree': entries}


def evaluate(resource, profile, folder, reader):
    slug = repo_slug(resource['url'])
    meta = reader.json(f'/repos/{slug}')
    canonical = repo_slug(meta['html_url'])
    branch = urllib.parse.quote(meta['default_branch'], safe='')
    commit = reader.json(f'/repos/{canonical}/commits/{branch}')
    sha = commit['sha']
    if not re.fullmatch(r'[0-9a-f]{40}', sha):
        raise ValueError('Unexpected commit SHA')
    tree = fetch_tree(reader, canonical, sha, profile.get('skill_paths', []))
    write_json(folder / 'metadata.json', meta)
    write_json(folder / 'tree.json', tree)
    blobs = {p['path']: p for p in tree['tree'] if p['type'] == 'blob' and p.get('mode') != '120000'}
    skill_paths = sorted(p for p in blobs if PurePosixPath(p).name == 'SKILL.md')
    selected = [p for p in profile.get('skill_paths', []) if p in blobs]
    missing = [p for p in profile.get('skill_paths', []) if p not in blobs]
    roots = sorted(p for p in blobs if '/' not in p and
                   (p.lower().startswith(('license', 'copying', 'notice')) or p.lower() == 'readme.md'))[:4]
    legal = [str(PurePosixPath(p).parent / name) for p in selected
             for name in ('LICENSE.txt', 'LICENSE', 'LICENSE.md')
             if str(PurePosixPath(p).parent / name) in blobs]
    paths = list(dict.fromkeys(roots + selected + legal))
    evidence = []
    checks = []
    for path in paths:
        relative = safe_relative(path)
        if blobs[path].get('size', MAX_FILE + 1) > MAX_FILE:
            evidence.append({'path': path, 'status': 'skipped_size_limit'})
            continue
        url = f'https://raw.githubusercontent.com/{canonical}/{sha}/{urllib.parse.quote(path, safe="/")}'
        content = reader.read(url, MAX_FILE)
        if path in selected:
            text = content.decode('utf-8')
        else:
            text = content.decode('utf-8', errors='replace')
        destination = folder / 'source' / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)
        evidence.append({'path': path, 'sha256': digest(content), 'bytes': len(content), 'url': url,
                         'status': 'fetched', 'review_signals': review_signals(text)})
        if path in selected:
            checks.append({'path': path, **check_skill(text)})
    fetched = {e['path'] for e in evidence if e['status'] == 'fetched'}
    complete = not tree.get('truncated') and not missing and set(selected) <= fetched
    # A passing text contract cannot establish effectiveness or execution safety.
    outcome = 'structural_pass' if complete and checks and all(c['status'] == 'pass' for c in checks) else 'needs_review'
    return {
        'repository_id': meta['id'], 'canonical_url': meta['html_url'], 'commit_sha': sha,
        'current_stars': meta['stargazers_count'], 'archived': meta['archived'],
        'license_spdx': (meta.get('license') or {}).get('spdx_id'),
        'license_status': 'scope_review_required',
        'tree_complete': tree['scope'] == 'repository' and not tree.get('truncated'),
        'selected_directories_complete': not tree.get('truncated'), 'skill_count': len(skill_paths),
        'skill_count_scope': tree['scope'],
        'skill_paths': skill_paths, 'selected_skill_paths': selected, 'missing_skill_paths': missing,
        'evidence': evidence, 'checks': checks, 'status': outcome,
        'behavioral_status': 'not_run', 'safety_status': 'not_cleared',
        'recommendation_eligible': False, 'winner': None,
    }


def render_report(report):
    lines = ['# Unused agent skills: source pilot', '', f"Run: `{report['run_id']}`", '',
             'This run downloads selected text files only. It does not execute candidate code,',
             'measure agent effectiveness, install skills, or change registry verdicts.', '',
             '| Resource | Source/structure | Skills discovered | Behavioral trial |',
             '| --- | --- | ---: | --- |']
    for r in report['resources']:
        count = str(r.get('skill_count', '-'))
        if r.get('skill_count_scope') == 'selected_directories':
            count += ' (selected directories only)'
        lines.append(f"| {r['id']} | {r['status']} | {count} | {r.get('behavioral_status', 'not_run')} |")
    for r in report['resources']:
        lines.extend(['', f"## {r['id']}", '', f"- Purpose: {r['purpose']}",
                      f"- Registry evidence: {r['selection_evidence']}",
                      f"- Commit: {r.get('commit_sha', 'unavailable')}",
                      f"- License: {r.get('license_spdx') or 'unknown'}; scope review required.",
                      '- Recommendation eligibility: false; no behavioral evidence.'])
        if r.get('error'):
            lines.append(f"- Collection error: {r['error']}")
        for c in r.get('checks', []):
            lines.append(f"- `{c['path']}`: {c['status']} ({c.get('reason', 'frontmatter smoke check')}).")
        for e in r.get('evidence', []):
            for signal in e.get('review_signals', []):
                lines.append(f"- Review signal: `{e['path']}:{signal['line']}` ({signal['rule']}); not a vulnerability verdict.")
    lines.extend(['', 'No winner is selected by structure or popularity alone.', ''])
    return '\n'.join(lines)


def run(args):
    root = args.output_root.resolve()
    if SF_ROOT.resolve().is_relative_to(STORAGE_VOLUME):
        if not (STORAGE_VOLUME / 'System').is_dir():
            raise ValueError(f'{STORAGE_VOLUME} is not mounted; refusing fallback storage')
        if not root.is_relative_to(STORAGE_VOLUME):
            raise ValueError(f'Output must resolve inside {STORAGE_VOLUME}')
    registry_bytes = REGISTRY.read_bytes()
    resources = select_resources(json.loads(registry_bytes), args.id, args.limit)
    if not resources:
        raise ValueError('No unused agent skills found')
    profiles = json.loads(PROFILES.read_text())
    now = datetime.now(timezone.utc)
    run_id = now.strftime('agent-skills-%Y%m%dT%H%M%SZ-') + uuid.uuid4().hex[:8]
    folder = root / run_id
    folder.mkdir(parents=True, exist_ok=False)
    reader = PublicReader()
    report = {'schema_version': 1, 'run_id': run_id, 'created_at': now.isoformat(),
              'source_registry': str(REGISTRY), 'source_registry_sha256': digest(registry_bytes),
              'mode': 'source_pilot' if args.fetch else 'offline_selection',
              'profile_sha256': digest(PROFILES.read_bytes()), 'resources': []}
    write_json(folder / 'profile.json', profiles)
    for r in resources:
        profile = profiles['resources'].get(r['id'], {})
        entry = {'id': r['id'], 'url': r['url'], 'purpose': profile.get('purpose', 'unclassified'),
                 'selection_evidence': 'not_tested; no usage records, usage spread, or manual score',
                 'status': 'selected', 'behavioral_status': 'not_run', 'recommendation_eligible': False}
        if args.fetch:
            try:
                rel_id = safe_relative(r['id'])
                if len(rel_id.parts) != 1:
                    raise ValueError(f"Resource id must be a single path segment: {r['id']!r}")
                destination = folder / rel_id
                destination.mkdir(exist_ok=False)
                entry.update(evaluate(r, profile, destination, reader))
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError) as exc:
                entry.update(status='collection_error', error=str(exc))
        report['resources'].append(entry)
        write_json(folder / 'report.json', report)
        print(f"{entry['id']}: {entry['status']}", flush=True)
    report['network'] = {'requests': reader.calls, 'response_bytes': reader.bytes}
    report['completed_at'] = datetime.now(timezone.utc).isoformat()
    write_json(folder / 'report.json', report)
    (folder / 'report.md').write_text(render_report(report))
    print(f'Report: {folder / "report.md"}')
    return 2 if any(r['status'] == 'collection_error' for r in report['resources']) else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--id', action='append', default=[])
    parser.add_argument('--limit', type=int, default=4)
    parser.add_argument('--fetch', action='store_true', help='Read pinned public source; execute nothing')
    parser.add_argument('--output-root', type=Path, default=OUTPUT_ROOT)
    try:
        return run(parser.parse_args())
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
