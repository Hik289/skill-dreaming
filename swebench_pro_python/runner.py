import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shlex
import subprocess
import sys
import time
import traceback

from common import API, DATA, HOME, OFFICIAL, RUN, invoke, model, read, save
from grading import evaluate, image, rows
from mechanisms import (SUBMISSION_MARKER, clip_output, git_isolation_command, guarded_command,
                        new_static_findings, parse_plan, submission_from_output)
from regression import select_tests

os.environ['MSWEA_SILENT_STARTUP'] = '1'
SKILLS = Path(os.environ.get('SD_PRO_SKILLS', DATA / 'skills.json'))
ARMS = ('base', 'skills')
ATTEMPTS = 6
NAMES = [f'{arm}_{n}' for arm in ARMS for n in range(1, ATTEMPTS + 1)]
POOLS = {'base': ['base_1', 'base_2', 'base_3'], 'skills': ['skills_1', 'skills_2', 'skills_3'],
         'mixed_k3': ['skills_1', 'skills_2', 'base_1'], 'mixed_k4': ['skills_1', 'skills_2', 'skills_3', 'base_1'],
         'skills_k6': [f'skills_{n}' for n in range(1, 7)], 'base_k6': [f'base_{n}' for n in range(1, 7)],
         'mixed_k6': ['skills_1', 'skills_2', 'skills_3', 'base_1', 'base_2', 'base_3']}
VOTES = 3
LETTERS = 'ABCDEF'
CHECK_TIMEOUT = 180
TEST_RUN_TIMEOUT = 600
REVIEW_PATCH_LIMIT = 80000
REVIEW_FILES_LIMIT = 120000
JUDGE_PATCH_LIMIT = 40000

FEEDBACK = ('Patch checked in a clean container (this is not the hidden grading). Problems found:\n{problems}\n'
            'Fix real problems and submit again. A failing existing test is a regression unless the request '
            'explicitly changes the behavior it asserts and no variant of your patch satisfies both. Review points '
            'come from a separate reader who saw only the request and your patch: check each against the request '
            'and the code, and change the patch where the point is right.\n'
            'Details: {details}')

REVIEW = """You are reviewing a patch for the repository {repo}. A coding agent wrote it from the base commit for
the request below. Check the patch against what the request explicitly states.

First go through the request and list every concrete item it states: each requirement and interface entry, and
each stated name, path, signature, parameter and default, return value and type, exact message or output format,
and listed case or code path. Then find where the patched code implements each item, reading the patched files
below (they are the full files after the patch, so code the patch left untouched is there too), and give a verdict:
- "ok": implemented as stated;
- "missing": not implemented;
- "different": implemented, but differently from how the request states it;
- "partial": implemented in only some of the places or cases the request names.
Use "ok" when the request's words allow more than one reading and the patch follows one of them. Do not judge
style, tests, documentation, or anything the request does not state.

Reply with only a JSON object:
{{"items": [{{"request": "<the request's words>", "verdict": "ok|missing|different|partial", "where": "<file and function>", "problem": "<for any verdict but ok: what the patch does instead>"}}]}}

<request>
{statement}
</request>

<patch>
{patch}
</patch>

<patched_files>
{files}
</patched_files>"""

JUDGE = """You are choosing between candidate patches for one software engineering task in the repository {repo}.
Independent coding agents each produced one candidate from the same base commit. Exactly one candidate will be
submitted for grading by hidden tests. Those tests check the behaviour the task asks for, including the exact
names, signatures, return values, messages and edge cases it states, and that existing behaviour keeps working.

Go through the task's requirements and interface items one at a time and note which candidates implement each
exactly as stated, in every place the task names. Then check whether a candidate changes existing behaviour that
the task does not ask to change. Choose the candidate most likely to pass: the one that implements the stated
items most completely and exactly without breaking existing behaviour. Do not prefer a candidate for being longer
or for adding tests. Each candidate comes with the results of checks run in a clean container (the agent's own
validation commands and nearby existing tests) and of an independent review against the task; these are not the
hidden tests and can be incomplete or wrong.

Reply with only a JSON object: {{"choice": "<letter>", "reason": "<one or two sentences>"}}

<task>
{statement}
</task>

{candidates}"""


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def sh(args, timeout=600):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def patch_files(patch):
    return re.findall(r'^diff --git a/(\S+) b/', patch, flags=re.MULTILINE)


