from __future__ import annotations

import math
import types
import uuid
from dataclasses import dataclass, field, fields, is_dataclass
from enum import Enum
from functools import lru_cache
from typing import Union, get_args, get_origin, get_type_hints


class Op(str, Enum):
    ADD = 'add'
    UPDATE = 'update'
    SPECIALIZE = 'specialize'
    EXTEND = 'extend'
    CONFLICT = 'conflict'
    SUPERSEDE = 'supersede'
    KEEP = 'keep'


class Status(str, Enum):
    CANDIDATE = 'candidate'
    DRAFT = 'draft'
    ACCEPTED = 'accepted'
    PUBLISHED = 'published'
    MERGED = 'merged'


class BatchState(str, Enum):
    UNKNOWN = 'unknown'
    DRAFT = 'draft'
    OPEN = 'open'
    MERGED = 'merged'
    DECLINED = 'declined'


OPS = {op.value: op for op in Op}


def bounded_confidence(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return 0.5
    try:
        number = float(value)
    except ValueError:
        return 0.5
    return min(1.0, max(0.0, number)) if math.isfinite(number) else 0.5


@dataclass
class Relations:
    specializes: str = ''
    extends: str = ''
    supersedes: str = ''
    conflicts_with: list[str] = field(default_factory=list)


@dataclass
class SkillRecord:
    name: str
    when: str
    steps: list[str]
    avoid: list[str] = field(default_factory=list)
    touches: list[str] = field(default_factory=list)
    check: str = ''
    paths: list[str] = field(default_factory=list)
    symbols: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    confidence: float = 0.5
    relations: Relations = field(default_factory=Relations)
    as_of: float = 0.0
    learned_at: float = 0.0
    text_fingerprint: str = ''

    def __post_init__(self):
        self.confidence = bounded_confidence(self.confidence)


@dataclass
class Proposal:
    record: SkillRecord
    op: Op = Op.ADD
    target: str = ''
    reason: str = ''
    supersedes: str = ''


@dataclass
class Decision:
    op: Op
    record: SkillRecord
    target: str = ''
    reason: str = ''
    target_fingerprint: str = ''


@dataclass
class Group:
    repository: str
    kind: str
    why: str = ''
    pull_requests: list[int] = field(default_factory=list)
    read: list[int] = field(default_factory=list)


@dataclass
class Skipped:
    path: str
    reason: str


@dataclass
class Schedule:
    project_id: str
    enabled: bool = False
    interval_hours: int = 24
    read_from: float = 0.0
    last_run: float = 0.0
    cursor: float = 0.0
    distilled: list[str] = field(default_factory=list)


@dataclass
class Run:
    id: str
    project_id: str
    trigger: str = 'manual'
    started: float = 0.0
    finished: float = 0.0
    pull_requests: int = 0
    drafts: int = 0
    candidates: int = 0
    listed: int = 0
    groups: list[Group] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)
    error: str = ''
    read_until: float = 0.0


@dataclass
class Draft:
    id: str
    project_id: str
    record: SkillRecord
    run_id: str = ''
    repository: str = ''
    checkout: str = ''
    fingerprint: str = ''
    support: list[str] = field(default_factory=list)
    status: Status = Status.DRAFT
    batch_id: str = ''
    op: Op = Op.ADD
    target: str = ''
    reason: str = ''
    target_fingerprint: str = ''
    created: float = 0.0


@dataclass
class Batch:
    id: str
    project_id: str
    repository: str = ''
    checkout: str = ''
    staged: str = ''
    branch: str = ''
    draft_ids: list[str] = field(default_factory=list)
    names: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    number: int = 0
    url: str = ''
    state: BatchState = BatchState.UNKNOWN
    checked_at: float = 0.0
    created: float = 0.0


@dataclass
class RepositoryInfo:
    owner_repo: str
    default_branch: str = 'main'
    host: str = 'github.com'


