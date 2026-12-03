from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .pool import one_line
from .records import Opened
from .settings import Layout

PULL_REQUEST_URL = re.compile(r'https?://[^\s)]+/pull/(\d+)')
TREE = 'tree'
OPERATIONS = 'operations.jsonl'
BODY = 'PULL_REQUEST.md'


@dataclass
class PublishRequest:
    checkout: str
    staged: str
    layout: Layout
    branch: str
    title: str
    body_file: str
    removed: list[str] = field(default_factory=list)
    base: str = ''
    repository: str = ''
    host: str = ''
    workdir: str = ''


class Publisher(Protocol):
    def open(self, request: PublishRequest) -> Opened: ...


class FolderPublisher:
    def open(self, request):
        apply_tree(request.staged, request.checkout, request.layout, request.removed)
        return Opened(merged=True)


def apply_tree(staged, destination, layout, removed=()):
    staged, destination = Path(staged), Path(destination)
    for name in removed:
        shutil.rmtree(destination / layout.skills / name, ignore_errors=True)
        (destination / layout.records / f'{name}.json').unlink(missing_ok=True)
    if (staged / TREE).is_dir():
        shutil.copytree(staged / TREE, destination, dirs_exist_ok=True)
    lines = (staged / OPERATIONS).read_text(encoding='utf-8') if (staged / OPERATIONS).is_file() else ''
    if lines.strip():
        log = destination / layout.operations
        log.parent.mkdir(parents=True, exist_ok=True)
        earlier = log.read_text(encoding='utf-8') if log.is_file() else ''
        if earlier and not earlier.endswith('\n'):
            earlier += '\n'
        log.write_text(earlier + lines, encoding='utf-8')


def pull_request_body(change, layout):
    lines = ["Skills learned from this repository's merged pull requests, approved for the team.", '']
    if change.archived:
        lines += [f'Leaving the active skills, each kept with its evidence in `{layout.history}/`:', '']
        for archived in change.archived:
            by = f', replaced by `{archived.replacement}`' if archived.replacement else ''
            lines.append(f'- `{archived.record.name}`: {archived.reason}{by}')
        lines += ['', 'Operations:', '']
    for line in change.log:
        record = change.written.get(line.skill)
        about = f' of `{line.target}`' if line.target and line.target != line.skill else ''
        why = line.reason or (one_line(record.when) if record else '')
        evidence = ', '.join(record.evidence) if record and record.evidence else 'none recorded'
        lines.append(f'- {line.op}{about} `{line.skill}`: {why} (evidence: {evidence})')
    return '\n'.join(lines) + '\n'
