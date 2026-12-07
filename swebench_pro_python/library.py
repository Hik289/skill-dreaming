import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime
import json
import math
from pathlib import PurePosixPath
import re
import subprocess
import traceback

from common import RUN, git, invoke, read, response_json, save

LIB = RUN / 'library'
CANDIDATES = 8
LEXICAL_POOL = 40
MAX_FILES = 60
SELECT_POOL = 8
MAX_SELECTED = 3
FIELDS = ('name', 'kind', 'applies_when', 'relevant_paths', 'procedure', 'test_conventions', 'pitfalls', 'checks')
STOP = frozenset('''the and for with from this that are was were been being have has had not but you your
our their its into onto when then than there here which while what where who whom why how all any
each other some such only own same can will would should could may might must does did doing done
also just very more most much many few use used using uses new add added adds fix fixed fixes
change changes changed update updated updates support supports supported make makes made get gets
set sets one two via per like etc see code file files test tests issue issues pr merge pull request
from branch main master description expected actual behavior behaviour title requirements
interfaces introduced public type name returns return value values input output none true false
ansible openlibrary qutebrowser internetarchive python'''.split())


def tokens(text):
    found = []
    for word in re.findall(r'[A-Za-z_][A-Za-z0-9_]+', str(text)):
        found.append(word.lower())
        parts = re.sub(r'([a-z0-9])([A-Z])', r'\1 \2', word).replace('_', ' ').lower().split()
        if len(parts) > 1:
            found.extend(parts)
    return [word for word in found if len(word) > 2 and word not in STOP]


def path_terms(path):
    return set(re.sub(r'([a-z0-9])([A-Z])', r'\1 \2', path).replace('_', ' ').replace('/', ' ')
               .replace('.', ' ').replace('-', ' ').lower().split()) - STOP


def bm25(query, docs):
    if not docs:
        return []
    count = len(docs)
    average = sum(sum(doc.values()) for doc in docs) / count or 1
    frequency = Counter(term for doc in docs for term in doc)
    scores = []
    for doc in docs:
        length = sum(doc.values()) or 1
        score = 0.0
        for term, weight in query.items():
            tf = doc.get(term, 0)
            if tf:
                idf = math.log(1 + (count - frequency[term] + 0.5) / (frequency[term] + 0.5))
                score += idf * (1 + math.log(weight)) * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * length / average))
        scores.append(score)
    return scores


def likely_files(statement, tree, limit=8):
    files = [path for path in tree if path.endswith('.py') and not path.startswith(('test/', 'tests/'))
             and '/tests/' not in path and '/test/' not in path]
    query = Counter(tokens(statement))
    frequency = Counter(term for path in files for term in path_terms(path))
    explicit = {name.lstrip('./') for name in re.findall(r'[A-Za-z0-9_./-]+\.py', statement)}
    ranked = []
    for path in files:
        score = sum(math.log(1 + len(files) / (1 + frequency[term])) * (1 + math.log(query[term]))
                    for term in path_terms(path) if term in query)
        if any(path == name or ('/' in name and path.endswith('/' + name)) for name in explicit):
            score += 100
        elif PurePosixPath(path).name in explicit:
            score += 25
        if score > 0:
            ranked.append((score, path))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    return [path for _, path in ranked[:limit]]


def history(repo, bases):
    log = git(repo, 'log', '--first-parent', '--format=%H%x1f%ct%x1f%s%x1f%b%x1e', *bases)
    rows = []
    for record in log.split('\x1e'):
        parts = record.strip('\n').split('\x1f')
        if len(parts) != 4:
            continue
        sha, stamp, subject, body = parts
        merge = re.match(r'Merge pull request #(\d+)', subject)
        title = next((line.strip() for line in body.splitlines() if line.strip()), subject) if merge else subject
        squash = re.search(r'\(#(\d+)\)\s*$', subject)
        rows.append({'sha': sha.strip(), 'time': int(stamp), 'title': title, 'body': body.strip(),
                     'pr': merge.group(1) if merge else (squash.group(1) if squash else None)})
    return rows