def clip_patch(patch, limit):
    return patch if len(patch) <= limit else patch[:limit] + f'\n[... {len(patch) - limit} more characters not shown ...]'


def ask_json(prompt, key):
    for _ in range(3):
        payload = invoke(prompt, 32000)
        text = ''.join(part.get('text', '') for part in payload['content'] if part.get('type') == 'text')
        if f'"{key}"' in text:
            try:
                answer = json.JSONDecoder().raw_decode(text[text.rfind('{', 0, text.rfind(f'"{key}"')):])[0]
                return answer, payload.get('usage', {})
            except json.JSONDecodeError:
                pass
    raise ValueError(f'reply without a "{key}" object: ' + text[-300:])


def review(task, patch, files):
    blocks, total = [], 0
    for path, text in files.items():
        shown = clip_patch(text, max(0, REVIEW_FILES_LIMIT - total))
        total += len(shown)
        blocks.append(f'<file path="{path}">\n{shown}\n</file>')
    answer, usage = ask_json(REVIEW.format(repo=task['repo'], statement=task['problem_statement'],
                                           patch=clip_patch(patch, REVIEW_PATCH_LIMIT), files='\n'.join(blocks)),
                             'items')
    return [item for item in answer['items'] if isinstance(item, dict)], usage


def mismatches(report):
    return [item for item in report.get('review_items') or []
            if str(item.get('verdict', 'ok')).strip().lower() != 'ok']


def review_lines(report):
    return [f'Independent review against the request: "{item.get("request", "")}" - '
            f'{str(item.get("verdict", "")).strip().lower()}: {item.get("problem", "")}' for item in mismatches(report)]


def official_tests(env, iid, test_files):
    for name in ('run_script.sh', 'parser.py'):
        sh(['docker', 'cp', str(OFFICIAL / 'run_scripts' / iid / name), f'{env.container_id}:/tmp/sd_{name}'])
    env.execute({'command': 'bash /tmp/sd_run_script.sh ' + shlex.quote(','.join(test_files))
                 + ' > /tmp/sd_stdout.log 2> /tmp/sd_stderr.log; '
                 'python /tmp/sd_parser.py /tmp/sd_stdout.log /tmp/sd_stderr.log /tmp/sd_output.json'},
                timeout=TEST_RUN_TIMEOUT)
    parsed = env.execute({'command': 'cat /tmp/sd_output.json'})
    tests = json.loads(parsed['output'])['tests'] if parsed['returncode'] == 0 else []
    log = env.execute({'command': 'tail -c 2500 /tmp/sd_stdout.log'})['output']
    return {test['name']: test['status'] for test in tests}, log


def prepare():
    official = rows()
    save(RUN / 'tasks.json', {iid: {'instance_id': iid, 'repo': official[iid]['repo'],
                                    'base_commit': official[iid]['base_commit'],
                                    'problem_statement': official[iid]['problem_statement'],
                                    'docker_image': image(official[iid])}
                              for iid in read(DATA / 'tasks.json')})
    config = read(DATA / 'agent_config.json')
    config['model']['model_name'] = 'anthropic/' + model()
    config['model']['model_kwargs']['api_base'] = API
    save(RUN / 'config.json', config)
    print('PREPARED', RUN, flush=True)


