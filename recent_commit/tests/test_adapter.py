import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from skill_dream_adapter import (BatchState, FolderPublisher, GitHubCLI, GitHubPublisher, Layout, Limits, Op, Opened,
                                 Project, PublishRequest, RunUnderway, SkillDreaming, SkillRecord, StaticPullRequests,
                                 Status, Unavailable)
from skill_dream_adapter.engine import covered, picks
from skill_dream_adapter.pool import checked_operation, render_skill, text_fingerprint
from skill_dream_adapter.prompts import parse_groups, parse_proposals
from skill_dream_adapter.records import Group, Proposal, Run, dump
from skill_dream_adapter.shell import Result, Runner
from skill_dream_adapter.sources import epoch, iso


def day(number, hour=12):
    return datetime(2026, 3, number, hour, tzinfo=timezone.utc).timestamp()


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def pull_request(number, merged_day, **extra):
    return {'number': number, 'title': f'Change {number}', 'author': 'dev', 'merged_at': day(merged_day),
            'body': f'Body of {number}', 'commits': [f'commit for {number}'],
            'files': [{'path': f'src/module_{number}.py', 'patch': f'+line {number}'}], **extra}


def skill(name, *, steps=None, op='add', target=None, reason='', supersedes=None, confidence=0.7):
    return {'name': name, 'when': f'When adding a {name}', 'steps': steps or [f'Do {name}'], 'op': op,
            'target': target, 'reason': reason, 'supersedes': supersedes, 'confidence': confidence, 'evidence': []}


class Script:
    def __init__(self, answers=None, groups=None):
        self.answers = answers or {}
        self.groups = groups
        self.prompts = []

    def ask(self, prompt, *, cwd='', title=''):
        self.prompts.append(prompt)
        if title.startswith('rank'):
            return self.groups if isinstance(self.groups, str) else json.dumps({'groups': self.groups or []})
        answer = self.answers.get(int(title.rsplit('#', 1)[1]), [])
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, str) else json.dumps({'skills': answer})


class FakeRunner:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def run(self, argv, **options):
        self.calls.append(list(argv))
        return self.handler(list(argv))