class Index:
    def __init__(self, rows):
        self.rows = rows
        self.docs = [Counter(tokens(row['title']) * 2 + tokens(row['body'])) for row in rows]
        self.lengths = [sum(doc.values()) or 1 for doc in self.docs]
        self.postings = defaultdict(list)
        for position, doc in enumerate(self.docs):
            for term in doc:
                self.postings[term].append(position)
        self.position = {row['sha']: position for position, row in enumerate(rows)}

    def search(self, statement, eligible, limit):
        allowed = bytearray(len(self.rows))
        for sha in eligible:
            if sha in self.position:
                allowed[self.position[sha]] = 1
        count = sum(allowed) or 1
        average = sum(length for length, ok in zip(self.lengths, allowed) if ok) / count
        scores = defaultdict(float)
        for term, weight in Counter(tokens(statement)).items():
            hits = [position for position in self.postings.get(term, ()) if allowed[position]]
            if hits:
                idf = math.log(1 + (count - len(hits) + 0.5) / (len(hits) + 0.5))
                for position in hits:
                    tf = self.docs[position][term]
                    scores[position] += idf * (1 + math.log(weight)) * tf * 2.2 / (
                        tf + 1.2 * (0.25 + 0.75 * self.lengths[position] / average))
        return sorted(scores.items(), key=lambda item: -item[1])[:limit]


def month(stamp):
    return datetime.datetime.utcfromtimestamp(stamp).strftime('%Y-%m')


def label(source):
    return (f'PR #{source["pr"]}' if source['pr'] else 'commit') + f' "{source["title"]}" ({month(source["time"])})'


def file_kind(path):
    lowered = path.lower()
    if lowered.startswith(('changelogs/', 'docs/', 'doc/')) or lowered.endswith(('.rst', '.md', '.txt')):
        return 3
    if '/test' in lowered or lowered.startswith('test') or PurePosixPath(lowered).name.startswith('test_'):
        return 2
    return 1


def diff_text(repo, change, budget, first=()):
    order = sorted(change['files'], key=lambda path: (0 if path in first else file_kind(path), path))
    parts, used, omitted = [], 0, []
    for path in order:
        diff = git(repo, 'diff', '--no-ext-diff', '--unified=3', change['sha'] + '^1', change['sha'], '--', path)
        if used + len(diff) > budget:
            omitted.append(path)
            continue
        parts.append(diff)
        used += len(diff)
    return ''.join(parts), omitted


def skill_text(skill):
    return ' '.join(str(skill.get(field, '')) for field in FIELDS)


SCREEN = '''You are screening earlier changes from {repo} before a developer implements the TASK below at a fixed base commit. All changes listed are already part of the base commit's history. Classify each change:
- usable: directly relevant to the task, and its approach still matches the code at the base;
- repairable: relevant, but its approach must be adapted (code moved or partly changed since);
- outdated: touches the same area, but its approach was replaced later or its code no longer exists;
- irrelevant: not related to what the task needs;
- unsafe: reverted, broken, or a risky pattern that should not be followed.
Return JSON only: {{"labels": [{{"change": "C1", "category": "usable", "reason": "one sentence"}}]}}

TASK:
{statement}

LIKELY TASK FILES AT THE BASE:
{targets}

CHANGES:
{changes}'''


