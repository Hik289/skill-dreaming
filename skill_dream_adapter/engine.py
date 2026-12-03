from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from pathlib import Path

from .llm import as_model
from .locks import Mutex, hold, release
from .pool import (CHANGING_OPS, ONE_PULL_REQUEST_OPS, checked_operation, fingerprint, kept_skills, learned_records,
                   operation_key, pool_change, related, render_skill, retire_over_capacity, team_skill_names,
                   text_fingerprint, within_budget)
from .prompts import distill_prompt, parse_groups, parse_proposals, rank_prompt
from .publish import BODY, OPERATIONS, TREE, PublishRequest, pull_request_body
from .records import (Batch, BatchState, Bundle, Decision, Delivery, Draft, LocalEvidence, Op, PullRequestState, Run,
                      Schedule, SkillRecord, Skipped, Status, dump, load, new_id, unique)
from .settings import Layout, Limits
from .sources import Unavailable
from .store import FileStore, safe_name, slug

log = logging.getLogger(__name__)
PENDING = frozenset({Status.CANDIDATE, Status.DRAFT, Status.ACCEPTED, Status.PUBLISHED})
REVIEWABLE = frozenset({Status.DRAFT, Status.ACCEPTED})
OPEN_BATCHES = frozenset({BatchState.UNKNOWN, BatchState.DRAFT, BatchState.OPEN})
READ_FROM_FLOOR = date(2008, 1, 1)
INTERRUPTED = 'the app stopped while the run was under way'
DAY_SECONDS = 86400.0


class RunUnderway(RuntimeError):
    pass


@dataclass
class Project:
    id: str
    checkouts: list[str] = field(default_factory=list)

    def __post_init__(self):
        safe_name(self.id)
        self.checkouts = unique(os.path.abspath(os.path.expanduser(str(path))) for path in self.checkouts)

    @classmethod
    def of(cls, value):
        if isinstance(value, Project):
            return value
        path = os.path.abspath(os.path.expanduser(str(value)))
        stem = re.sub(r'[^a-z0-9]+', '-', os.path.basename(path).lower()).strip('-')[:40] or 'repository'
        return cls(f'{stem}-{hashlib.sha256(path.encode()).hexdigest()[:8]}', [path])


@dataclass
class DraftView:
    id: str
    name: str
    status: Status
    op: Op
    target: str
    reason: str
    support: list[str]
    repository: str
    checkout: str
    record: SkillRecord
    skill_md: str
    target_md: str = ''
    created: float = 0.0


@dataclass
class Overview:
    schedule: Schedule
    running: bool
    runs: list[Run]
    candidates: int
    batches: list[Batch]


def picks(groups, listed, *, full, per_kind=4, per_run=20):
    reads, grouped = {}, set()
    for group in groups:
        grouped.update(group.pull_requests)
        mine = group.pull_requests[:per_kind][:max(per_run - len(reads), 0)]
        reads.update(dict.fromkeys(mine, group))
    passed = {number for number in listed if number not in grouped} if full else set()
    return reads, passed


def covered(reads, per_kind=4):
    rest = set()
    for group in reads.values():
        if group is not None and set(group.pull_requests[:per_kind]) <= set(group.read):
            rest.update(group.pull_requests[per_kind:])
    return rest


def parse_day(value, now):
    if isinstance(value, datetime):
        day = value.date()
    elif isinstance(value, date):
        day = value
    else:
        try:
            day = date.fromisoformat(str(value).strip())
        except ValueError:
            raise ValueError('the day to read from is a date, such as 2026-10-01') from None
    if day < READ_FROM_FLOOR:
        raise ValueError(f'the day to read from is {READ_FROM_FLOOR.isoformat()} or later')
    seconds = datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp()
    if seconds > now:
        raise ValueError('the day to read from is not in the future')
    return seconds


def _lines(items):
    items = items.splitlines() if isinstance(items, str) else items
    return [str(item).strip() for item in items if str(item).strip()]


def _rejections(everything, checkout):
    mine = everything.get(checkout) or {}
    return {key: list(mine.get(key) or []) for key in ('names', 'fingerprints', 'operations')}


