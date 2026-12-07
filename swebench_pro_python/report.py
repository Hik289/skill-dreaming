import argparse
import math

from common import DATA, read
from runner import ARMS, NAMES, POOLS

COMPARISONS = (
    ('skills_k6 vs base_k6', 'skills_k6', 'base_k6'),
    ('skills_k6 vs plain', 'skills_k6', 'plain'),
    ('skills_k6 vs skills (3 attempts)', 'skills_k6', 'skills'),
    ('base_k6 vs base (3 attempts)', 'base_k6', 'base'),
    ('mixed_k6 vs skills (3 attempts)', 'mixed_k6', 'skills'),
    ('skills attempts 4-6 vs 1-3 (any passes)', 'skills_any_4_6', 'skills_any_1_3'),
)


def mcnemar(only_left, only_right):
    n, k = only_left + only_right, min(only_left, only_right)
    return 1.0 if n == 0 else min(1.0, 2 * sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n)


def outcomes(row):
    values = {pool: row['resolved'][row['chosen'][pool]] for pool in POOLS}
    values['skills_any_1_3'] = any(row['resolved'][f'skills_{n}'] for n in (1, 2, 3))
    values['skills_any_4_6'] = any(row['resolved'][f'skills_{n}'] for n in (4, 5, 6))
    if 'plain' in row:
        values['plain'] = row['plain']
    return values


def numbers(summary):
    invalid = set(read(DATA / 'invalid_tasks.json'))
    rows = [(row, outcomes(row)) for row in summary['per_task']]
    subsets = {'all': rows, 'valid': [(row, values) for row, values in rows if row['instance_id'] not in invalid]}
    result = {}
    for label, subset in subsets.items():
        part = {'n': len(subset),
                'attempts': {name: sum(row['resolved'][name] for row, _ in subset) for name in NAMES},
                'mean': {f'{arm}_1_{k}': sum(row['resolved'][f'{arm}_{n}'] for row, _ in subset for n in range(1, k + 1)) / k
                         for arm in ARMS for k in (3, 6)},
                'selected': {pool: sum(values[pool] for _, values in subset) for pool in POOLS},
                'oracle': {pool: sum(any(row['resolved'][name] for name in POOLS[pool]) for row, _ in subset)
                           for pool in POOLS},
                'paired': {}}
        if all('plain' in values for _, values in subset):
            part['plain'] = sum(values['plain'] for _, values in subset)
        for name, left, right in COMPARISONS:
            if all(left in values and right in values for _, values in subset):
                only_left = sum(values[left] and not values[right] for _, values in subset)
                only_right = sum(values[right] and not values[left] for _, values in subset)
                part['paired'][name] = {'left': sum(values[left] for _, values in subset),
                                        'right': sum(values[right] for _, values in subset),
                                        'only_left': only_left, 'only_right': only_right,
                                        'p': mcnemar(only_left, only_right)}
        result[label] = part
    result['by_repo'] = {repo: {pool: sum(values[pool] for row, values in rows if row['repo'] == repo)
                                for pool in ('skills_k6', 'base_k6', 'mixed_k6', 'skills', 'base')}
                         | {'n': sum(row['repo'] == repo for row, _ in rows)}
                         for repo in sorted({row['repo'] for row, _ in rows})}
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('summary', nargs='?', default=str(DATA / 'results.json'),
                        help='data/results.json or the summary.json written by runner.py')
    args = parser.parse_args()
    summary = read(args.summary)
    result = numbers(summary)
    for label in ('valid', 'all'):
        part = result[label]
        n = part['n']
        print(f'--- {label} tasks (n={n})')
        print('  attempts: ' + '  '.join(f'{name} {count}' for name, count in part['attempts'].items()))
        for name, mean in part['mean'].items():
            print(f'  mean {name:12s} {mean:6.1f} {mean / n:6.1%}')
        for pool in POOLS:
            selected, oracle = part['selected'][pool], part['oracle'][pool]
            print(f'  pool {pool:9s} selected {selected:3d} {selected / n:6.1%}   oracle {oracle:3d} {oracle / n:6.1%}')
        if 'plain' in part:
            print(f'  plain mini-swe-agent, one attempt: {part["plain"]} {part["plain"] / n:6.1%}')
        for name, pair in part['paired'].items():
            print(f'  {name:42s} {pair["left"]:3d} vs {pair["right"]:3d}  only {pair["only_left"]:2d} vs '
                  f'{pair["only_right"]:2d}  p={pair["p"]:.3f}')
    print('--- by repository (all tasks)')
    for repo, counts in result['by_repo'].items():
        print(f'  {repo:30s} ' + '  '.join(f'{key} {value}' for key, value in counts.items()))
    if 'accounting' in summary:
        accounting = summary['accounting']
        for arm in ARMS:
            usage, review_usage = accounting[arm]['usage'], accounting[arm]['review_usage']
            print(f'--- {arm}: exits {accounting[arm]["exit_statuses"]}, agent calls {usage.get("responses", 0)}, '
                  f'prompt tokens {usage.get("prompt_tokens", 0) / 1e6:.0f}M, output tokens '
                  f'{usage.get("completion_tokens", 0) / 1e6:.1f}M, review calls {review_usage.get("calls", 0)}')
        judge = accounting['judge']
        print(f'--- judge: calls {judge.get("calls", 0)}, input tokens {judge.get("input_tokens", 0) / 1e6:.1f}M')


if __name__ == '__main__':
    main()
