import ast
import json
import re
import shlex

OUTPUT_LIMIT = 32768
SUBMISSION_MARKER = 'COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT'


def clip_output(text, limit=OUTPUT_LIMIT):
    if len(text) <= limit:
        return text
    notice = '\n[OUTPUT TRUNCATED: narrow the query; full raw output is retained in the run log.]\n'
    available = limit - len(notice)
    head = available * 3 // 4
    tail = available - head
    return text[:head] + notice + text[-tail:]


def guarded_command(command):
    trap = "trap 'sd_rc=$?; printf \"\\n[SD_COMMAND_FAILURE] exit=%s\\n\" \"$sd_rc\" >&2' ERR"
    return 'bash -o pipefail -c ' + shlex.quote('set -E; ' + trap + '\n' + command)


def submission_from_output(output):
    lines = output.get('output', '').lstrip().splitlines(keepends=True)
    if output.get('returncode') == 0 and lines and lines[0].strip() == SUBMISSION_MARKER:
        return ''.join(lines[1:])
    return None


def parse_plan(text):
    try:
        obj = json.loads(text)
    except (TypeError, ValueError):
        return [], ['Missing or invalid /tmp/skill_dreaming_validation.json.']
    commands = obj.get('commands') if isinstance(obj, dict) else None
    if not isinstance(commands, list) or not 1 <= len(commands) <= 3:
        return [], ['Provide one to three meaningful public validation commands.']
    for item in commands:
        if not isinstance(item, dict) or not isinstance(item.get('command'), str) or not isinstance(item.get('requirement'), str):
            return [], ['Each check needs command and requirement strings.']
        if not item['requirement'].strip() or not 1 <= len(item['command']) <= 4000:
            return [], ['A validation command or requirement is empty or too long.']
        if re.fullmatch(r'\s*(?:true|echo\b[^;]*|printf\b[^;]*)\s*', item['command']):
            return [], ['Use a behavioral check, not an unconditional success command.']
    return commands, []


def static_findings(source, filename):
    from pyflakes.checker import Checker
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as error:
        return [{'kind': 'SyntaxError', 'line': error.lineno, 'message': error.msg,
                 'key': ['SyntaxError', error.msg, (error.text or '').strip()]}]
    lines = source.splitlines()
    findings = []
    for message in Checker(tree, filename=filename).messages:
        kind = type(message).__name__
        if kind not in ('UndefinedName', 'UndefinedLocal'):
            continue
        args = [str(v) for v in message.message_args]
        code = lines[message.lineno - 1].strip() if 0 < message.lineno <= len(lines) else ''
        findings.append({'kind': kind, 'line': message.lineno,
                         'message': message.message % message.message_args,
                         'key': [kind, args, code]})
    return findings


def new_static_findings(before, after, filename):
    old = {json.dumps(x['key']) for x in static_findings(before, filename)}
    return [x for x in static_findings(after, filename) if json.dumps(x['key']) not in old]


def git_isolation_command(base):
    program = '''import json, pathlib, subprocess
base = BASE
def git(*args):
    return subprocess.check_output(['git', *args], text=True).strip()
assert git('rev-parse', 'HEAD') == base
all_refs = set(git('for-each-ref', '--format=%(refname)').splitlines())
ancestor_refs = set(git('for-each-ref', '--merged=' + base, '--format=%(refname)').splitlines())
removed = sorted(all_refs - ancestor_refs)
if removed:
    subprocess.run(['git', 'update-ref', '--no-deref', '--stdin'], input=''.join('delete ' + ref + '\\n' for ref in removed),
                   text=True, check=True)
for name in ('ORIG_HEAD', 'FETCH_HEAD', 'MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD'):
    path = pathlib.Path(git('rev-parse', '--git-path', name))
    if path.is_file(): path.unlink()
subprocess.run(['git', 'reflog', 'expire', '--expire=all', '--all'], check=True)
subprocess.run(['git', '-c', 'gc.auto=0', '-c', 'pack.threads=2', 'gc', '--prune=now', '--quiet'], check=True)
assert git('rev-parse', 'HEAD') == base
print(json.dumps({'base': base, 'removed_nonancestor_refs': removed, 'reflogs_expired': True}))
'''.replace('BASE', repr(base), 1)
    return 'python -c ' + shlex.quote(program)
