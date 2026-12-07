import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import release_check
from skill_dream.embedding import embed_batch
from skill_dream.evaluator import surface_f1
from skill_dream.leakguard import LeakGuard, LeakViolation
from skill_dream.llm import LLMClient
from skill_dream.pr_loader import localize_base_files
from skill_dream.skill_store import Skill, SkillStore


def make_skill(name, date=None, available_at=None):
    scope = {'date': date} if date else {}
    if available_at:
        scope['available_at'] = available_at
    return Skill(name=name, trigger={'task_type': 'feature', 'keywords': ['provider']},
                 procedure=['Register a provider'], version_scope=scope)


class ReleaseTests(unittest.TestCase):
    def test_code_only_release_rejects_manuscripts_and_archives(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            paths = [root / 'paper' / 'main.tex', root / 'overleaf.zip', root / 'assets' / 'prompt.txt']
            for path in paths:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('Local publication material')
            with patch.object(release_check, 'ROOT', root):
                result = release_check.check(paths, code_only=True)
            self.assertFalse(result['passed'])
            self.assertEqual(sum(issue['kind'] == 'non_code_publication_artifact' for issue in result['issues']), 3)

    def test_code_only_release_allows_source_and_usage_instructions(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            source, readme = root / 'module.py', root / 'README.md'
            source.write_text('value = 1\n')
            readme.write_text('Installation and usage\n')
            with patch.object(release_check, 'ROOT', root):
                result = release_check.check([source, readme], code_only=True)
            self.assertTrue(result['passed'], result['issues'])

    def test_release_allows_only_main_figure_variants(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            overview, extra = root / 'assets' / 'main_figure.png', root / 'assets' / 'other.png'
            selectable_pdf = root / 'assets' / 'main_figure_selectable.pdf'
            selectable_svg = root / 'assets' / 'main_figure_selectable.svg'
            overview.parent.mkdir()
            overview.write_bytes(b'fixture')
            extra.write_bytes(b'fixture')
            selectable_pdf.write_bytes(b'%PDF-1.4 fixture')
            selectable_svg.write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
            with patch.object(release_check, 'ROOT', root):
                self.assertTrue(release_check.check([overview, selectable_pdf, selectable_svg], code_only=True)['passed'])
                self.assertFalse(release_check.check([extra], code_only=True)['passed'])

    def test_release_rejects_concrete_model_versions_without_echoing_them(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            source = root / 'settings.txt'
            model_id = 'son' + 'net-' + '4-6'
            source.write_text('model=' + model_id)
            with patch.object(release_check, 'ROOT', root):
                result = release_check.check([source])
            self.assertEqual(result['issues'][0]['kind'], 'concrete_model_id')
            self.assertNotIn(model_id, str(result))

    def test_url_credentials_do_not_cross_json_string_boundaries(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            harmless = root / 'harmless.jsonl'
            secret = root / 'secret.jsonl'
            harmless.write_text('{"first":"http://example.org","second":"tag:other@host"}\n')
            secret.write_text('{"url":"https://user:' + 'password@host.example/path"}\n')
            with patch.object(release_check, 'ROOT', root):
                self.assertTrue(release_check.check([harmless])['passed'])
                result = release_check.check([secret])
            self.assertIn('url_credentials', [issue['kind'] for issue in result['issues']])
            self.assertNotIn('password', str(result))

    def test_markdown_may_name_a_model_but_not_give_its_id(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            display, model_id = 'Op' + 'us 5.5', 'claude-' + 'op' + 'us-5-5'
            named, identified, code = root / 'README.md', root / 'NOTES.md', root / 'settings.py'
            named.write_text('Results with ' + display + '.\n')
            identified.write_text('model=' + model_id + '\n')
            code.write_text('label = "' + display + '"\n')
            with patch.object(release_check, 'ROOT', root):
                self.assertTrue(release_check.check([named])['passed'])
                self.assertEqual([issue['kind'] for issue in release_check.check([identified])['issues']],
                                 ['concrete_model_id'])
                self.assertIn('concrete_model_id', [issue['kind'] for issue in release_check.check([code])['issues']])

    def test_benchmark_data_may_keep_upstream_urls_and_paths(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            text = ('{"skill": "tests pass solr_base_url=http://local' + 'host:8983/solr and read /ho'
                    + 'me/user/.ansible.cfg"}\n')
            token = '{"note": "' + 'gh' + 'p_' + 'a' * 36 + '"}\n'
            upstream = root / 'swebench_pro_python' / 'data' / 'skills.json'
            other = root / 'swebench_pro_python' / 'notes.json'
            leaked = root / 'swebench_pro_python' / 'data' / 'leaked.json'
            upstream.parent.mkdir(parents=True)
            upstream.write_text(text)
            other.write_text(text)
            leaked.write_text(token)
            with patch.object(release_check, 'ROOT', root):
                self.assertTrue(release_check.check([upstream])['passed'])
                self.assertEqual(sorted(issue['kind'] for issue in release_check.check([other])['issues']),
                                 ['personal_path', 'private_endpoint'])
                self.assertEqual([issue['kind'] for issue in release_check.check([leaked])['issues']],
                                 ['provider_token'])

    def test_chronological_retrieval_rejects_unknown_same_and_future_evidence(self):
        with tempfile.TemporaryDirectory() as root:
            store = SkillStore(root)
            for name, date in [('past', '2026-01-01'), ('same', '2026-02-01'),
                               ('future', '2026-03-01'), ('unknown', None)]:
                store.apply_op('ADD', make_skill(name, date))
            store.apply_op('ADD', make_skill('late_merge', '2026-01-01', '2026-03-01'))
            found = store.retrieve('feature', ['provider'], before_date='2026-02-01', top_k=20)
            self.assertEqual([skill.name for skill in found], ['past'])

    def test_cutoff_normalizes_timezones(self):
        with tempfile.TemporaryDirectory() as root:
            store = SkillStore(root)
            store.apply_op('ADD', make_skill('earlier', '2026-01-01T23:30:00-02:00'))
            found = store.retrieve('feature', ['provider'], before_date='2026-01-02T01:00:00Z')
            self.assertEqual(found, [])

    def test_supersede_persists_replacement_and_archives_old_skill(self):
        with tempfile.TemporaryDirectory() as root:
            store = SkillStore(root)
            store.apply_op('ADD', make_skill('old', '2026-01-01'))
            store.apply_op('SUPERSEDE', make_skill('new', '2026-02-01'), target='old')
            store.save()
            restored = SkillStore(root).load()
            self.assertEqual(set(restored.skills), {'new'})
            self.assertEqual(restored.skills['new'].relations['supersedes'], 'old')
            from pathlib import Path
            self.assertTrue(list((Path(root) / 'history').glob('*.json')))

    def test_probe_in_generation_context_fails(self):
        guard = LeakGuard()
        forbidden = guard.inject('held-out patch')
        with self.assertRaises(LeakViolation):
            guard.assert_clean(forbidden)
        self.assertFalse(guard.report()['clean'])

    def test_localizer_uses_only_base_tree_and_task(self):
        with patch('skill_dream.pr_loader._git', return_value='src/provider.py\nsrc/core.py\ntests/test_core.py\n') as git:
            result = localize_base_files('repo', 'base-sha', 'add provider support', max_files=1)
            self.assertEqual(result, ['src/provider.py'])
            git.assert_called_once_with('repo', 'ls-tree', '-r', '--name-only', 'base-sha')

    def test_missing_credentials_fail_before_network(self):
        with patch.dict('os.environ', {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, 'ANTHROPIC_API_KEY'):
                LLMClient()
            with self.assertRaisesRegex(RuntimeError, 'SD_EMBEDDING_ENDPOINT'):
                embed_batch(['text'])

    def test_surface_f1_measures_types_not_file_count(self):
        score = surface_f1({'code', 'tests', 'docs'}, ['src/a.py', 'src/b.py', 'tests/test_a.py'])
        self.assertAlmostEqual(score.precision, 1.0)
        self.assertAlmostEqual(score.recall, 2 / 3)
        self.assertAlmostEqual(score.f1, 0.8)


if __name__ == '__main__':
    unittest.main()