def actor(iid, name):
    os.environ['MSWEA_MODEL_RETRY_STOP_AFTER_ATTEMPT'] = '10'
    import litellm
    from minisweagent.agents.default import DefaultAgent
    from minisweagent.environments.docker import DockerEnvironment
    from minisweagent.models.litellm_model import LitellmModel

    arm, attempt = name.rsplit('_', 1)
    task = read(RUN / 'tasks.json')[iid]
    config = read(RUN / 'config.json')
    folder = RUN / 'runs' / iid / name
    folder.mkdir(parents=True, exist_ok=True)
    base = task['base_commit']
    env_config = dict(config['environment'], image=read(RUN / 'runs' / iid / 'image.json')['Id'])
    notes = read(SKILLS)[iid]['block'] if arm == 'skills' else ''
    wall_limit = config['agent']['wall_time_limit_seconds']
    start = time.monotonic()

    def validate(agent_env, patch, number):
        report = {'round': number, 'problems': [], 'checks': [], 'regressions': [], 'static_errors': []}
        plan, issues = parse_plan(DockerEnvironment.execute(
            agent_env, {'command': 'cat /tmp/skill_dreaming_validation.json'})['output'])
        report['problems'] += issues
        clean, reference = DockerEnvironment(**env_config), DockerEnvironment(**env_config)
        clean.execute({'command': git_isolation_command(base)}, timeout=900)
        (folder / f'candidate_{number}.patch').write_text(patch)
        sh(['docker', 'cp', str(folder / f'candidate_{number}.patch'), clean.container_id + ':/tmp/sd.patch'])
        applied = clean.execute({'command': 'git apply -v --whitespace=nowarn /tmp/sd.patch'})
        if applied['returncode'] or not patch.strip():
            report['problems'].append('The patch is empty or does not apply to the clean base: '
                                      + applied['output'][-1500:])
            clean.cleanup()
            reference.cleanup()
            return report
        changed = patch_files(patch)
        files = {}
        for changed_file in changed:
            after = clean.execute({'command': 'cat -- ' + shlex.quote(changed_file)})
            if after['returncode'] == 0:
                files[changed_file] = after['output']
        reviewer = ThreadPoolExecutor(1)
        reviewing = reviewer.submit(review, task, patch, files)
        for changed_file in [path for path in files if path.endswith('.py')]:
            before = clean.execute({'command': 'git show ' + shlex.quote(base + ':' + changed_file)})
            report['static_errors'] += [{'file': changed_file, **finding} for finding in new_static_findings(
                before['output'] if before['returncode'] == 0 else '', files[changed_file], changed_file)]
        for number_check, item in enumerate(plan, 1):
            result = clean.execute({'command': guarded_command(item['command'])}, timeout=CHECK_TIMEOUT)
            unpatched = reference.execute({'command': guarded_command(item['command'])}, timeout=CHECK_TIMEOUT)
            report['checks'].append({'requirement': item['requirement'], 'command': item['command'],
                                     'returncode': result['returncode'],
                                     'returncode_without_patch': unpatched['returncode'],
                                     'output': clip_output(result['output'], 2500)})
            if result['returncode']:
                report['problems'].append(f'Validation command {number_check} failed with exit code '
                                          f'{result["returncode"]}.')
        if plan and not any(check['returncode_without_patch'] for check in report['checks']):
            report['problems'].append('Every validation command also passes on the unpatched base repository, so '
                                      'none of them checks the requested change. Include a check that fails '
                                      'without your patch and passes with it.')
        tracked = clean.execute({'command': 'git ls-files'})['output'].splitlines()
        test_files = select_tests(changed, tracked, patch)
        if test_files:
            candidate, log = official_tests(clean, iid, test_files)
            if any(status != 'PASSED' for status in candidate.values()):
                baseline, _ = official_tests(reference, iid, test_files)
                broken = sorted(name for name, status in baseline.items()
                                if status == 'PASSED' and candidate.get(name) != 'PASSED')
                if broken:
                    report['regressions'].append({'test_files': test_files, 'tests': broken[:30],
                                                  'broken': len(broken), 'output': log})
                    report['problems'].append('Existing tests pass at the base but fail with the patch: '
                                              + ', '.join(broken[:10]))
        if report['static_errors']:
            report['problems'].append('New undefined names: ' + '; '.join(
                f'{item["file"]}:{item["line"]} {item["message"]}' for item in report['static_errors'][:10]))
        clean.cleanup()
        reference.cleanup()
        report['review_items'], report['review_usage'] = reviewing.result()
        reviewer.shutdown()
        return report

    class Env(DockerEnvironment):
        def __init__(self, **kwargs):
            self.reports = []
            super().__init__(**kwargs)

        def execute(self, action, cwd='', *, timeout=None):
            self.command = action.get('command', '')
            response = super().execute(dict(action, command=guarded_command(self.command)), cwd, timeout=timeout)
            response['output'] = clip_output(response.get('output', ''))
            return response

        def _check_finished(self, output):
            patch = submission_from_output(output)
            named = re.search(r'\bcat\s+([^\s|;&>]+)', self.command) if patch is not None else None
            if named:
                patch = DockerEnvironment.execute(self, {'command': 'cat ' + named.group(1)})['output']
                output['output'] = SUBMISSION_MARKER + '\n' + patch
            if patch is None or len(self.reports) >= 3 or time.monotonic() - start > wall_limit - 600:
                return super()._check_finished(output)
            report = validate(self, patch, len(self.reports) + 1)
            report['patch'] = patch
            self.reports.append(report)
            save(folder / 'validation.json', self.reports)
            problems = report['problems'] + review_lines(report)
            if problems and len(self.reports) <= 2:
                details = {key: report[key] for key in ('checks', 'regressions', 'static_errors')}
                output['output'] = FEEDBACK.format(problems='\n'.join('- ' + p for p in problems),
                                                   details=json.dumps(details, ensure_ascii=False))
                output['returncode'] = 0
                return None
            return super()._check_finished(output)

    class Model(LitellmModel):
        abort_exceptions = [error for error in LitellmModel.abort_exceptions
                            if error is not litellm.exceptions.AuthenticationError]

        def _query(self, messages, **kwargs):
            for _ in range(3):
                response = super()._query(messages, **kwargs)
                if response.choices[0].finish_reason != 'content_filter':
                    break
                self.filtered = getattr(self, 'filtered', 0) + 1
            return response

    result = {'instance_id': iid, 'arm': arm, 'attempt': int(attempt), 'repo': task['repo'], 'notes_chars': len(notes)}
    env = Env(**env_config)
    env.execute({'command': git_isolation_command(base)}, timeout=900)
    model_client = Model(**config['model'])
    agent = DefaultAgent(model_client, env, **dict(config['agent'], output_path=folder / 'trajectory.json'))
    try:
        output = agent.run(task['problem_statement'], skills=notes)
        result.update(exit_status=output.get('exit_status'), patch=output.get('submission') or '')
    except Exception as exc:
        result.update(exit_status=type(exc).__name__, patch='', error=traceback.format_exc()[-3000:])
    if result['exit_status'] != 'Submitted' and env.reports:
        result['patch'] = env.reports[-1]['patch']
        result['patch_from_last_candidate'] = True
    usage = Counter()
    for message in agent.messages:
        response = message.get('extra', {}).get('response')
        if isinstance(response, dict):
            usage['responses'] += 1
            for key, value in (response.get('usage') or {}).items():
                if isinstance(value, (int, float)):
                    usage[key] += value
    review_usage = Counter()
    for report in env.reports:
        review_usage['calls'] += 'review_usage' in report
        review_usage.update({key: value for key, value in report.get('review_usage', {}).items()
                             if isinstance(value, (int, float))})
    result.update(api_calls=agent.n_calls, wall_seconds=round(time.monotonic() - start, 1),
                  usage=dict(usage), review_usage=dict(review_usage),
                  feedback_rounds=sum(bool(r['problems'] or mismatches(r)) for r in env.reports[:2]),
                  review_flagged_rounds=sum(bool(mismatches(r)) for r in env.reports[:2]),
                  submissions=len(env.reports), content_filter_resamples=getattr(model_client, 'filtered', 0))
    save(folder / 'result.json', result)
    env.cleanup()
    print('ACTOR_DONE', iid, name, result['exit_status'], len(result['patch']), flush=True)