def screen(iid, task, index, tree):
    path = LIB / 'screening' / (iid + '.json')
    if path.exists():
        return read(path)
    repo, base, statement = task['repo'], task['base_commit'], task['problem_statement']
    targets = likely_files(statement, tree)
    target_dirs = {str(PurePosixPath(item).parent) for item in targets}
    eligible = set(git(repo, 'rev-list', '--first-parent', base).split())
    ranked = []
    for position, lexical in index.search(statement, eligible, LEXICAL_POOL):
        row = index.rows[position]
        try:
            files = git(repo, 'diff', '--name-only', row['sha'] + '^1', row['sha']).split()
        except subprocess.CalledProcessError:
            continue
        if not files or len(files) > MAX_FILES:
            continue
        exact = sum(item in targets for item in files)
        near = sum(str(PurePosixPath(item).parent) in target_dirs and item not in targets for item in files)
        ranked.append((lexical + 3 * exact + min(3, near), row, files))
    ranked.sort(key=lambda item: -item[0])
    candidates = [{key: row[key] for key in ('sha', 'pr', 'title', 'time')} | {'files': files, 'score': round(score, 2)}
                  for score, row, files in ranked[:CANDIDATES]]
    sections = []
    for number, (candidate, (_, row, _)) in enumerate(zip(candidates, ranked), 1):
        diff, omitted = diff_text(repo, candidate, 3000, targets)
        body = row['body'][:1500]
        missing = [item for item in candidate['files'] if item not in tree]
        sections.append(f'=== C{number}: {label(candidate)}\nDescription:\n{body or "(none)"}\n'
                        f'Changed files: {", ".join(candidate["files"])}\n'
                        f'Changed files that no longer exist at the task base: {", ".join(missing) or "none"}\n'
                        f'Diff excerpt:\n{diff}\n')
    labels = []
    if candidates:
        reply = invoke(SCREEN.format(repo=repo, statement=statement, targets='\n'.join(targets) or '(none)',
                                     changes='\n'.join(sections)), 3000)
        labels = response_json(reply).get('labels', [])
    for item in labels:
        number = int(re.sub(r'\D', '', str(item.get('change', ''))) or 0)
        if 0 < number <= len(candidates):
            candidates[number - 1]['category'] = item.get('category')
            candidates[number - 1]['reason'] = item.get('reason')
    result = {'instance_id': iid, 'repo': repo, 'targets': targets, 'candidates': candidates}
    save(path, result)
    return result


DISTILL = '''You are building a reusable skill library for the {repo} repository from its merged changes. Read the change below and distill zero to two reusable skills: procedures that help a developer make future changes of the same kind in this repository. A skill must generalize beyond this one change: when it applies, where the relevant code lives, how this repository implements such changes (helpers, conventions, data structures, error handling), how its tests for this area are written, which maintenance obligations come with it (docs, changelog fragments, registration, compatibility), and pitfalls.
Later changes in this area are usually checked by tests written the same way as the tests here, so record test conventions as concrete facts taken from the test code in the diff:
- what the tests import from the code under test, and which names they patch or mock: the exact target (such as module.attribute) and the signature of the replacement, with what that requires from the code (a name looked up at module level, a function defined at module level, a call made with exactly these arguments);
- the fixtures, helpers and data files the tests use;
- the exact form of what they assert: literal strings and messages, the order and number of calls or command arguments, data types (string or list, same object or a copy) and output formats;
- what the test environment lacks or replaces (for example a database, the network or a GUI), as the tests show it.
If the diff contains no test code, leave test_conventions empty instead of guessing.
Rules:
- Every statement must be supported by the change shown. Do not invent APIs, and do not speculate about tests that are not shown or about what remains untested.
- Use real paths from the change; code may move later, so present locations as starting points to verify.
- Write for a developer who must not modify or add tests: describe test conventions rather than telling them to add tests, and leave out incidental style cleanups. Suggest only checks that run within a few minutes (specific unit test files or python -c snippets).
- Do not turn this change's own scope into rules (such as "leave X alone", "do not touch Y" or "keep it to a one-line change"); a later change may need exactly that code.
- Describe behavior as it was after this change, as facts that later changes may revise rather than conventions to preserve, and mention FIXME/TODO notes that the change leaves open.
- If the change teaches nothing reusable (formatting, version bumps, typo fixes), return {{"skills": []}}.
Return JSON only: {{"skills": [{{"name": "kebab-case", "kind": "implementation or maintenance", "applies_when": "...", "relevant_paths": ["..."], "procedure": ["..."], "test_conventions": ["..."], "pitfalls": ["..."], "checks": ["..."]}}]}}

CHANGE: {label}
Description:
{body}
Changed files: {files}
Files whose diff is not shown (size): {omitted}
Diff:
{diff}'''


