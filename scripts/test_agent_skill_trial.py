"""Regression coverage for bounded collection and evidence-only verdicts."""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('pilot', Path(__file__).with_name('prepare-agent-skill-trial.py'))
pilot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pilot)


def resource(**changes):
    return {'id': 'unused', 'type': 'agent-skill', 'verdict': 'not_tested',
            'url': 'https://github.com/example/skills', 'usage': [],
            'auto_experience': None, 'experience': {}, **changes}


class SelectionTests(unittest.TestCase):
    def test_manual_usage_is_not_unused(self):
        self.assertFalse(pilot.is_unused(resource(usage=[{'project': 'actual-project'}])))

    def test_null_metrics_are_valid(self):
        self.assertTrue(pilot.is_unused(resource()))

    def test_spread_without_names_excluded(self):
        self.assertFalse(pilot.is_unused(resource(auto_experience={'usage_spread': 1})))

    def test_manual_zero_score_excluded(self):
        self.assertFalse(pilot.is_unused(resource(experience={'experience_score': 0})))

    def test_unknown_id_not_silently_ignored(self):
        with self.assertRaises(ValueError):
            pilot.select_resources({'resources': [resource()]}, ['typo'], 4)

    def test_invalid_limits_rejected(self):
        for limit in (0, -1, 5):
            with self.assertRaises(ValueError):
                pilot.select_resources({'resources': [resource()]}, [], limit)

    def test_selection_does_not_mutate_registry(self):
        data = {'resources': [resource()]}
        before = json.dumps(data)
        pilot.select_resources(data, [], 4)
        self.assertEqual(before, json.dumps(data))


class SourceTests(unittest.TestCase):
    def test_large_tree_falls_back_to_selected_directories(self):
        class Reader:
            def json(self, endpoint):
                if 'recursive=1' in endpoint:
                    raise pilot.ResponseTooLarge('Response exceeds 6291456 byte limit')
                if endpoint.endswith('/root'):
                    return {'tree': [{'path': 'skills', 'type': 'tree', 'sha': 'skills-tree'}]}
                if endpoint.endswith('/skills-tree'):
                    return {'tree': [{'path': 'frontend-design', 'type': 'tree', 'sha': 'frontend-tree'}]}
                if endpoint.endswith('/frontend-tree'):
                    return {'tree': [{'path': 'SKILL.md', 'type': 'blob', 'mode': '100644', 'size': 80}]}
                raise AssertionError(endpoint)

        result = pilot.fetch_tree(Reader(), 'owner/repo', 'root', ['skills/frontend-design/SKILL.md'])
        self.assertEqual(result['scope'], 'selected_directories')
        self.assertTrue(any(p['path'] == 'skills/frontend-design/SKILL.md' for p in result['tree']))

    def test_reject_non_github_or_non_root_urls(self):
        for url in ('https://github.com.evil.test/a/b', 'https://github.com/a/b/tree/main',
                    'file:///etc/passwd', 'https://user@github.com/a/b',
                    'https://github.com/a/b?token=secret', 'https://github.com/../b'):
            with self.assertRaises(ValueError):
                pilot.repo_slug(url)

    def test_reject_path_traversal(self):
        for path in ('../../escape', '/tmp/escape', 'folder/../escape', 'a\\b'):
            with self.assertRaises(ValueError):
                pilot.safe_relative(path)

    def test_frontmatter_checks_do_not_conflate_yaml_review_with_pass(self):
        for content, expected in (
            ('# No frontmatter', 'fail'),
            ('---\nname: valid\n---\nInstructions', 'fail'),
            ('---\nname: valid\ndescription: |\n  Text\n---\nInstructions', 'review'),
            ('---\nname: valid\ndescription: Test\n---\n', 'fail'),
            ('---\nname: valid\ndescription: Test\n---\nInstructions', 'pass'),
        ):
            self.assertEqual(pilot.check_skill(content)['status'], expected)

    def test_smoke_pass_never_promotes_and_pin_is_used(self):
        class Reader:
            urls = []

            def json(self, endpoint):
                if '/commits/' in endpoint:
                    return {'sha': 'a' * 40}
                if '/git/trees/' in endpoint:
                    return {'truncated': False, 'tree': [
                        {'path': 'SKILL.md', 'type': 'blob', 'mode': '100644', 'size': 80},
                        {'path': 'outside', 'type': 'blob', 'mode': '120000', 'size': 20}]}
                return {'html_url': 'https://github.com/example/skills', 'default_branch': 'main',
                        'id': 1, 'stargazers_count': 100, 'archived': False, 'license': None}

            def read(self, url, limit):
                self.urls.append(url)
                return b'---\nname: valid\ndescription: Test\n---\nInstructions'

        with tempfile.TemporaryDirectory() as temp:
            reader = Reader()
            result = pilot.evaluate(resource(), {'skill_paths': ['SKILL.md']}, Path(temp), reader)
            self.assertEqual(result['status'], 'structural_pass')
            self.assertFalse(result['recommendation_eligible'])
            self.assertIsNone(result['winner'])
            self.assertEqual(result['behavioral_status'], 'not_run')
            self.assertEqual(result['safety_status'], 'not_cleared')
            self.assertTrue(all('/' + 'a' * 40 + '/' in url for url in reader.urls))
            self.assertFalse((Path(temp) / 'source/outside').exists())


if __name__ == '__main__':
    unittest.main()