def grade(iid, name):
    return evaluate(iid, name, read(RUN / 'runs' / iid / name / 'result.json')['patch'], RUN / 'evaluations')


def candidate(folder):
    folder = Path(folder)
    result = read(folder / 'result.json')
    patch = result.get('patch') or ''
    rounds = read(folder / 'validation.json') if (folder / 'validation.json').exists() else []
    last = rounds[-1] if rounds else None
    for report in rounds:
        if report.get('patch') == patch:
            last = report
    return {'name': folder.name, 'patch': patch, 'exit': result['exit_status'],
            'submissions': result.get('submissions'), 'report': last}


def checks_text(c):
    report = c['report']
    lines = [f'exit status: {c["exit"]}; submissions: {c["submissions"]}']
    if report is None:
        return '\n'.join(lines + ['no validation report (the agent never submitted through the check)'])
    checks = report['checks']
    lines.append(f"agent's validation commands: {len(checks)}; pass with the patch: "
                 f"{sum(ch.get('returncode') == 0 for ch in checks)}; fail without the patch: "
                 f"{sum(ch.get('returncode_without_patch') not in (0, None) for ch in checks)}")
    broken = sum(r.get('broken', 0) for r in report['regressions'])
    files = sorted({f for r in report['regressions'] for f in r.get('test_files', [])})
    lines.append(f'nearby existing tests broken by the patch: {broken}' + (f' (in {", ".join(files)})' if files else ''))
    lines.append('problems reported: ' + ('; '.join(report['problems'])[:800] if report['problems'] else 'none'))
    if 'review_items' in report:
        lines.append('independent review against the task: '
                     + ('; '.join(review_lines(report))[:1500] if mismatches(report) else 'no mismatches found'))
    return '\n'.join(lines)