def distill_diff(repo, change):
    tests = [path for path in change['files'] if file_kind(path) == 2]
    code, omitted = diff_text(repo, dict(change, files=[path for path in change['files'] if path not in tests]), 24000)
    test, omitted_tests = diff_text(repo, dict(change, files=tests), 16000,
                                    [path for path in tests if path.endswith('.py')])
    return code + test, omitted + omitted_tests


def distill(repo, change, body):
    path = LIB / 'distill' / repo.replace('/', '__') / (change['sha'] + '.json')
    if path.exists():
        return read(path)
    diff, omitted = distill_diff(repo, change)
    reply = invoke(DISTILL.format(repo=repo, label=label(change), body=body[:4000] or '(none)',
                                  files=', '.join(change['files']), omitted=', '.join(omitted) or 'none',
                                  diff=diff), 6000)
    skills = [{field: skill.get(field, [] if field in ('relevant_paths', 'procedure', 'test_conventions',
                                                       'pitfalls', 'checks') else '') for field in FIELDS}
              for skill in response_json(reply).get('skills', [])[:2]]
    result = {'source': {key: change[key] for key in ('sha', 'pr', 'title', 'time')}, 'skills': skills,
              'usage': reply.get('usage')}
    save(path, result)
    return result


MAINTAIN = '''You maintain the skill library of the {repo} repository. New skills were just distilled from earlier merged changes. For each NEW skill choose one operation against the RELATED EXISTING skills:
- ADD: nothing existing covers it.
- UPDATE: an existing skill covers the same procedure and the new change revises it; return the revised existing skill.
- SPECIALIZE: the new skill is a narrower case of an existing skill; return the specialized skill (added and linked to that parent).
- EXTEND: the new skill adds compatible steps or maintenance requirements to an existing skill; return the extended existing skill.
- CONFLICT: it contradicts an existing skill and it is unclear which is right; both stay, with a note.
- SUPERSEDE: an existing skill is outdated because this newer change replaced its approach; the existing skill is archived and the new skill takes its place. Only allowed when the new change is more recent than every source of the existing skill.
- KEEP: an existing skill already contains this knowledge; the new skill is dropped.
A returned skill keeps the same JSON fields as the input skills and contains only knowledge present in the skills shown. Keep the concrete test conventions (patch targets, fixtures, exact asserted formats) of the skills you merge.
Return JSON only: {{"operations": [{{"new": 0, "op": "ADD", "target": null, "skill": null, "note": "one sentence"}}]}}
The JSON must parse: escape every double quote inside a string value as \\" (code and literals copied from the skills often contain double quotes).
"target" is the existing skill id for every operation except ADD; "skill" is required for UPDATE, SPECIALIZE and EXTEND.

NEW SKILLS:
{new}

RELATED EXISTING SKILLS:
{existing}'''


def related(library, skill, limit=3):
    active = [entry for entry in library.values() if entry['status'] == 'active']
    if not active:
        return []
    query = Counter(tokens(skill_text(skill)))
    scores = bm25(query, [Counter(tokens(skill_text(entry['versions'][-1]))) for entry in active])
    paths = set(skill.get('relevant_paths', []))
    ranked = sorted(((score + 2 * len(paths & set(entry['versions'][-1].get('relevant_paths', []))), entry['id'])
                     for score, entry in zip(scores, active)), reverse=True)
    return [skill_id for score, skill_id in ranked[:limit] if score > 0]