class SkillDreaming:
    def __init__(self, source, model=None, state='~/.skill-dreaming', *, store=None, publisher=None, layout=None,
                 limits=None, evidence=None, rank=True, branch_prefix='skill-dreaming/skills-', clock=time.time):
        self.source = source
        self.model = as_model(model) if model is not None else None
        self.state = Path(os.path.abspath(os.path.expanduser(str(state))))
        self.limits = limits or Limits()
        self.store = store or FileStore(self.state, kept_runs=self.limits.kept_runs)
        self.publisher = publisher
        self.layout = layout or Layout()
        self.evidence = evidence
        self.rank = rank
        self.branch_prefix = branch_prefix
        self.clock = clock
        self._guard = threading.Lock()
        self._marking = threading.Lock()
        self._locks = {}
        self._mutexes = {}
        self._running = set()
        self._marked = False

    def run(self, project, *, trigger='manual'):
        project = Project.of(project)
        if self.model is None:
            raise ValueError('a run needs a model')
        self._mark_interrupted()
        with self._exclusive(project.id) as held:
            if not held:
                raise RunUnderway(f'a run of {project.id} is already under way')
            return self._run(project, trigger, self.clock())

    def tick(self, projects, now=None):
        self._mark_interrupted()
        now = self.clock() if now is None else now
        try:
            self.check()
        except Exception:
            log.exception('checking the published pull requests failed')
        if self.model is None:
            return []
        listed = [Project.of(project) for project in (projects() if callable(projects) else projects)]
        due = [project for project in listed if self._due(project, now)]
        if len(due) > 1:
            with ThreadPoolExecutor(max_workers=min(len(due), 8)) as pool:
                runs = list(pool.map(lambda project: self._run_alone(project, now), due))
        else:
            runs = [self._run_alone(project, now) for project in due]
        return [run for run in runs if run is not None]

    def run_forever(self, projects, *, every=60.0, stop=None):
        stop = stop or threading.Event()
        while not stop.is_set():
            try:
                self.tick(projects)
            except Exception:
                log.exception('the skill dreaming tick failed')
            stop.wait(every)

    def schedule(self, project, *, enabled=None, every_hours=None, read_from=None):
        project = Project.of(project)
        now = self.clock()
        low, high = self.limits.min_interval_hours, self.limits.max_interval_hours
        if every_hours is not None and (isinstance(every_hours, bool) or not low <= every_hours <= high):
            raise ValueError(f'the interval is between {low} and {high} hours')
        day = parse_day(read_from, now) if read_from else None
        with self._mutex(project.id):
            schedule = self.store.schedule(project.id)
            schedule.read_from = schedule.read_from or self._first_day(now)
            if enabled is not None:
                schedule.enabled = bool(enabled)
            if every_hours is not None:
                schedule.interval_hours = int(every_hours)
            if day is not None and day != schedule.read_from:
                schedule.read_from = day
                schedule.cursor = day
            self.store.save_schedule(schedule)
            return schedule

    def overview(self, project):
        project = Project.of(project)
        schedule = self.store.schedule(project.id)
        schedule.read_from = schedule.read_from or self._first_day(self.clock())
        candidates = sum(draft.status is Status.CANDIDATE for draft in self.store.drafts(project.id))
        return Overview(schedule=schedule, running=self._busy(project.id), runs=self.store.runs(project.id),
                        candidates=candidates, batches=self.store.batches(project.id))

    def drafts(self, project, *, candidates=False):
        project = Project.of(project)
        listed = [draft for draft in self.store.drafts(project.id) if candidates or draft.status is not Status.CANDIDATE]
        return [self._view(draft) for draft in listed]

    def edit(self, project, draft_id, *, when=None, steps=None, avoid=None, touches=None, check=None):
        project = Project.of(project)
        changes = {key: _lines(value) for key, value in (('steps', steps), ('avoid', avoid), ('touches', touches))
                   if value is not None}
        if when is not None:
            changes['when'] = str(when).strip()
        if check is not None:
            changes['check'] = str(check).strip()
        with self._mutex(project.id):
            draft = self._reviewable(project, draft_id, 'a published draft is edited in its pull request')
            record = replace(draft.record, **changes)
            if not record.when or not record.steps:
                raise ValueError('a skill needs a trigger and at least one step')
            draft.record, draft.fingerprint = record, fingerprint(record)
            self.store.save_draft(draft)
        return self._view(draft)

    def accept(self, project, draft_id, accepted=True):
        project = Project.of(project)
        with self._mutex(project.id):
            draft = self._reviewable(project, draft_id, 'that draft is published already')
            draft.status = Status.ACCEPTED if accepted else Status.DRAFT
            self.store.save_draft(draft)
        return self._view(draft)

    def reject(self, project, draft_id):
        project = Project.of(project)
        with self._mutex(project.id):
            draft = self._reviewable(project, draft_id, 'that draft is published already')
            everything = self.store.rejected(draft.project_id)
            mine = _rejections(everything, draft.checkout)
            if draft.op is Op.UPDATE:
                mine['operations'] = sorted({*mine['operations'], operation_key(draft.op, draft.target, draft.record)})
            else:
                mine['names'] = sorted({*mine['names'], draft.record.name})
                mine['fingerprints'] = sorted({*mine['fingerprints'], fingerprint(draft.record)})
            everything[draft.checkout] = mine
            self.store.save_rejected(draft.project_id, everything)
            self.store.delete_draft(draft.project_id, draft.id)

    def publish(self, project, checkout=None):
        project = Project.of(project)
        checkout = self._checkout(project, checkout)
        with self._mutex(project.id):
            return self._publish(project, checkout)

    def _publish(self, project, checkout):
        drafts = [draft for draft in self.store.drafts(project.id)
                  if draft.status is Status.ACCEPTED and draft.checkout == checkout]
        if not drafts:
            raise ValueError('accept a draft of that repository first')
        learned = learned_records(checkout, self.layout)
        self._check_targets(project.id, checkout, drafts, learned)
        now = self.clock()
        change = pool_change(drafts, learned, now)
        retire_over_capacity(change, learned, self._used(project.id), now, self._open_batches(project.id, checkout),
                             self.limits.max_active_skills)
        batch = Batch(
            id=new_id('batch'),
            project_id=project.id,
            repository=drafts[0].repository,
            checkout=checkout,
            branch=f'{self.branch_prefix}{time.strftime("%Y%m%d-%H%M%S", time.gmtime(now))}',
            draft_ids=[draft.id for draft in drafts],
            names=[draft.record.name for draft in drafts],
            changed=unique([*(draft.target for draft in drafts if draft.op in CHANGING_OPS), *change.removed]),
            removed=list(change.removed),
            created=now,
        )
        staged = self._stage(project, batch, change)
        batch.staged = str(staged)
        opened = None
        if self.publisher is not None:
            opened = self.publisher.open(self._request(project, batch, drafts, staged))
            batch.number, batch.url = opened.number, opened.url
            batch.branch = opened.branch or batch.branch
            batch.state = BatchState.DRAFT if opened.number else BatchState.UNKNOWN
        self.store.save_batch(batch)
        for draft in drafts:
            draft.status, draft.batch_id = Status.PUBLISHED, batch.id
            self.store.save_draft(draft)
        if opened is not None and opened.merged:
            self._settle(batch, PullRequestState(state='MERGED', merged_at=now))
            batch = self.store.batch(project.id, batch.id)
        return batch

    def set_number(self, project, batch_id, number, url=''):
        project = Project.of(project)
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            raise ValueError('a pull request number is a positive whole number')
        with self._mutex(project.id):
            batch = self.store.batch(project.id, batch_id)
            batch.number, batch.url, batch.state = number, url or batch.url, BatchState.DRAFT
            self.store.save_batch(batch)
            return batch

    def check(self):
        changed = 0
        for batch in self.store.batches():
            if batch.state not in OPEN_BATCHES or not batch.number:
                continue
            try:
                state = self.source.state(batch.checkout, batch.number)
            except Exception:
                log.exception('could not read the pull request of batch %s', batch.id)
                continue
            changed += self._settle(batch, state)
        return changed

    def deliver(self, project, folders=None, *, mode='context', session=''):
        if mode not in ('context', 'plugin'):
            raise ValueError('mode is context or plugin')
        project = Project.of(project)
        places = unique(os.path.abspath(os.path.expanduser(str(folder))) for folder in (folders or project.checkouts))
        skills = kept_skills([Path(place) for place in places], self.layout, self.limits.stale_from)
        if mode == 'context':
            skills = within_budget(skills, self.limits.context_chars)
        names = [name for name, _text in skills]
        if session:
            with self._mutex(project.id):
                self.store.record_session(project.id, str(session), names)
        if not skills:
            return Delivery(names=[])
        if mode == 'context':
            parts = [f'### Skill: {name}\n{text.strip()}' for name, text in skills]
            return Delivery(names=names, context="## Learned skills\nThis repository's own skills. Use one when a task "
                                                 'matches.\n\n' + '\n\n'.join(parts))
        return Delivery(names=names, plugin_dir=str(self._plugin_folder(project.id, str(session), skills)))

    def learned(self, checkout):
        return learned_records(os.path.abspath(os.path.expanduser(str(checkout))), self.layout)

    def forget(self, project):
        project = Project.of(project)
        self.store.forget(project.id)
        shutil.rmtree(self._files(project.id), ignore_errors=True)

    def _lock(self, project_id):
        with self._guard:
            return self._locks.setdefault(project_id, threading.Lock())

    def _mutex(self, project_id):
        with self._guard:
            if project_id not in self._mutexes:
                self._mutexes[project_id] = Mutex(self._files(project_id) / 'state.lock')
            return self._mutexes[project_id]

    @contextmanager
    def _exclusive(self, project_id):
        lock = self._lock(project_id)
        if not lock.acquire(blocking=False):
            yield False
            return
        handle = None
        try:
            handle = hold(self._files(project_id) / 'run.lock', wait=False)
            yield handle is not None
        finally:
            release(handle)
            lock.release()

    def _busy(self, project_id):
        with self._guard:
            if project_id in self._running:
                return True
        handle = hold(self._files(project_id) / 'run.lock', wait=False)
        release(handle)
        return handle is None

    def _mark_interrupted(self):
        with self._marking:
            if self._marked:
                return
            for project_id in sorted({run.project_id for run in self.store.unfinished_runs()}):
                with self._exclusive(project_id) as held:
                    if not held:
                        continue
                    for run in self.store.unfinished_runs():
                        if run.project_id == project_id:
                            run.finished, run.error = self.clock(), INTERRUPTED
                            self.store.save_run(run)
            self._marked = True

    def _due(self, project, now):
        schedule = self.store.schedule(project.id)
        return schedule.enabled and now - schedule.last_run >= schedule.interval_hours * 3600

    def _run_alone(self, project, now):
        with self._exclusive(project.id) as held:
            return self._run(project, 'schedule', now) if held else None

    def _run(self, project, trigger, now):
        with self._guard:
            self._running.add(project.id)
        try:
            with self._mutex(project.id):
                schedule = self.store.schedule(project.id)
                schedule.read_from = schedule.read_from or self._first_day(now)
                since, cursor = schedule.cursor or schedule.read_from, schedule.cursor
                schedule.last_run = now
                self.store.save_schedule(schedule)
                run = Run(id=new_id('run'), project_id=project.id, trigger=trigger, started=now)
                self.store.save_run(run)
            try:
                self._work(project, run, since)
            except Exception as error:
                log.exception('skill dreaming run %s failed', run.id)
                run.error = (str(error) or type(error).__name__)[:300]
            run.finished = self.clock()
            with self._mutex(project.id):
                latest = self.store.schedule(project.id)
                if run.read_until and latest.cursor == cursor:
                    latest.cursor = run.read_until
                    self.store.save_schedule(latest)
                self.store.save_run(run)
            return run
        finally:
            with self._guard:
                self._running.discard(project.id)

    def _first_day(self, now):
        day = datetime.fromtimestamp(now - self.limits.first_read_days * DAY_SECONDS, tz=timezone.utc).date()
        return datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp()

    def _page(self):
        return self.limits.ranked_per_run if self.rank else self.limits.reads_per_run

    def _work(self, project, run, since):
        read_until = run.started
        seen = set(self.store.schedule(project.id).distilled)
        for checkout in project.checkouts:
            read_until = min(read_until, self._read_repository(project, run, checkout, since, seen))
        run.read_until = min(read_until, run.started - self.limits.index_lag_seconds)

    def _read_repository(self, project, run, checkout, since, seen):
        try:
            info = self.source.repository(checkout)
            owner_repo = info.owner_repo
            read = frozenset(int(number) for name, _hash, number in (key.rpartition('#') for key in seen)
                             if name == owner_repo and number.isdigit())
            merged = self.source.merged_since(checkout, info.default_branch, since, self._page(), read)
        except Unavailable as reason:
            run.skipped.append(Skipped(path=checkout, reason=str(reason)))
            return since if reason.temporary else run.started
        except Exception as error:
            log.exception('could not list the pull requests of %s', checkout)
            run.error = f'{Path(checkout).name}: {error}'[:300]
            return since
        waiting = [pr for pr in merged if f'{owner_repo}#{pr.number}' not in seen]
        full = len(merged) >= self._page()
        try:
            kinds, passed = self._picked(project, run, checkout, owner_repo, waiting, full=full)
        except Exception as error:
            log.exception('could not rank the pull requests of %s', checkout)
            run.error = f'{Path(checkout).name}: {error}'[:300]
            return since
        read_until = max(pr.merged_at for pr in merged) if full else run.started
        for pr in waiting:
            if pr.number not in kinds:
                continue
            key = f'{owner_repo}#{pr.number}'
            try:
                bundle = self._bundle(project, checkout, owner_repo, pr)
                self._write(project.id, 'bundles', f'{slug(owner_repo)}-{pr.number}.json',
                            json.dumps(dump(bundle), indent=1, ensure_ascii=False))
            except Exception as error:
                log.exception('could not read %s', key)
                run.error = f'{key}: {error}'[:300]
                read_until = since
                continue
            run.pull_requests += 1
            kind = kinds[pr.number]
            if not self._distill_into_drafts(project, run, bundle, kind):
                read_until = since
                continue
            if kind is not None:
                kind.read.append(pr.number)
            seen.add(key)
            self._remember(project.id, [key])
        passed |= covered(kinds, self.limits.reads_per_kind)
        over = [f'{owner_repo}#{pr.number}' for pr in waiting if pr.number in passed]
        seen.update(over)
        self._remember(project.id, over)
        left = [pr.merged_at for pr in waiting if f'{owner_repo}#{pr.number}' not in seen]
        return min([read_until, *left])

    def _picked(self, project, run, checkout, owner_repo, waiting, *, full):
        if not self.rank or not waiting:
            return {pr.number: None for pr in waiting}, set()
        known = self._kinds(project.id, checkout)
        numbers = [pr.number for pr in waiting]
        texts = self.source.texts(checkout, numbers)
        answer = self.model.ask(rank_prompt(waiting, texts, known, self.limits), cwd=checkout,
                                title=f'rank: {owner_repo}')
        self._write(project.id, 'answers', f'{run.id}-rank-{slug(owner_repo)}.txt', answer)
        groups = parse_groups(answer, owner_repo, numbers, frozenset(known), self.limits.min_support)
        run.listed += len(waiting)
        run.groups.extend(groups)
        return picks(groups, numbers, full=full, per_kind=self.limits.reads_per_kind,
                     per_run=self.limits.reads_per_run)

    def _bundle(self, project, checkout, owner_repo, pr):
        local = None
        found = self.evidence(project, owner_repo, pr) if self.evidence is not None else None
        if found:
            found = found if isinstance(found, LocalEvidence) else load(LocalEvidence, found)
            cut = self.limits.evidence_chars
            local = LocalEvidence(prompts=[str(text)[:cut] for text in found.prompts][:self.limits.evidence_prompts],
                                  notes=[str(text)[:cut] for text in found.notes][:self.limits.evidence_prompts])
        return Bundle(repository=owner_repo, checkout=checkout, pull_request=pr,
                      change=self.source.read(checkout, pr.number),
                      conversation=self.source.conversation(checkout, pr.number), local=local,
                      gathered_at=self.clock())

    def _distill_into_drafts(self, project, run, bundle, kind):
        key = f'{bundle.repository}#{bundle.pull_request.number}'
        try:
            learned = learned_records(bundle.checkout, self.layout)
            team = team_skill_names(bundle.checkout, self.layout, learned)
            prompt = distill_prompt(bundle, team, learned, self._known(project.id, bundle.checkout), kind, self.limits)
            answer = self.model.ask(prompt, cwd=bundle.checkout, title=f'dream: {key}')
            self._write(project.id, 'answers', f'{run.id}-{bundle.pull_request.number}.txt', answer)
            proposals = parse_proposals(answer, self.limits.skills_per_pull_request)
        except Exception as error:
            log.exception('the dream session of %s failed', key)
            run.error = f'{key}: {error}'[:300]
            return False
        for proposal in proposals:
            with self._mutex(project.id):
                decision = self._decide(project.id, bundle.checkout, proposal, bundle.pull_request.merged_at)
                if decision is not None:
                    self._draft_or_support(project, run, bundle, decision)
        return True

    def _decide(self, project_id, checkout, proposal, merged_at):
        learned = learned_records(checkout, self.layout)
        record = proposal.record
        if record.name in team_skill_names(checkout, self.layout, learned):
            return None
        op, target = checked_operation(proposal, learned, merged_at)
        if op is Op.KEEP:
            return None
        print_ = fingerprint(record)
        if any(print_ == fingerprint(known) for known in learned.values()):
            return None
        mine = _rejections(self.store.rejected(project_id), checkout)
        if op is Op.UPDATE and operation_key(op, target, record) in mine['operations']:
            return None
        if op is not Op.UPDATE and (record.name in mine['names'] or print_ in mine['fingerprints']):
            return None
        if op is not Op.UPDATE and any(draft.status is Status.MERGED and draft.checkout == checkout
                                       and draft.record.name == record.name
                                       for draft in self.store.drafts(project_id)):
            return None
        return Decision(op=op, record=related(record, op, target, learned, merged_at), target=target,
                        reason=proposal.reason.strip(),
                        target_fingerprint=fingerprint(learned[target]) if target else '')

    def _draft_or_support(self, project, run, bundle, decision):
        key = f'{bundle.repository}#{bundle.pull_request.number}'
        before = self._match(project.id, bundle.checkout, decision.record)
        if before is None:
            waits = decision.op not in ONE_PULL_REQUEST_OPS and self.limits.min_support > 1
            draft = Draft(id=new_id('draft'), project_id=project.id, record=decision.record, run_id=run.id,
                          repository=bundle.repository, checkout=bundle.checkout,
                          fingerprint=fingerprint(decision.record), support=[key],
                          status=Status.CANDIDATE if waits else Status.DRAFT, created=self.clock())
            self._operate(draft, decision)
            run.candidates += waits
            run.drafts += not waits
            return
        was_candidate = before.status is Status.CANDIDATE
        if self._support(before, decision.record, key):
            run.drafts += 1
        if was_candidate:
            self._operate(before, decision)

    def _support(self, draft, record, key):
        if key in draft.support:
            return False
        draft.support.append(key)
        seen = {
            'evidence': unique([*draft.record.evidence, *record.evidence]),
            'as_of': max(draft.record.as_of, record.as_of),
            'learned_at': draft.record.learned_at or record.learned_at,
        }
        if draft.status is Status.CANDIDATE:
            draft.record = replace(record, name=draft.record.name, **seen)
        else:
            draft.record = replace(draft.record, **seen)
        draft.fingerprint = fingerprint(draft.record)
        promoted = draft.status is Status.CANDIDATE and len(draft.support) >= self.limits.min_support
        if promoted:
            draft.status = Status.DRAFT
        self.store.save_draft(draft)
        return promoted

    def _operate(self, draft, decision):
        if not (decision.op is Op.UPDATE and decision.target != draft.record.name):
            draft.op, draft.target, draft.reason = decision.op, decision.target, decision.reason
            draft.target_fingerprint = decision.target_fingerprint
        self.store.save_draft(draft)

    def _match(self, project_id, checkout, record):
        print_ = fingerprint(record)
        for draft in self.store.drafts(project_id):
            if draft.checkout == checkout and draft.status in PENDING and (
                    draft.record.name == record.name or draft.fingerprint == print_):
                return draft
        return None

    def _known(self, project_id, checkout):
        return tuple(f'{draft.record.name}: {draft.record.when.strip()[:200]}'
                     for draft in self.store.drafts(project_id) if draft.checkout == checkout)

    def _kinds(self, project_id, checkout):
        kinds = {name: record.when for name, record in learned_records(checkout, self.layout).items()}
        for draft in self.store.drafts(project_id):
            if draft.checkout == checkout and draft.status in PENDING:
                kinds.setdefault(draft.record.name, draft.record.when)
        return kinds

    def _remember(self, project_id, keys):
        if not keys:
            return
        with self._mutex(project_id):
            schedule = self.store.schedule(project_id)
            fresh = [key for key in unique(keys) if key not in schedule.distilled]
            if fresh:
                schedule.distilled.extend(fresh)
                self.store.save_schedule(schedule)

    def _reviewable(self, project, draft_id, message):
        project = Project.of(project)
        draft = self.store.draft(project.id, draft_id)
        if draft.status is Status.CANDIDATE:
            raise KeyError('no such draft')
        if draft.status not in REVIEWABLE:
            raise ValueError(message)
        return draft

    def _view(self, draft):
        pool = learned_records(draft.checkout, self.layout) if draft.target else {}
        return DraftView(id=draft.id, name=draft.record.name, status=draft.status, op=draft.op, target=draft.target,
                         reason=draft.reason, support=list(draft.support), repository=draft.repository,
                         checkout=draft.checkout, record=draft.record, skill_md=render_skill(draft.record, pool),
                         target_md=self._target_text(draft, pool), created=draft.created)

    def _target_text(self, draft, pool):
        if draft.op not in CHANGING_OPS or draft.status not in PENDING:
            return ''
        try:
            return (Path(draft.checkout) / self.layout.skills / draft.target / 'SKILL.md').read_text(encoding='utf-8')
        except OSError:
            target = pool.get(draft.target)
            return render_skill(target, pool) if target else ''

    def _checkout(self, project, checkout):
        if checkout is None:
            if len(project.checkouts) != 1:
                raise ValueError('name the checkout whose drafts to publish')
            return project.checkouts[0]
        path = os.path.abspath(os.path.expanduser(str(checkout)))
        if path not in project.checkouts:
            raise ValueError("that folder is not one of the project's checkouts")
        return path

    def _check_targets(self, project_id, checkout, drafts, learned):
        busy = {name for batch in self._open_batches(project_id, checkout) for name in batch.changed}
        taken = {*team_skill_names(checkout, self.layout, learned), *learned}
        changing = set()
        for draft in drafts:
            name, target = draft.record.name, draft.target
            if draft.op is not Op.UPDATE and name in taken:
                raise ValueError(f'{name}: the repository has a skill of that name now; reject the draft and run again')
            if draft.op is Op.ADD:
                continue
            if target not in learned:
                raise ValueError(f'{name}: {target} left the repository or was edited there by hand; reject the draft')
            if draft.op not in CHANGING_OPS:
                continue
            if fingerprint(learned[target]) != draft.target_fingerprint:
                raise ValueError(f'{name}: {target} changed since this draft was made; reject it and run again')
            if target in busy:
                raise ValueError(f'{name}: a pull request that is still open changes {target}; wait for it')
            if target in changing:
                raise ValueError(f'two accepted drafts change {target}; publish one, then the other')
            changing.add(target)

    def _open_batches(self, project_id, checkout):
        return [batch for batch in self.store.batches(project_id)
                if batch.state in OPEN_BATCHES and batch.checkout == checkout]

    def _used(self, project_id):
        return Counter(name for names in self.store.sessions(project_id).values() for name in names)

    def _stage(self, project, batch, change):
        staged = self._files(project.id) / 'staged' / batch.id
        shutil.rmtree(staged, ignore_errors=True)
        tree = staged / TREE
        manifest = tree / self.layout.manifest
        manifest.parent.mkdir(parents=True)
        about = {'name': self.layout.plugin, 'version': '1.0.0',
                 'description': 'Skills this repository learned from its merged pull requests.'}
        manifest.write_text(json.dumps(about, indent=2) + '\n', encoding='utf-8')
        (tree / self.layout.records).mkdir(parents=True, exist_ok=True)
        pool = {**learned_records(batch.checkout, self.layout), **change.written}
        for name, record in change.written.items():
            (tree / self.layout.skills / name).mkdir(parents=True, exist_ok=True)
            text = render_skill(record, pool)
            (tree / self.layout.skills / name / 'SKILL.md').write_text(text, encoding='utf-8')
            written = replace(record, text_fingerprint=text_fingerprint(text))
            (tree / self.layout.records / f'{name}.json').write_text(
                json.dumps(dump(written), indent=1, ensure_ascii=False) + '\n', encoding='utf-8')
        for archived in change.archived:
            (tree / self.layout.history).mkdir(parents=True, exist_ok=True)
            (tree / self.layout.history / f'{archived.record.name}.{batch.id}.json').write_text(
                json.dumps(dump(archived), indent=1, ensure_ascii=False) + '\n', encoding='utf-8')
        (staged / OPERATIONS).write_text(''.join(json.dumps(dump(line), ensure_ascii=False) + '\n'
                                                 for line in change.log), encoding='utf-8')
        (staged / BODY).write_text(pull_request_body(change, self.layout), encoding='utf-8')
        return staged

    def _request(self, project, batch, drafts, staged):
        try:
            info = self.source.repository(batch.checkout)
        except Exception:
            info = None
        plural = 's' if len(drafts) != 1 else ''
        verb = 'Add' if all(draft.op is Op.ADD for draft in drafts) else 'Update'
        return PublishRequest(
            checkout=batch.checkout,
            staged=str(staged),
            layout=self.layout,
            branch=batch.branch,
            title=f'{verb} {len(drafts)} learned skill{plural}',
            body_file=str(staged / BODY),
            removed=list(batch.removed),
            base=info.default_branch if info else '',
            repository=info.owner_repo if info else batch.repository,
            host=info.host if info else '',
            workdir=str(self._files(project.id) / 'worktrees' / batch.id),
        )

    def _settle(self, batch, state):
        status = str(state.state).upper()
        if status == 'MERGED':
            wanted = BatchState.MERGED
        elif status == 'CLOSED':
            wanted = BatchState.DECLINED
        else:
            wanted = BatchState.DRAFT if state.draft else BatchState.OPEN
        with self._mutex(batch.project_id):
            try:
                batch = self.store.batch(batch.project_id, batch.id)
            except KeyError:
                pass
            batch.checked_at = self.clock()
            changed = wanted is not batch.state
            if changed:
                batch.state = wanted
                self._settle_drafts(batch)
            self.store.save_batch(batch)
            return changed

    def _settle_drafts(self, batch):
        for draft_id in batch.draft_ids:
            try:
                draft = self.store.draft(batch.project_id, draft_id)
            except KeyError:
                continue
            if batch.state is BatchState.MERGED:
                draft.status = Status.MERGED
                if draft.op is Op.UPDATE:
                    self._forget_merged(batch, draft.record.name)
            elif batch.state is BatchState.DECLINED:
                draft.status, draft.batch_id = Status.DRAFT, ''
            else:
                continue
            self.store.save_draft(draft)
        if batch.state is BatchState.MERGED:
            for name in batch.removed:
                self._forget_merged(batch, name)

    def _forget_merged(self, batch, name):
        for draft in self.store.drafts(batch.project_id):
            earlier = draft.status is Status.MERGED and draft.id not in batch.draft_ids
            if earlier and draft.record.name == name and draft.checkout == batch.checkout:
                self.store.delete_draft(batch.project_id, draft.id)

    def _plugin_folder(self, project_id, session, skills):
        manifest = json.dumps({'name': f'{self.layout.plugin}-learned', 'version': '1.0.0',
                               'description': 'The skills this repository learned.'}, indent=2) + '\n'
        digest = hashlib.sha256(json.dumps([manifest, skills]).encode()).hexdigest()[:16]
        folder = self._files(project_id) / 'delivered' / (slug(session) or f'skills-{digest}')
        if not session and folder.is_dir():
            return folder
        building = folder.with_name(f'.{folder.name}.{new_id("part")}')
        (building / '.claude-plugin').mkdir(parents=True)
        (building / '.claude-plugin' / 'plugin.json').write_text(manifest, encoding='utf-8')
        for name, text in skills:
            (building / 'skills' / name).mkdir(parents=True)
            (building / 'skills' / name / 'SKILL.md').write_text(text, encoding='utf-8')
        shutil.rmtree(folder, ignore_errors=True)
        try:
            os.replace(building, folder)
        except OSError:
            if not folder.is_dir():
                raise
            shutil.rmtree(building, ignore_errors=True)
        return folder

    def _files(self, project_id):
        return self.state / 'projects' / safe_name(project_id)

    def _write(self, project_id, kind, name, text):
        folder = self._files(project_id) / kind
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, encoding='utf-8')