def judge(key, task, cands):
    options = []
    for c in cands:
        if c['patch'].strip() and all(c['patch'] != o['patch'] for o in options):
            options.append(c)
    record = {'members': [c['name'] for c in cands], 'distinct': len(options), 'votes': []}
    if len(options) <= 1:
        record['chosen'] = options[0]['name'] if options else cands[0]['name']
        return record
    for vote in range(VOTES):
        order = list(range(len(options)))
        random.Random(hashlib.sha256(f'{key}|{vote}'.encode()).hexdigest()).shuffle(order)
        blocks = [f'<candidate id="{letter}">\n<checks>\n{checks_text(options[index])}\n</checks>\n'
                  f'<patch>\n{clip_patch(options[index]["patch"], JUDGE_PATCH_LIMIT)}\n</patch>\n</candidate>'
                  for letter, index in zip(LETTERS, order)]
        prompt = JUDGE.format(repo=task['repo'], statement=task['problem_statement'], candidates='\n\n'.join(blocks))
        for _ in range(3):
            answer, usage = ask_json(prompt, 'choice')
            letter = re.sub(r'(?i)candidate', '', str(answer['choice'])).strip().upper()[:1]
            if letter and letter in LETTERS[:len(options)]:
                break
        else:
            raise ValueError(f'judge chose {answer["choice"]!r} among {len(options)} candidates')
        record['votes'].append({'order': [options[i]['name'] for i in order], 'choice': letter,
                                'chosen': options[order[LETTERS.index(letter)]]['name'],
                                'reason': answer.get('reason'), 'usage': usage})
    counts = Counter(vote['chosen'] for vote in record['votes'])
    record['chosen'] = next(vote['chosen'] for vote in record['votes'] if counts[vote['chosen']] == max(counts.values()))
    return record


def select(iid, pool):
    path = RUN / 'runs' / iid / 'selection' / f'{pool}.json'
    if path.exists():
        return read(path)
    task = read(RUN / 'tasks.json')[iid]
    cands = [candidate(RUN / 'runs' / iid / name) for name in POOLS[pool]]
    outcomes = {read(RUN / 'evaluations' / iid / name / 'result.json')['resolved'] for name in POOLS[pool]}
    if len(outcomes) == 1:
        record = {'members': POOLS[pool], 'judged': False, 'chosen': POOLS[pool][0], 'votes': []}
    else:
        record = {**judge(f'{iid}|{pool}', task, cands), 'judged': True}
    save(path, record)
    return record


