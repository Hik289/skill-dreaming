from pathlib import PurePosixPath
import re

MAX_TEST_FILES = 5


def changed_classes(patch):
    by_file = {}
    for section in re.split(r'(?=^diff --git a/)', patch, flags=re.MULTILINE):
        match = re.match(r'diff --git a/(.*?) b/(.*?)\n', section)
        if not match:
            continue
        classes = set()
        for line in section.splitlines():
            if line.startswith('@@') or (line.startswith('+') and not line.startswith('+++')):
                classes.update(re.findall(r'\bclass\s+([A-Za-z][A-Za-z0-9_]*)', line))
        by_file[match.group(2)] = {name.lower() for name in classes}
    return by_file


def select_tests(changed, tracked, patch, limit=MAX_TEST_FILES):
    sources = sorted({path for path in changed if path.endswith('.py')
                      and not PurePosixPath(path).name.startswith('test_')
                      and not any(part in ('test', 'tests') for part in PurePosixPath(path).parts)})
    tests = sorted({path for path in tracked if path.endswith('.py')
                    and PurePosixPath(path).name.startswith('test_')
                    and any(part in ('test', 'tests') for part in PurePosixPath(path).parts)})
    classes = changed_classes(patch)
    scores = {}
    for source in sources:
        source_path = PurePosixPath(source)
        stem = source_path.stem.lower()
        source_parent = source_path.parent.name.lower()
        symbols = classes.get(source, set())
        for test in tests:
            test_path = PurePosixPath(test)
            test_stem = test_path.stem.lower().removeprefix('test_')
            score = 0
            if test_stem == stem:
                score = 100
            elif test_stem in symbols:
                score = 95
            elif test_stem.endswith('_' + stem):
                score = 90
            if not score:
                continue
            if test_path.parent.name.lower() in (source_parent, stem):
                score += 30
            if 'unit' in test_path.parts or 'units' in test_path.parts:
                score += 10
            if 'integration' in test_path.parts:
                score -= 40
            scores[test] = max(scores.get(test, 0), score)
    return [path for path, score in sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:limit]]