def maintain(repo, order, screenings, distilled):
    folder = LIB / 'maintain' / repo.replace('/', '__')
    if (folder / 'snapshots.json').exists():
        return read(folder / 'library.json'), read(folder / 'snapshots.json')
    library, snapshots, log, integrated = {}, {}, [], set()
    if (folder / 'checkpoint.json').exists():
        state = read(folder / 'checkpoint.json')
        library, snapshots, log, integrated = state['library'], state['snapshots'], state['log'], set(state['integrated'])
    prefix = repo.split('/')[1][:4]
    for iid in order:
        if iid in snapshots:
            continue
        new = []
        for candidate in screenings[iid]['candidates']:
            if candidate.get('category') in ('usable', 'repairable') and candidate['sha'] not in integrated:
                integrated.add(candidate['sha'])
                record = distilled[candidate['sha']]
                new += [(skill, record['source']) for skill in record['skills']]
        targets = sorted({skill_id for skill, _ in new for skill_id in related(library, skill)})
        operations = []
        if new and targets:
            reply = invoke(MAINTAIN.format(
                repo=repo,
                new=json.dumps([{'new': number, 'source': label(source), 'skill': skill}
                                for number, (skill, source) in enumerate(new)], ensure_ascii=False, indent=1),
                existing=json.dumps([{'id': skill_id, 'sources': [label(s) for s in library[skill_id]['sources']],
                                      'skill': library[skill_id]['versions'][-1]} for skill_id in targets],
                                    ensure_ascii=False, indent=1)), 16000)
            save(folder / 'last_reply.json', reply)
            operations = response_json(reply).get('operations', [])
        decided = {int(item.get('new', -1)): item for item in operations}
        for number, (skill, source) in enumerate(new):
            item = decided.get(number, {'op': 'ADD'})
            op, target = str(item.get('op', 'ADD')).upper(), item.get('target')
            written = item.get('skill') if isinstance(item.get('skill'), dict) else None
            if op != 'ADD' and (target not in library or library[target]['status'] != 'active'):
                op = 'ADD'
            if op == 'SUPERSEDE' and source['time'] <= max(s['time'] for s in library[target]['sources']):
                op = 'CONFLICT'
            if op in ('UPDATE', 'EXTEND') and written:
                previous = library[target]['versions'][-1]
                library[target]['versions'].append({field: written.get(field, previous.get(field)) for field in FIELDS})
                library[target]['sources'].append(source)
            elif op == 'KEEP':
                pass
            else:
                skill_id = f'{prefix}-{len(library) + 1:04d}'
                content = written if (op == 'SPECIALIZE' and written) else skill
                library[skill_id] = {'id': skill_id, 'status': 'active', 'sources': [source], 'relations': {},
                                     'versions': [{field: content.get(field, skill.get(field)) for field in FIELDS}]}
                if op == 'SPECIALIZE':
                    library[skill_id]['relations']['specializes'] = target
                elif op == 'CONFLICT':
                    library[skill_id]['relations']['conflicts_with'] = target
                    library[target]['relations'].setdefault('conflicts_with_new', []).append(skill_id)
                elif op == 'SUPERSEDE':
                    library[target]['status'] = 'superseded'
                    library[target]['relations']['superseded_by'] = skill_id
                    library[skill_id]['relations']['supersedes'] = target
                elif op != 'ADD':
                    op = 'ADD'
                target = skill_id if op == 'ADD' else target
            log.append({'task': iid, 'source': source['sha'], 'op': op, 'target': target, 'note': item.get('note')})
        snapshots[iid] = {skill_id: len(entry['versions']) - 1 for skill_id, entry in library.items()
                          if entry['status'] == 'active'}
        save(folder / 'progress.json', {'done': len(snapshots), 'total': len(order), 'skills': len(library)})
        save(folder / 'checkpoint.json', {'library': library, 'snapshots': snapshots, 'log': log,
                                          'integrated': sorted(integrated)})
    save(folder / 'library.json', library)
    save(folder / 'snapshots.json', snapshots)
    save(folder / 'operations.json', log)
    return library, snapshots