def pair(iid):
    if (RUN / 'STOP').exists():
        return
    task = read(RUN / 'tasks.json')[iid]
    folder = RUN / 'runs' / iid
    folder.mkdir(parents=True, exist_ok=True)
    pulled = sh(['docker', 'pull', task['docker_image']], 1800)
    (folder / 'image_pull.log').write_text(pulled.stdout + pulled.stderr)
    docker_image = json.loads(sh(['docker', 'image', 'inspect', task['docker_image']]).stdout)[0]
    save(folder / 'image.json', {'Id': docker_image['Id'], 'Size': docker_image['Size']})
    processes = []
    for name in NAMES:
        if not (folder / name / 'result.json').exists():
            log = (folder / (name + '.log')).open('ab')
            processes.append(subprocess.Popen([sys.executable, '-u', __file__, 'actor', '--iid', iid, '--name', name],
                                              cwd=HOME, stdin=subprocess.DEVNULL,
                                              stdout=log, stderr=subprocess.STDOUT))
    for process in processes:
        process.wait()
    with ThreadPoolExecutor(3) as graders:
        list(graders.map(lambda name: grade(iid, name), NAMES))
    sh(['docker', 'image', 'rm', '-f', task['docker_image']], 900)
    with ThreadPoolExecutor(len(POOLS)) as judges:
        list(judges.map(lambda pool: select(iid, pool), POOLS))
    save(folder / 'completed.json', {'utc': now()})


def summarize():
    tasks = read(RUN / 'tasks.json')
    skills = read(SKILLS)
    per_task = []
    for iid in sorted(tasks):
        folder = RUN / 'runs' / iid
        if (folder / 'completed.json').exists():
            per_task.append({'instance_id': iid, 'repo': tasks[iid]['repo'], 'injected': bool(skills[iid]['block']),
                             'resolved': {name: bool(read(RUN / 'evaluations' / iid / name / 'result.json')['resolved'])
                                          for name in NAMES},
                             'chosen': {pool: read(folder / 'selection' / f'{pool}.json')['chosen'] for pool in POOLS}})
    accounting = {}
    for arm in ARMS:
        statuses, usage, review_usage = Counter(), Counter(), Counter()
        for iid in tasks:
            for n in range(1, ATTEMPTS + 1):
                path = RUN / 'runs' / iid / f'{arm}_{n}' / 'result.json'
                if path.exists():
                    result = read(path)
                    statuses[result['exit_status']] += 1
                    usage.update(result.get('usage', {}))
                    review_usage.update(result.get('review_usage', {}))
                    usage['actor_wall_seconds'] += result['wall_seconds']
                    usage['feedback_rounds'] += result['feedback_rounds']
                    usage['review_flagged_rounds'] += result['review_flagged_rounds']
        accounting[arm] = {'exit_statuses': dict(statuses), 'usage': dict(usage), 'review_usage': dict(review_usage)}
    judge_usage = Counter()
    for iid in tasks:
        for pool in POOLS:
            path = RUN / 'runs' / iid / 'selection' / f'{pool}.json'
            if path.exists():
                for vote in read(path)['votes']:
                    judge_usage['calls'] += 1
                    judge_usage.update({k: v for k, v in vote['usage'].items() if isinstance(v, (int, float))})
    accounting['judge'] = dict(judge_usage)
    save(RUN / 'summary.json', {'per_task': per_task, 'accounting': accounting, 'utc': now()})


def run(workers, only):
    ids = sorted(read(RUN / 'tasks.json'))
    random.Random(42).shuffle(ids)
    wanted = set(read(only)) if only else set(ids)
    ids = [iid for iid in ids if iid in wanted and not (RUN / 'runs' / iid / 'completed.json').exists()]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(pair, iid): iid for iid in ids}
        for future in as_completed(futures):
            iid = futures[future]
            try:
                future.result()
                print('PAIR_DONE' if (RUN / 'runs' / iid / 'completed.json').exists() else 'PAIR_SKIPPED',
                      iid, now(), flush=True)
            except Exception:
                print('PAIR_FAILED', iid, traceback.format_exc(), flush=True)
            summarize()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['prepare', 'actor', 'pair', 'run', 'summarize'])
    parser.add_argument('--iid')
    parser.add_argument('--name', choices=NAMES)
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--only', help='JSON list of instance ids to run (default: all tasks)')
    args = parser.parse_args()
    if args.action == 'actor':
        actor(args.iid, args.name)
    elif args.action == 'pair':
        pair(args.iid)
        summarize()
    elif args.action == 'run':
        run(args.workers, args.only)
    else:
        {'prepare': prepare, 'summarize': summarize}[args.action]()
