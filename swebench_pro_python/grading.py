import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
import functools
import hashlib
import importlib.util
import json
import subprocess
import sys
import time

from common import DATA, OFFICIAL, RUN, read, save

DATASET = OFFICIAL / 'helper_code' / 'sweap_eval_full_v2.jsonl'
APPLY = 'git apply -v /workspace/patch.diff'
GUARDED_APPLY = (APPLY + '\nSD_APPLY_RC=$?\nprintf "%s" "$SD_APPLY_RC" > /workspace/apply_rc\n'
                 'if [ "$SD_APPLY_RC" -ne 0 ]; then exit 91; fi')


def command(args, timeout=120):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


@functools.cache
def rows():
    return {row['instance_id']: row for row in map(json.loads, DATASET.read_text().splitlines())}


def image(row):
    return 'jefzda/sweap-images:' + row['image_name'].split('sweap-images/', 1)[1].replace(':', '-', 1)[:128]


@functools.cache
def harness():
    sys.path.insert(0, str(OFFICIAL))
    spec = importlib.util.spec_from_file_location('official_pro_eval', OFFICIAL / 'swe_bench_pro_eval.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules['official_pro_eval'] = module
    spec.loader.exec_module(module)
    module.load_base_docker = lambda uid: (OFFICIAL / 'dockerfiles/base_dockerfile' / uid / 'Dockerfile').read_text()
    module.instance_docker = lambda uid: (OFFICIAL / 'dockerfiles/instance_dockerfile' / uid / 'Dockerfile').read_text()
    return module


def tests(value):
    return set(ast.literal_eval(value) if isinstance(value, str) else value)


def evaluate(iid, name, patch, root):
    target = root / iid / name
    if (target / 'result.json').exists():
        return read(target / 'result.json')
    target.mkdir(parents=True, exist_ok=True)
    row = rows()[iid]
    files, entry = harness().assemble_workspace_files(iid, str(OFFICIAL / 'run_scripts'), patch, row)
    files['entryscript.sh'] = entry.replace(APPLY, GUARDED_APPLY)
    for file_name, content in files.items():
        (target / file_name).write_text(content)
    container = 'sd-eval-' + hashlib.sha256((iid + name).encode()).hexdigest()[:16]
    start = time.monotonic()
    try:
        command(['docker', 'create', '--name', container, '--entrypoint', '/bin/bash', '-v', '/workspace', image(row),
                 '-c', 'bash /workspace/entryscript.sh'], 300)
        created = time.monotonic()
        command(['docker', 'cp', str(target) + '/.', container + ':/workspace/'], 300)
        command(['docker', 'start', container], 300)
        status = int(command(['docker', 'wait', container], max(1, 1200 - (time.monotonic() - created))).stdout.strip())
        command(['docker', 'cp', container + ':/workspace/.', str(target)], 300)
        logs = command(['docker', 'logs', container], 300)
        (target / 'container.log').write_text(logs.stdout + logs.stderr)
    except subprocess.TimeoutExpired:
        status = -1
    finally:
        command(['docker', 'rm', '-fv', container], 300)
    parsed = read(target / 'output.json') if (target / 'output.json').exists() else None
    f2p, p2p = tests(row['FAIL_TO_PASS']), tests(row['PASS_TO_PASS'])
    found = (parsed or {}).get('tests', [])
    passed = {test['name'] for test in found if test['status'] == 'PASSED'}
    applied = (target / 'apply_rc').exists() and (target / 'apply_rc').read_text() == '0'
    result = {'instance_id': iid, 'arm': name, 'container_exit': status, 'patch_applied': applied,
              'wall_seconds': round(time.monotonic() - start, 3), 'parsed': parsed, 'n_parsed': len(found),
              'f2p_total': len(f2p), 'p2p_total': len(p2p), 'f2p_pass': len(f2p & passed), 'p2p_pass': len(p2p & passed),
              'missing_f2p': sorted(f2p - passed), 'missing_p2p': sorted(p2p - passed),
              'resolved': bool(applied and found and f2p and (f2p | p2p) <= passed),
              'official_subset_pass': bool(parsed is not None and (f2p | p2p) <= passed)}
    save(target / 'result.json', result)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('predictions', help='JSON list of {"instance_id", "patch", "prefix"}')
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args()
    predictions = read(args.predictions)
    invalid = read(DATA / 'invalid_tasks.json')
    with ThreadPoolExecutor(args.workers) as pool:
        results = list(pool.map(lambda p: evaluate(p['instance_id'], p['prefix'], p['patch'], RUN / 'grading'),
                                predictions))
    resolved = {result['instance_id']: result['resolved'] for result in results}
    valid = [iid for iid in resolved if iid not in invalid]
    print(json.dumps({'tasks': len(resolved), 'resolved': sum(resolved.values()),
                      'valid_tasks': len(valid), 'valid_resolved': sum(resolved[iid] for iid in valid)}))


if __name__ == '__main__':
    main()