SELECT = '''A developer must implement the TASK below in {repo}. These skills come from the repository's skill library, distilled from earlier merged changes. Choose at most three skills that would actually help with this task, or none if none fits.
Return JSON only: {{"selected": [{{"skill": "S1", "reason": "one sentence"}}]}}

TASK:
{statement}

SKILLS:
{skills}'''

HEADER = ('These skills come from this repository\'s skill library, distilled from earlier merged changes that '
          'are already part of the code you are working on. They were chosen because they look related to the '
          'request, so they may describe the right area without explaining the current problem: work out what to '
          'change from the request and the code itself. Use the skills mainly for how this repository writes such '
          'code and its tests (the names tests patch, the fixtures they use, the exact formats they assert). They '
          'are background knowledge, not requirements: verify them against the current code, and follow the PR '
          'description wherever they disagree.')


def render(entries, tree):
    chunks = []
    for skill, sources in entries:
        paths = [item for item in skill.get('relevant_paths', [])
                 if item in tree or any(name.startswith(item.rstrip('/') + '/') for name in tree)]
        text = f'## {skill.get("name", "skill")}\nApplies when: {skill.get("applies_when", "")}\n'
        if paths:
            text += 'Relevant paths at this base: ' + ', '.join(paths) + '\n'
        text += 'Learned from: ' + '; '.join(label(source) for source in sources) + '\n'
        for field, heading in (('procedure', 'How the repository does it'), ('test_conventions', 'Test conventions'),
                               ('pitfalls', 'Pitfalls'), ('checks', 'Useful checks')):
            if skill.get(field):
                text += heading + ':\n' + ''.join(f'- {item}\n' for item in skill[field])
        chunks.append(text)
    if not chunks:
        return ''
    return '\n<repository_skills>\n' + HEADER + '\n\n' + '\n'.join(chunks) + '</repository_skills>\n'


def select(iid, task, library, snapshot, tree, targets):
    path = LIB / 'selection' / (iid + '.json')
    repo, statement = task['repo'], task['problem_statement']
    ancestors = set(git(repo, 'rev-list', '--first-parent', task['base_commit']).split())
    pool = []
    for skill_id, version in snapshot.items():
        entry = library[skill_id]
        sources = entry['sources'][:version + 1] if len(entry['sources']) > version else entry['sources']
        if all(source['sha'] in ancestors for source in sources):
            pool.append((skill_id, entry['versions'][version], sources))
    scores = bm25(Counter(tokens(statement)), [Counter(tokens(skill_text(skill))) for _, skill, _ in pool])
    ranked = sorted(((score + 3 * len(set(skill.get('relevant_paths', [])) & set(targets)), number)
                     for number, (score, (_, skill, _)) in enumerate(zip(scores, pool))), reverse=True)
    shortlist = [pool[number] for score, number in ranked[:SELECT_POOL] if score > 0]
    chosen = []
    if shortlist:
        reply = invoke(SELECT.format(repo=repo, statement=statement, skills='\n\n'.join(
            f'S{number}: ' + json.dumps(skill, ensure_ascii=False) for number, (_, skill, _) in enumerate(shortlist, 1))),
            1500)
        for item in response_json(reply).get('selected', [])[:MAX_SELECTED]:
            number = int(re.sub(r'\D', '', str(item.get('skill', ''))) or 0)
            if 0 < number <= len(shortlist) and shortlist[number - 1] not in chosen:
                chosen.append(shortlist[number - 1])
    result = {'instance_id': iid, 'library_size': len(snapshot), 'eligible': len(pool),
              'shortlist': [skill_id for skill_id, _, _ in shortlist], 'selected': [skill_id for skill_id, _, _ in chosen],
              'block': render([(skill, sources) for _, skill, sources in chosen], tree)}
    save(path, result)
    return result