@dataclass
class MergedPullRequest:
    number: int
    title: str = ''
    author: str = ''
    head_ref: str = ''
    head_sha: str = ''
    merge_sha: str = ''
    merged_at: float = 0.0
    url: str = ''


@dataclass
class PullRequestText:
    body: str = ''
    commits: list[str] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)


@dataclass
class ChangedFile:
    path: str
    patch: str = ''


@dataclass
class Commit:
    sha: str = ''
    subject: str = ''


@dataclass
class Change:
    title: str = ''
    body: str = ''
    files: list[ChangedFile] = field(default_factory=list)
    commits: list[Commit] = field(default_factory=list)
    patch_truncated: bool = False


@dataclass
class Review:
    author: str = ''
    state: str = ''
    body: str = ''
    submitted_at: str = ''


@dataclass
class ThreadComment:
    id: int = 0
    author: str = ''
    body: str = ''
    created_at: str = ''


@dataclass
class Thread:
    path: str = ''
    line: int = 0
    diff_hunk: str = ''
    resolved: bool = False
    outdated: bool = False
    comments: list[ThreadComment] = field(default_factory=list)


@dataclass
class Comment:
    author: str = ''
    body: str = ''
    created_at: str = ''


@dataclass
class Conversation:
    reviews: list[Review] = field(default_factory=list)
    threads: list[Thread] = field(default_factory=list)
    comments: list[Comment] = field(default_factory=list)


@dataclass
class PullRequestState:
    state: str = ''
    draft: bool = False
    merged_at: float = 0.0


@dataclass
class LocalEvidence:
    prompts: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class Bundle:
    repository: str
    checkout: str
    pull_request: MergedPullRequest
    change: Change
    conversation: Conversation
    local: LocalEvidence | None = None
    gathered_at: float = 0.0


@dataclass
class ArchivedSkill:
    record: SkillRecord
    reason: str
    replacement: str = ''
    at: float = 0.0


@dataclass
class OperationLine:
    op: str
    skill: str
    target: str = ''
    reason: str = ''
    at: float = 0.0


@dataclass
class PoolChange:
    written: dict[str, SkillRecord] = field(default_factory=dict)
    archived: list[ArchivedSkill] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    log: list[OperationLine] = field(default_factory=list)


@dataclass
class Opened:
    number: int = 0
    url: str = ''
    branch: str = ''
    merged: bool = False


@dataclass
class Delivery:
    names: list[str] = field(default_factory=list)
    context: str = ''
    plugin_dir: str = ''


def new_id(prefix):
    return f'{prefix}_{uuid.uuid4().hex[:16]}'


def unique(items):
    return list(dict.fromkeys(items))


def dump(value):
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: dump(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, dict):
        return {str(key): dump(entry) for key, entry in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [dump(entry) for entry in value]
    return value


def load(cls, data):
    if isinstance(data, cls):
        return data
    if not isinstance(data, dict):
        raise ValueError(f'{cls.__name__} is read from a JSON object')
    hints = _hints(cls)
    return cls(**{item.name: _value(hints[item.name], data[item.name]) for item in fields(cls) if item.name in data})


@lru_cache(maxsize=None)
def _hints(cls):
    return get_type_hints(cls)


def _value(hint, value):
    origin = get_origin(hint)
    if origin is Union or origin is types.UnionType:
        if value is None:
            return None
        hint = next(arg for arg in get_args(hint) if arg is not type(None))
        origin = get_origin(hint)
    if origin is list:
        if value is None:
            return []
        if not isinstance(value, (list, tuple)):
            raise ValueError('expected a list')
        return [_value(get_args(hint)[0], entry) for entry in value]
    if origin is dict:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError('expected an object')
        return {str(key): _value(get_args(hint)[1], entry) for key, entry in value.items()}
    if isinstance(hint, type) and is_dataclass(hint):
        return load(hint, value)
    if isinstance(hint, type) and issubclass(hint, Enum):
        return hint(value)
    if hint is float and isinstance(value, int) and not isinstance(value, bool):
        return float(value)
    return value