class Scene(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.checkout = self.folder / 'repo'
        self.checkout.mkdir()
        self.clock = Clock(day(30))
        self.source = StaticPullRequests('acme/widgets')
        self.project = Project('widgets', [str(self.checkout)])

    def dreaming(self, model=None, **options):
        options.setdefault('publisher', FolderPublisher())
        return SkillDreaming(self.source, model or Script(), self.folder / 'state', clock=self.clock, **options)

    def learn(self, name, **values):
        record = SkillRecord(name=name, when=values.pop('when', f'When {name}'), steps=values.pop('steps', [f'Do {name}']),
                             **values)
        layout = Layout()
        text = render_skill(record)
        (self.checkout / layout.skills / name).mkdir(parents=True, exist_ok=True)
        (self.checkout / layout.skills / name / 'SKILL.md').write_text(text)
        (self.checkout / layout.records).mkdir(parents=True, exist_ok=True)
        data = dict(dump(record), text_fingerprint=text_fingerprint(text))
        (self.checkout / layout.records / f'{name}.json').write_text(json.dumps(data))
        return record

    def drafted(self, answers, **options):
        for number in answers:
            self.source.add(pull_request(number, number + 1))
        limits = options.pop('limits', Limits(min_support=1))
        dreaming = self.dreaming(Script(answers), rank=False, limits=limits, **options)
        dreaming.run(self.project)
        for draft in dreaming.drafts(self.project):
            dreaming.accept(self.project, draft.id)
        return dreaming


class ParseTests(unittest.TestCase):
    def test_the_answer_is_a_skills_object_even_in_a_fence_or_after_prose(self):
        plain = json.dumps({'skills': [skill('add-connector', reason='repeats')]})
        for answer in (plain, f'```json\n{plain}\n```', f'Here is what I found.\n{plain}\nThat is all.'):
            self.assertEqual([proposal.record.name for proposal in parse_proposals(answer)], ['add-connector'])
        for answer in ('no skills here', '{"skills": "none"}'):
            with self.assertRaises(ValueError):
                parse_proposals(answer)

    def test_a_record_needs_a_kebab_name_a_trigger_and_steps_and_two_come_through_at_most(self):
        items = [skill('Bad Name'), {'name': 'no-steps', 'when': 'x', 'steps': []}, skill('one'), skill('two'),
                 skill('three')]
        self.assertEqual([proposal.record.name for proposal in parse_proposals(json.dumps({'skills': items}))],
                         ['one', 'two'])
        loose = {'name': 'loose', 'when': 'w', 'steps': 'one step', 'evidence': [12, '#13'], 'confidence': 'high',
                 'op': 'SUPERSEDE'}
        [proposal] = parse_proposals(json.dumps({'skills': [loose]}))
        self.assertEqual((proposal.record.steps, proposal.record.evidence), (['one step'], ['12', '#13']))
        self.assertEqual((proposal.record.confidence, proposal.op), (0.5, Op.SUPERSEDE))

    def test_a_group_is_two_pull_requests_of_a_kind_or_one_more_of_a_known_kind(self):
        answer = json.dumps({'groups': [
            {'kind': 'add-connector', 'why': 'one more connector', 'pull_requests': [1, '#3', 99]},
            {'kind': 'lone-change', 'pull_requests': [2]},
            {'kind': 'known-kind', 'pull_requests': [4]},
            {'kind': 'again', 'pull_requests': [1, 5]},
            {'kind': 'Not Kebab', 'pull_requests': [5, 6]},
        ]})
        groups = parse_groups(answer, 'acme/widgets', [1, 2, 3, 4, 5, 6], frozenset({'known-kind'}))
        self.assertEqual([(group.kind, group.pull_requests) for group in groups],
                         [('add-connector', [1, 3]), ('known-kind', [4])])
        with self.assertRaises(ValueError):
            parse_groups('nothing to say', 'acme/widgets', [1])


class RuleTests(unittest.TestCase):
    def test_the_operation_is_checked_as_the_reference_does(self):
        learned = {'old': SkillRecord(name='old', when='w', steps=['s'], as_of=day(5))}

        def checked(name, op, target='', reason='because', supersedes='', merged=day(10)):
            proposal = Proposal(record=SkillRecord(name=name, when='w2', steps=['s2']), op=op, target=target,
                                reason=reason, supersedes=supersedes)
            return checked_operation(proposal, learned, merged)

        self.assertEqual(checked('new', Op.EXTEND, 'old', reason=''), (Op.ADD, ''))
        self.assertEqual(checked('old', Op.ADD), (Op.UPDATE, 'old'))
        self.assertEqual(checked('new', Op.SPECIALIZE, 'missing'), (Op.ADD, ''))
        self.assertEqual(checked('old', Op.EXTEND, 'old'), (Op.UPDATE, 'old'))
        self.assertEqual(checked('new', Op.CONFLICT, 'old'), (Op.CONFLICT, 'old'))
        self.assertEqual(checked('new', Op.SUPERSEDE, 'old'), (Op.CONFLICT, 'old'))
        self.assertEqual(checked('new', Op.SUPERSEDE, 'old', supersedes='old', merged=day(1)), (Op.CONFLICT, 'old'))
        self.assertEqual(checked('new', Op.SUPERSEDE, 'old', supersedes='old'), (Op.SUPERSEDE, 'old'))
        self.assertEqual(checked('old', Op.KEEP), (Op.KEEP, 'old'))
        self.assertEqual(checked('new', Op.KEEP), (Op.ADD, ''))

    def test_a_run_reads_a_share_of_each_kind_and_passes_over_the_rest_once_it_was_read(self):
        first = Group(repository='r', kind='a', pull_requests=[1, 2, 3, 4, 5, 6])
        second = Group(repository='r', kind='b', pull_requests=[7, 8, 9])
        reads, passed = picks([first, second], list(range(1, 12)), full=True, per_kind=4, per_run=5)
        self.assertEqual((sorted(reads), passed), ([1, 2, 3, 4, 7], {10, 11}))
        self.assertEqual(picks([first], [1, 10], full=False)[1], set())
        first.read, second.read = [1, 2, 3, 4], [7]
        self.assertEqual(covered(reads), {5, 6})


class RunTests(Scene):
    def test_one_pull_request_makes_a_hidden_candidate_and_a_second_makes_it_a_draft(self):
        self.source.add(pull_request(1, 2)).add(pull_request(2, 3))
        model = Script({1: [skill('add-connector', reason='repeats')],
                        2: [skill('add-connector', steps=['Register it', 'Test it'])]},
                       groups=[{'kind': 'add-connector', 'why': 'connectors', 'pull_requests': [1, 2]}])
        dreaming = self.dreaming(model)
        run = dreaming.run(self.project)
        self.assertEqual(run.error, '')
        self.assertEqual((run.pull_requests, run.candidates, run.drafts, run.listed), (2, 1, 1, 2))
        [draft] = dreaming.drafts(self.project)
        self.assertEqual((draft.name, draft.support), ('add-connector', ['acme/widgets#1', 'acme/widgets#2']))
        self.assertEqual(draft.record.steps, ['Register it', 'Test it'])
        self.assertIn('## Steps', draft.skill_md)
        self.assertEqual(dreaming.overview(self.project).candidates, 0)
        self.assertTrue(any('picked because it is one of 2' in prompt for prompt in model.prompts))

    def test_a_lone_candidate_stays_hidden_and_a_plain_function_is_a_model(self):
        self.source.add(pull_request(1, 2))
        prompts = []
        dreaming = self.dreaming(lambda prompt: prompts.append(prompt) or json.dumps({'skills': [skill('lone')]}),
                                 rank=False)
        run = dreaming.run(self.project)
        self.assertEqual((run.pull_requests, run.candidates, run.error), (1, 1, ''))
        self.assertIn('Body of 1', prompts[0])
        self.assertEqual(dreaming.drafts(self.project), [])
        self.assertEqual(len(dreaming.drafts(self.project, candidates=True)), 1)
        self.assertEqual(dreaming.overview(self.project).schedule.cursor, day(30) - 3600)

    def test_only_pull_requests_of_a_repeated_kind_are_read_and_the_rest_waits(self):
        for number in range(1, 6):
            self.source.add(pull_request(number, number + 1))
        dreaming = self.dreaming(Script(groups=[{'kind': 'bump-dependency', 'why': 'pins', 'pull_requests': [2, 4]}]))
        run = dreaming.run(self.project)
        bundles = sorted(path.name for path in (self.folder / 'state' / 'projects' / 'widgets' / 'bundles').iterdir())
        self.assertEqual(bundles, ['acme-widgets-2.json', 'acme-widgets-4.json'])
        self.assertEqual(run.groups[0].read, [2, 4])
        schedule = dreaming.overview(self.project).schedule
        self.assertEqual((schedule.cursor, sorted(schedule.distilled)), (day(2), ['acme/widgets#2', 'acme/widgets#4']))

    def test_a_ranking_without_a_groups_object_reads_nothing_and_holds_the_cursor(self):
        self.source.add(pull_request(1, 2))
        dreaming = self.dreaming(Script(groups='I could not decide'))
        run = dreaming.run(self.project)
        self.assertIn('not JSON', run.error)
        self.assertEqual(run.pull_requests, 0)
        schedule = dreaming.overview(self.project).schedule
        self.assertEqual(schedule.cursor, schedule.read_from)

    def test_a_failed_dream_session_holds_the_cursor_and_its_pull_request_is_read_again(self):
        self.source.add(pull_request(1, 2))
        model = Script({1: RuntimeError('the model is down')})
        dreaming = self.dreaming(model, rank=False)
        self.assertIn('the model is down', dreaming.run(self.project).error)
        self.assertEqual(dreaming.overview(self.project).schedule.distilled, [])
        model.answers[1] = [skill('retry-skill')]
        self.clock.now += 3600
        dreaming.run(self.project)
        self.assertEqual(dreaming.overview(self.project).candidates, 1)

    def test_skills_the_team_wrote_are_never_proposed_or_targeted(self):
        team = self.checkout / '.claude' / 'skills' / 'team-skill'
        team.mkdir(parents=True)
        (team / 'SKILL.md').write_text('---\nname: team-skill\n---\n')
        self.source.add(pull_request(1, 2))
        model = Script({1: [skill('team-skill'), skill('other', op='update', target='team-skill', reason='better')]})
        dreaming = self.dreaming(model, rank=False, limits=Limits(min_support=1))
        dreaming.run(self.project)
        self.assertIn('team-skill', model.prompts[0])
        [draft] = dreaming.drafts(self.project)
        self.assertEqual((draft.name, draft.op), ('other', Op.ADD))

    def test_an_update_of_a_learned_skill_is_a_draft_at_once_and_keeps_its_evidence(self):
        self.learn('add-connector', evidence=['#1'], as_of=day(1), learned_at=day(1))
        self.source.add(pull_request(5, 6))
        model = Script({5: [skill('add-connector', steps=['Register', 'Document'], reason='adds docs')]})
        dreaming = self.dreaming(model, rank=False)
        run = dreaming.run(self.project)
        [draft] = dreaming.drafts(self.project)
        self.assertEqual((draft.op, draft.target, run.drafts), (Op.UPDATE, 'add-connector', 1))
        self.assertEqual((draft.record.evidence, draft.record.learned_at), (['#1'], day(1)))
        self.assertIn('Do add-connector', draft.target_md)

    def test_a_rejected_draft_is_never_proposed_again(self):
        same = [skill('add-connector')]
        self.source.add(pull_request(1, 2)).add(pull_request(2, 3))
        dreaming = self.dreaming(Script({1: same, 2: same, 3: same}), rank=False)
        dreaming.run(self.project)
        [draft] = dreaming.drafts(self.project)
        dreaming.reject(self.project, draft.id)
        self.source.add(pull_request(3, 4))
        self.clock.now += 3600
        dreaming.run(self.project)
        self.assertEqual(dreaming.drafts(self.project, candidates=True), [])

    def test_the_app_can_add_what_its_own_sessions_saw_to_the_evidence(self):
        self.source.add(pull_request(1, 2, head_ref='feature/x'))
        model = Script()

        def evidence(project, owner_repo, pr):
            return {'prompts': ['also update the changelog'], 'notes': ['seen in review']} if pr.head_ref else None

        self.dreaming(model, rank=False, evidence=evidence).run(self.project)
        self.assertIn('also update the changelog', model.prompts[0])

    def test_a_checkout_the_source_cannot_read_is_skipped_with_its_reason(self):
        class SignedOut(StaticPullRequests):
            def repository(self, checkout):
                raise Unavailable('gh is not signed in')

        self.source = SignedOut('acme/widgets')
        dreaming = self.dreaming()
        run = dreaming.run(self.project)
        self.assertEqual([skipped.reason for skipped in run.skipped], ['gh is not signed in'])
        schedule = dreaming.overview(self.project).schedule
        self.assertEqual(schedule.cursor, schedule.read_from)

    def test_a_second_app_on_the_same_state_never_runs_the_project_twice_or_marks_its_live_run(self):
        first, second = self.dreaming(), self.dreaming()
        first.store.save_run(Run(id='run_live', project_id='widgets', started=day(1)))
        with first._exclusive('widgets') as held:
            self.assertTrue(held)
            with self.assertRaises(RunUnderway):
                second.run(self.project)
            self.assertTrue(second.overview(self.project).running)
        self.assertFalse(second.overview(self.project).running)
        self.assertEqual({run.id: run.error for run in second.store.runs('widgets')}['run_live'], '')

    def test_a_relative_state_folder_becomes_absolute(self):
        dreaming = SkillDreaming(self.source, Script(), 'relative-state')
        self.assertTrue(dreaming.state.is_absolute())
        self.assertTrue(dreaming.store.root.is_absolute())

    def test_two_runs_of_one_project_never_overlap(self):
        dreaming = self.dreaming()
        dreaming.schedule(self.project, enabled=True, every_hours=24)
        lock = dreaming._lock(self.project.id)
        lock.acquire()
        try:
            with self.assertRaises(RunUnderway):
                dreaming.run(self.project)
            self.assertEqual(dreaming.tick([self.project]), [])
        finally:
            lock.release()


class ScheduleTests(Scene):
    def test_a_due_schedule_runs_once_per_interval(self):
        dreaming = self.dreaming()
        dreaming.schedule(self.project, enabled=True, every_hours=6)
        self.assertEqual(len(dreaming.tick([self.project])), 1)
        self.assertEqual(dreaming.tick([self.project]), [])
        self.clock.now += 6 * 3600
        self.assertEqual(len(dreaming.tick(lambda: [self.project])), 1)
        with self.assertRaises(ValueError):
            dreaming.schedule(self.project, every_hours=0)

    def test_a_new_read_from_day_moves_the_cursor_and_a_future_or_ancient_day_is_refused(self):
        dreaming = self.dreaming()
        schedule = dreaming.schedule(self.project, read_from='2026-02-01')
        self.assertEqual(schedule.cursor, datetime(2026, 2, 1, tzinfo=timezone.utc).timestamp())
        for wrong in ('2027-01-01', '2001-01-01', 'soon'):
            with self.assertRaises(ValueError):
                dreaming.schedule(self.project, read_from=wrong)

    def test_a_run_the_app_left_unfinished_is_marked_interrupted(self):
        dreaming = self.dreaming()
        dreaming.store.save_run(Run(id='run_left', project_id='widgets', started=day(1)))
        dreaming.run(self.project)
        runs = {run.id: run for run in dreaming.overview(self.project).runs}
        self.assertIn('stopped', runs['run_left'].error)


class PublishTests(Scene):
    def test_publishing_writes_the_skill_its_record_the_log_and_the_plugin_manifest(self):
        dreaming = self.drafted({1: [skill('add-connector')]})
        batch = dreaming.publish(self.project)
        self.assertEqual(batch.state, BatchState.MERGED)
        root = self.checkout / '.skill-dreaming'
        text = (root / 'skills' / 'add-connector' / 'SKILL.md').read_text()
        record = json.loads((root / 'records' / 'add-connector.json').read_text())
        self.assertEqual(record['text_fingerprint'], text_fingerprint(text))
        self.assertTrue((root / '.claude-plugin' / 'plugin.json').is_file())
        self.assertEqual([json.loads(line)['op'] for line in (root / 'operations.jsonl').read_text().splitlines()],
                         ['add'])
        self.assertEqual(list(dreaming.learned(self.checkout)), ['add-connector'])
        self.assertEqual(dreaming.drafts(self.project)[0].status, Status.MERGED)
        self.assertIn('add `add-connector`', (Path(batch.staged) / 'PULL_REQUEST.md').read_text())

    def test_an_update_archives_the_earlier_version_a_replacement_removes_its_target_and_a_conflict_links_both(self):
        for name in ('old-way', 'to-update', 'rival'):
            self.learn(name, as_of=day(1))
        dreaming = self.drafted({
            5: [skill('to-update', steps=['Better'], reason='improves'),
                skill('new-way', op='supersede', target='old-way', supersedes='old-way', reason='replaces it')],
            6: [skill('alternative', op='conflict', target='rival', reason='another approach')],
        })
        self.assertEqual({draft.name: draft.op for draft in dreaming.drafts(self.project)},
                         {'to-update': Op.UPDATE, 'new-way': Op.SUPERSEDE, 'alternative': Op.CONFLICT})
        batch = dreaming.publish(self.project)
        root = self.checkout / '.skill-dreaming'
        self.assertEqual(batch.removed, ['old-way'])
        self.assertFalse((root / 'skills' / 'old-way').exists())
        self.assertEqual(sorted(path.name.split('.')[0] for path in (root / 'history').iterdir()),
                         ['old-way', 'to-update'])
        self.assertIn('Conflicts with `alternative`', (root / 'skills' / 'rival' / 'SKILL.md').read_text())
        self.assertIn('Conflicts with `rival`', (root / 'skills' / 'alternative' / 'SKILL.md').read_text())
        self.assertEqual(sorted(dreaming.learned(self.checkout)), ['alternative', 'new-way', 'rival', 'to-update'])

    def test_over_the_limit_the_least_useful_learned_skill_is_retired_in_the_same_publish(self):
        self.learn('weak', confidence=0.1, as_of=day(1))
        self.learn('strong', confidence=0.9, as_of=day(1))
        dreaming = self.drafted({5: [skill('fresh')]}, limits=Limits(min_support=1, max_active_skills=2))
        self.assertEqual(dreaming.publish(self.project).removed, ['weak'])
        self.assertEqual(sorted(dreaming.learned(self.checkout)), ['fresh', 'strong'])

    def test_a_target_edited_by_hand_is_the_team_s_and_one_changed_since_the_draft_is_refused(self):
        self.learn('to-update', as_of=day(1))
        dreaming = self.drafted({5: [skill('to-update', steps=['Better'], reason='improves')]})
        self.learn('to-update', steps=['Changed meanwhile'], as_of=day(2))
        with self.assertRaisesRegex(ValueError, 'changed since'):
            dreaming.publish(self.project)
        page = self.checkout / '.skill-dreaming' / 'skills' / 'to-update' / 'SKILL.md'
        page.write_text(page.read_text() + '\nA note the team added.\n')
        self.assertEqual(dreaming.learned(self.checkout), {})
        with self.assertRaisesRegex(ValueError, 'edited there by hand'):
            dreaming.publish(self.project)

    def test_an_opened_pull_request_is_followed_until_it_closes_or_merges(self):
        class Stub:
            def __init__(self):
                self.requests = []

            def open(self, request):
                self.requests.append(request)
                number = 40 + len(self.requests)
                return Opened(number=number, url=f'https://github.com/acme/widgets/pull/{number}', branch=request.branch)

        stub = Stub()
        dreaming = self.drafted({1: [skill('first-skill')], 2: [skill('second-skill')]}, publisher=stub)
        ids = {draft.name: draft.id for draft in dreaming.drafts(self.project)}
        dreaming.accept(self.project, ids['second-skill'], accepted=False)
        batch = dreaming.publish(self.project)
        self.assertEqual((batch.number, batch.state, batch.names), (41, BatchState.DRAFT, ['first-skill']))
        self.assertTrue(Path(stub.requests[0].body_file).is_file())
        self.source.set_state(41, 'CLOSED')
        self.assertEqual(dreaming.check(), 1)
        self.assertEqual({draft.name: draft.status for draft in dreaming.drafts(self.project)}['first-skill'],
                         Status.DRAFT)
        dreaming.accept(self.project, ids['first-skill'])
        second = dreaming.publish(self.project)
        self.source.set_state(second.number, 'MERGED', merged_at=day(20))
        dreaming.check()
        self.assertEqual({draft.name: draft.status for draft in dreaming.drafts(self.project)}['first-skill'],
                         Status.MERGED)

    def test_without_a_publisher_the_files_are_staged_and_the_number_is_recorded_later(self):
        dreaming = self.drafted({1: [skill('first-skill')]}, publisher=None)
        batch = dreaming.publish(self.project)
        self.assertEqual(batch.state, BatchState.UNKNOWN)
        staged = Path(batch.staged) / 'tree' / '.skill-dreaming' / 'skills' / 'first-skill' / 'SKILL.md'
        self.assertTrue(staged.is_file())
        dreaming.set_number(self.project, batch.id, 7)
        self.source.set_state(7, 'OPEN')
        dreaming.check()
        self.assertEqual(dreaming.store.batch('widgets', batch.id).state, BatchState.OPEN)


class DeliveryTests(Scene):
    def test_context_has_the_team_s_skills_first_then_the_surest_and_newest_within_the_budget(self):
        team = self.checkout / '.skill-dreaming' / 'skills' / 'team-made'
        team.mkdir(parents=True)
        (team / 'SKILL.md').write_text('---\nname: team-made\n---\nTeam text\n')
        self.learn('sure-old', confidence=0.9, as_of=day(1))
        self.learn('sure-new', confidence=0.9, as_of=day(5))
        self.learn('unsure', confidence=0.2, as_of=day(9))
        dreaming = self.dreaming()
        delivery = dreaming.deliver(self.project, session='session-1')
        self.assertEqual(delivery.names, ['team-made', 'sure-new', 'sure-old', 'unsure'])
        self.assertTrue(delivery.context.startswith('## Learned skills'))
        self.assertEqual(dreaming.store.sessions('widgets'), {'session-1': delivery.names})
        sizes = [len((self.checkout / '.skill-dreaming' / 'skills' / name / 'SKILL.md').read_text())
                 for name in delivery.names]
        tight = self.dreaming(limits=Limits(context_chars=sum(sizes[:3]) + 1))
        self.assertEqual(tight.deliver(self.project).names, ['team-made', 'sure-new', 'sure-old'])

    def test_a_skill_whose_paths_are_gone_is_left_out_and_a_plugin_folder_is_staged(self):
        (self.checkout / 'src').mkdir()
        (self.checkout / 'src' / 'kept.py').write_text('')
        (self.checkout / 'app' / '[slug]').mkdir(parents=True)
        (self.checkout / 'app' / '[slug]' / 'page.tsx').write_text('')
        self.learn('present', paths=['src/kept.py'])
        self.learn('gone', paths=['src/removed.py'])
        self.learn('mostly-gone', paths=['src/kept.py', 'src/a.py', 'src/b.py'])
        self.learn('globbed', paths=['src/*.py'])
        self.learn('route', paths=['app/[slug]/page.tsx'])
        dreaming = self.dreaming()
        delivery = dreaming.deliver(self.project, mode='plugin', session='session/1')
        self.assertEqual(sorted(delivery.names), ['globbed', 'present', 'route'])
        folder = Path(delivery.plugin_dir)
        self.assertTrue(folder.is_absolute())
        self.assertTrue((folder / '.claude-plugin' / 'plugin.json').is_file())
        self.assertTrue((folder / 'skills' / 'present' / 'SKILL.md').is_file())
        shared = dreaming.deliver(self.project, mode='plugin').plugin_dir
        self.assertEqual(shared, dreaming.deliver(self.project, mode='plugin').plugin_dir)
        self.assertNotEqual(shared, delivery.plugin_dir)
        self.assertEqual(sorted(path.name for path in Path(shared, 'skills').iterdir()), sorted(delivery.names))


class GitHubTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.view = json.dumps({'nameWithOwner': 'acme/widgets', 'defaultBranchRef': {'name': 'trunk'},
                                'url': 'https://github.com/acme/widgets'})

    def test_the_repository_comes_from_the_checkout_and_each_failure_says_why(self):
        info = GitHubCLI(runner=FakeRunner(lambda argv: Result(0, self.view))).repository(self.folder)
        self.assertEqual((info.owner_repo, info.default_branch, info.host), ('acme/widgets', 'trunk', 'github.com'))
        no_remote = 'none of the git remotes configured for this repository point to a known GitHub host'
        cases = [(lambda argv: Result(127, installed=False), 'not installed', True),
                 (lambda argv: Result(1, '', 'denied'), 'not signed in', True),
                 (lambda argv: Result(0) if argv[1] == 'auth' else Result(1, '', no_remote), 'no GitHub remote', False),
                 (lambda argv: Result(0) if argv[1] == 'auth' else Result(1, '', 'HTTP 502'), 'repo view failed', True)]
        for handler, reason, temporary in cases:
            with self.assertRaises(Unavailable) as caught:
                GitHubCLI(runner=FakeRunner(handler)).repository(self.folder)
            self.assertIn(reason, str(caught.exception))
            self.assertEqual(caught.exception.temporary, temporary)

    def test_a_listing_github_cut_is_narrowed_until_it_is_whole(self):
        rows = [{'number': number, 'title': f'pr {number}', 'mergedAt': iso(day(1) + number * 60)}
                for number in range(1, 1501)]

        def handler(argv):
            span = argv[argv.index('--search') + 1].removeprefix('merged:')
            if span.startswith('>='):
                start, end = epoch(span[2:]), float('inf')
            else:
                start, end = (epoch(part) for part in span.split('..'))
            return Result(0, json.dumps([row for row in rows if start <= epoch(row['mergedAt']) <= end][-1000:]))

        github = GitHubCLI(runner=FakeRunner(handler), clock=Clock(day(30)))
        self.assertEqual([pr.number for pr in github.merged_since(self.folder, 'main', day(1), 100)],
                         list(range(1, 101)))
        later = github.merged_since(self.folder, 'main', day(1), 5, frozenset({1, 2}))
        self.assertEqual([pr.number for pr in later], [3, 4, 5, 6, 7])

    def test_the_words_of_many_pull_requests_come_in_one_call_and_never_their_code(self):
        nodes = {'p3': {'body': 'Three', 'labels': {'nodes': [{'name': 'deps'}]},
                        'commits': {'nodes': [{'commit': {'messageHeadline': 'Bump'}}]}}}
        runner = FakeRunner(lambda argv: Result(0, self.view if argv[1] == 'repo'
                                                else json.dumps({'data': {'repository': nodes}})))
        texts = GitHubCLI(runner=runner).texts(self.folder, [3, 4])
        self.assertEqual((texts[3].labels, texts[3].commits, texts[4].body), (['deps'], ['Bump'], ''))
        [query] = [call for call in runner.calls if call[1] == 'api']
        self.assertNotIn('files', ' '.join(query))
        self.assertEqual((query[query.index('owner=acme') - 1], query[query.index('name=widgets') - 1]), ('-f', '-f'))

    def test_the_change_carries_patches_in_file_order_within_the_budget(self):
        diff = ('diff --git a/a.py b/a.py\n+aaaa\ndiff --git a/b.py b/b.py\n+' + 'b' * 50
                + '\ndiff --git a/c.py b/c.py\n+cc\n')
        view = json.dumps({'title': 'T', 'body': 'B', 'commits': [{'oid': 'abc', 'messageHeadline': 'First'}],
                           'files': [{'path': 'a.py'}, {'path': 'b.py'}, {'path': 'c.py'}]})
        runner = FakeRunner(lambda argv: Result(0, diff if argv[2] == 'diff' else view))
        change = GitHubCLI(runner=runner, patch_chars=60).read(self.folder, 9)
        self.assertEqual([bool(changed.patch) for changed in change.files], [True, False, True])
        self.assertTrue(change.patch_truncated)
        self.assertEqual(change.commits[0].subject, 'First')

    def test_the_conversation_has_the_reviews_the_comments_and_the_threads_with_their_replies(self):
        thread = {'isResolved': True, 'isOutdated': False, 'comments': {'nodes': [
            {'databaseId': 11, 'path': 'a.py', 'line': None, 'originalLine': 7, 'diffHunk': '@@', 'body': 'Use it',
             'createdAt': 't1', 'author': {'login': 'reviewer'}},
            {'databaseId': 12, 'path': 'a.py', 'body': 'Done', 'createdAt': 't2', 'author': {'login': 'dev'}}]}}
        graph = {'data': {'repository': {'pullRequest': {'reviewThreads': {'nodes': [
            thread, {'isResolved': False, 'comments': {'nodes': []}}]}}}}}
        view = {'reviews': [{'author': {'login': 'reviewer'}, 'state': 'APPROVED', 'body': 'ok', 'submittedAt': 't3'}],
                'comments': [{'author': {'login': 'bot'}, 'body': 'CI passed', 'createdAt': 't4'}]}

        def handler(argv):
            return Result(0, self.view if argv[1] == 'repo' else json.dumps(graph if argv[1] == 'api' else view))

        conversation = GitHubCLI(runner=FakeRunner(handler)).conversation(self.folder, 9)
        [found] = conversation.threads
        self.assertEqual((found.line, found.resolved, [comment.author for comment in found.comments]),
                         (7, True, ['reviewer', 'dev']))
        self.assertEqual((conversation.reviews[0].state, conversation.comments[0].author), ('APPROVED', 'bot'))


class GitHubPublisherTests(Scene):
    def git(self, *args, cwd):
        return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

    def origin(self):
        if shutil.which('git') is None:
            self.skipTest('git is not installed')
        remote = self.folder / 'remote.git'
        self.git('init', '-q', '--bare', str(remote), cwd=self.folder)
        self.git('symbolic-ref', 'HEAD', 'refs/heads/main', cwd=remote)
        shutil.rmtree(self.checkout)
        self.git('clone', '-q', str(remote), str(self.checkout), cwd=self.folder)
        self.git('config', 'user.name', 'Test', cwd=self.checkout)
        self.git('config', 'user.email', 'test@example.com', cwd=self.checkout)
        self.git('checkout', '-q', '-B', 'main', cwd=self.checkout)
        (self.checkout / 'README.md').write_text('widgets\n')
        self.git('add', 'README.md', cwd=self.checkout)
        self.git('commit', '-q', '-m', 'first', cwd=self.checkout)
        self.git('push', '-q', 'origin', 'main', cwd=self.checkout)
        return remote

    def gh(self, answer):
        created, real = [], Runner()

        class GhStub:
            def run(self, argv, **options):
                if argv[0] != 'gh':
                    return real.run(argv, **options)
                created.append(list(argv))
                return answer

        return GitHubPublisher(runner=GhStub()), created

    def test_a_pull_request_that_cannot_be_opened_leaves_no_branch_and_no_batch(self):
        remote = self.origin()
        publisher, _created = self.gh(Result(1, '', 'pull request create failed'))
        dreaming = self.drafted({1: [skill('add-connector')]}, publisher=publisher)
        with self.assertRaisesRegex(RuntimeError, 'create failed'):
            dreaming.publish(self.project)
        self.assertEqual(self.git('branch', '--list', 'skill-dreaming/*', cwd=remote).strip(), '')
        self.assertEqual(dreaming.store.batches('widgets'), [])
        self.assertEqual([draft.status for draft in dreaming.drafts(self.project)], [Status.ACCEPTED])

    def test_a_fork_opens_its_pull_request_from_its_owner_s_branch(self):
        publisher = GitHubPublisher(runner=FakeRunner(lambda argv: Result(0, 'git@github.com:me/widgets.git\n')))
        request = PublishRequest(checkout='.', staged='.', layout=Layout(), branch='skills', title='t', body_file='b',
                                 repository='acme/widgets')
        self.assertEqual(publisher._head(request, '.'), 'me:skills')
        request.repository = 'Me/widgets'
        self.assertEqual(publisher._head(request, '.'), 'skills')

    def test_a_draft_pull_request_carries_the_staged_skills_on_a_branch_of_its_own(self):
        remote = self.origin()
        publisher, created = self.gh(Result(0, 'https://github.com/acme/widgets/pull/12\n'))
        dreaming = self.drafted({1: [skill('add-connector')]}, publisher=publisher)
        batch = dreaming.publish(self.project)
        self.assertEqual((batch.number, batch.state), (12, BatchState.DRAFT))
        listed = self.git('ls-tree', '-r', '--name-only', batch.branch, cwd=remote).split()
        for path in ('skills/add-connector/SKILL.md', 'records/add-connector.json', 'operations.jsonl',
                     '.claude-plugin/plugin.json'):
            self.assertIn(f'.skill-dreaming/{path}', listed)
        [create] = created
        self.assertIn('--draft', create)
        self.assertEqual(create[create.index('--base') + 1], 'main')
        self.assertFalse((self.checkout / '.skill-dreaming').exists())
        self.assertEqual(len(self.git('worktree', 'list', cwd=self.checkout).strip().splitlines()), 1)


class CommandLineTests(unittest.TestCase):
    def test_the_command_line_runs_on_a_json_lines_source_with_a_model_command(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        checkout = folder / 'repo'
        checkout.mkdir()
        pull_requests = folder / 'pull_requests.jsonl'
        recent = time.time() - 86400
        pull_requests.write_text(''.join(json.dumps({'number': number, 'title': f'Change {number}',
                                                     'merged_at': recent + number}) + '\n' for number in (1, 2)))
        model = folder / 'model.py'
        answer = json.dumps({'skills': [skill('cli-skill')]})
        model.write_text(f'import sys\nsys.stdin.read()\nprint({answer!r})\n')
        command = [sys.executable, '-m', 'skill_dream_adapter']
        common = ['--repo', str(checkout), '--state', str(folder / 'state'), '--pull-requests', str(pull_requests),
                  '--repository', 'acme/widgets']
        model_command = f'{shlex.quote(sys.executable)} {shlex.quote(str(model))}'
        run = subprocess.run([*command, 'run', *common, '--no-rank', '--model-command', model_command], cwd=ROOT,
                             capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)['pull_requests'], 2)
        drafts = subprocess.run([*command, 'drafts', *common], cwd=ROOT, capture_output=True, text=True, check=True)
        [draft] = json.loads(drafts.stdout)
        self.assertEqual((draft['name'], draft['support']), ('cli-skill', ['acme/widgets#1', 'acme/widgets#2']))
        refused = subprocess.run([*command, 'publish', *common, '--via', 'folder'], cwd=ROOT, capture_output=True,
                                 text=True)
        self.assertEqual(refused.returncode, 1)
        self.assertIn('accept', refused.stderr)
        subprocess.run([*command, 'accept', *common, draft['id']], cwd=ROOT, capture_output=True, check=True)
        subprocess.run([*command, 'publish', *common, '--via', 'folder'], cwd=ROOT, capture_output=True, check=True)
        context = subprocess.run([*command, 'deliver', *common, '--text'], cwd=ROOT, capture_output=True, text=True,
                                 check=True)
        self.assertIn('### Skill: cli-skill', context.stdout)


if __name__ == '__main__':
    unittest.main()