def parallel(function, jobs, workers, name):
    results, failures = {}, {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(function, *job[1:]): job[0] for job in jobs}
        for done, future in enumerate(as_completed(futures), 1):
            try:
                results[futures[future]] = future.result()
            except Exception:
                failures[futures[future]] = traceback.format_exc()[-1500:]
            if done % 20 == 0 or done == len(futures):
                print(json.dumps({'stage': name, 'done': done, 'total': len(futures), 'failures': len(failures)}),
                      flush=True)
    save(LIB / f'failures_{name}.json', failures)
    return results


def main(workers, limit):
    tasks = read(RUN / 'tasks.json')
    repos = sorted({task['repo'] for task in tasks.values()})
    indexes, trees, times = {}, {}, {}
    for repo in repos:
        mine = [iid for iid in tasks if tasks[iid]['repo'] == repo]
        indexes[repo] = Index(history(repo, sorted({tasks[iid]['base_commit'] for iid in mine})))
        for iid in mine:
            base = tasks[iid]['base_commit']
            if base not in trees:
                trees[base] = set(git(repo, 'ls-tree', '-r', '--name-only', base).splitlines())
                times[base] = int(git(repo, 'show', '-s', '--format=%ct', base).strip())
        print(json.dumps({'repo': repo, 'history': len(indexes[repo].rows), 'tasks': len(mine)}), flush=True)
    if limit:
        tasks = {iid: tasks[iid] for repo in repos for iid in sorted(
            (iid for iid in tasks if tasks[iid]['repo'] == repo),
            key=lambda iid: (times[tasks[iid]['base_commit']], iid))[:limit]}

    screenings = parallel(screen, [(iid, iid, tasks[iid], indexes[tasks[iid]['repo']], trees[tasks[iid]['base_commit']])
                                   for iid in sorted(tasks)], workers, 'screen')
    needed = {}
    for screening in screenings.values():
        for candidate in screening['candidates']:
            if candidate.get('category') in ('usable', 'repairable'):
                needed[(screening['repo'], candidate['sha'])] = candidate
    rows = {repo: {row['sha']: row for row in indexes[repo].rows} for repo in repos}
    distilled = parallel(distill, [(key, key[0], change, rows[key[0]][key[1]]['body'])
                                   for key, change in needed.items()], workers, 'distill')
    per_repo = defaultdict(dict)
    for (repo, sha), record in distilled.items():
        per_repo[repo][sha] = record

    def maintain_repo(repo):
        order = sorted((iid for iid in screenings if tasks[iid]['repo'] == repo),
                       key=lambda iid: (times[tasks[iid]['base_commit']], iid))
        ready = {iid: {**screenings[iid], 'candidates': [c for c in screenings[iid]['candidates']
                                                         if c['sha'] in per_repo[repo] or c.get('category')
                                                         not in ('usable', 'repairable')]} for iid in order}
        return maintain(repo, order, ready, per_repo[repo])

    states = parallel(lambda repo: maintain_repo(repo), [(repo, repo) for repo in repos], len(repos), 'maintain')
    jobs = []
    for iid in sorted(screenings):
        repo = tasks[iid]['repo']
        if repo in states:
            library, snapshots = states[repo]
            jobs.append((iid, iid, tasks[iid], library, snapshots[iid], trees[tasks[iid]['base_commit']],
                         screenings[iid]['targets']))
    selections = parallel(select, jobs, workers, 'select')
    save(LIB / ('skills_pilot.json' if limit else 'skills.json'), {iid: {'repo': tasks[iid]['repo'],
                                          'block': selections[iid]['block'] if iid in selections else '',
                                          'skills': selections[iid]['selected'] if iid in selections else []}
                                    for iid in sorted(tasks)})
    print(json.dumps({'stage': 'done', 'with_block': sum(bool(s['block']) for s in selections.values()),
                      'tasks': len(tasks)}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--workers', type=int, default=8)
    parser.add_argument('--limit', type=int, default=0, help='pilot: earliest N tasks per repository')
    arguments = parser.parse_args()
    main(arguments.workers, arguments.limit)
