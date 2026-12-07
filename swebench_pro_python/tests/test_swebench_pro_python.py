import hashlib
import json
from pathlib import Path
import shlex
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import grading
import mechanisms
import regression
import report
import runner
from common import DATA, read


class ReleasedResultTests(unittest.TestCase):
    def test_reported_numbers(self):
        result = report.numbers(read(DATA / 'results.json'))
        valid, everything = result['valid'], result['all']
        self.assertEqual((valid['n'], everything['n']), (258, 266))
        self.assertEqual(valid['selected']['skills_k6'], 240)
        self.assertEqual(round(100 * valid['selected']['skills_k6'] / valid['n'], 1), 93.0)
        self.assertEqual(everything['selected']['skills_k6'], 240)
        self.assertEqual(valid['oracle']['skills_k6'], 242)
        self.assertEqual(valid['selected']['base_k6'], 238)
        self.assertEqual(valid['selected']['mixed_k6'], 237)
        self.assertEqual(valid['selected']['skills'], 238)
        self.assertEqual(valid['selected']['base'], 235)
        self.assertEqual(valid['plain'], 223)
        self.assertEqual((valid['paired']['skills_k6 vs base_k6']['only_left'],
                          valid['paired']['skills_k6 vs base_k6']['only_right']), (3, 1))
        self.assertEqual((valid['paired']['skills_k6 vs plain']['only_left'],
                          valid['paired']['skills_k6 vs plain']['only_right']), (18, 1))

    def test_data_files_agree(self):
        tasks = read(DATA / 'tasks.json')
        results = {row['instance_id']: row for row in read(DATA / 'results.json')['per_task']}
        predictions = {row['instance_id']: row for row in read(DATA / 'predictions_skills_k6.json')}
        skills = read(DATA / 'skills.json')
        invalid = read(DATA / 'invalid_tasks.json')
        self.assertEqual(len(tasks), 266)
        self.assertEqual(set(tasks), set(results))
        self.assertEqual(set(tasks), set(predictions))
        self.assertEqual(set(tasks), set(skills))
        self.assertEqual(len(invalid), 8)
        self.assertTrue(set(invalid) <= set(tasks))
        self.assertTrue(all(not any(results[iid]['resolved'].values()) for iid in invalid))
        self.assertTrue(all(set(row['resolved']) == set(runner.NAMES) for row in results.values()))
        self.assertTrue(all(set(row['chosen']) == set(runner.POOLS) for row in results.values()))
        self.assertTrue(all(row['chosen'][pool] in runner.POOLS[pool]
                            for row in results.values() for pool in runner.POOLS))
        self.assertTrue(all(row['injected'] == bool(skills[iid]['block']) for iid, row in results.items()))
        self.assertEqual(sum(bool(entry['block']) for entry in skills.values()), 233)

    def test_skill_blocks_are_the_preregistered_file(self):
        digest = hashlib.md5((DATA / 'skills.json').read_bytes()).hexdigest()
        self.assertEqual(digest, 'e4e565da3d8fbb4246b4e8a8a05e4f7a')

    def test_agent_template_has_task_skills_and_checks(self):
        template = read(DATA / 'agent_config.json')['agent']['instance_template']
        self.assertIn('{{task}}', template)
        self.assertIn('</pr_description>\n{{skills}}', template)
        self.assertIn('Execution and submission checks:', template)
        self.assertIn('/tmp/skill_dreaming_validation.json', template)


class MechanismTests(unittest.TestCase):
    def test_validation_plan(self):
        plan, issues = mechanisms.parse_plan(json.dumps(
            {'commands': [{'requirement': 'parses dates', 'command': 'python -m pytest test/units/test_x.py'}]}))
        self.assertEqual((len(plan), issues), (1, []))
        self.assertEqual(mechanisms.parse_plan('not json')[0], [])
        self.assertEqual(mechanisms.parse_plan(json.dumps({'commands': []}))[0], [])
        self.assertEqual(mechanisms.parse_plan(json.dumps(
            {'commands': [{'requirement': 'r', 'command': 'echo ok'}]}))[0], [])

    def test_guarded_command_reports_failures(self):
        command = mechanisms.guarded_command('false | true; echo after')
        completed = subprocess.run(['bash', '-c', command], capture_output=True, text=True)
        self.assertIn('[SD_COMMAND_FAILURE] exit=1', completed.stderr)
        self.assertIn('after', completed.stdout)

    def test_submission_marker(self):
        output = {'returncode': 0, 'output': mechanisms.SUBMISSION_MARKER + '\ndiff --git a/x b/x\n'}
        self.assertEqual(mechanisms.submission_from_output(output), 'diff --git a/x b/x\n')
        self.assertIsNone(mechanisms.submission_from_output({'returncode': 1, 'output': output['output']}))

    def test_clip_output_keeps_head_and_tail(self):
        text = 'a' * 50000 + 'z' * 50
        clipped = mechanisms.clip_output(text)
        self.assertLessEqual(len(clipped), mechanisms.OUTPUT_LIMIT)
        self.assertTrue(clipped.startswith('a') and clipped.endswith('z' * 50))

    def test_git_isolation_program_compiles(self):
        program = shlex.split(mechanisms.git_isolation_command('0123abcd'))[2]
        compile(program, 'isolation', 'exec')
        self.assertIn("base = '0123abcd'", program)

    def test_nearby_tests(self):
        patch = 'diff --git a/qutebrowser/qt/machinery.py b/qutebrowser/qt/machinery.py\n+class Selection:\n'
        tracked = ['tests/unit/test_qt_machinery.py', 'tests/unit/test_selection.py', 'tests/end2end/test_other.py']
        selected = regression.select_tests(['qutebrowser/qt/machinery.py'], tracked, patch)
        self.assertEqual(selected, ['tests/unit/test_selection.py', 'tests/unit/test_qt_machinery.py'])


class SelectionTests(unittest.TestCase):
    def candidate(self, name, patch, report=None):
        return {'name': name, 'patch': patch, 'exit': 'Submitted', 'submissions': 1, 'report': report}

    def test_identical_patches_need_no_judge(self):
        task = {'repo': 'owner/name', 'problem_statement': 'Do it.'}
        record = runner.judge('key', task, [self.candidate('skills_1', 'same'), self.candidate('skills_2', 'same'),
                                            self.candidate('skills_3', '')])
        self.assertEqual((record['chosen'], record['distinct'], record['votes']), ('skills_1', 1, []))

    def test_checks_text_shows_visible_checks_only(self):
        report_round = {'checks': [{'returncode': 0, 'returncode_without_patch': 1}], 'regressions': [],
                        'problems': [], 'review_items': [{'request': 'name x', 'verdict': 'missing', 'problem': 'absent'}]}
        text = runner.checks_text(self.candidate('base_1', 'p', report_round))
        self.assertIn('pass with the patch: 1; fail without the patch: 1', text)
        self.assertIn('"name x" - missing: absent', text)
        self.assertNotIn('resolved', text)

    def test_grading_reads_official_test_lists(self):
        self.assertEqual(grading.tests("['a', 'b']"), {'a', 'b'})
        self.assertEqual(grading.tests(['c']), {'c'})
        row = {'image_name': 'registry.example/sweap-images/owner.repo:tag-1'}
        self.assertEqual(grading.image(row), 'jefzda/sweap-images:owner.repo-tag-1')


if __name__ == '__main__':
    unittest.main()
