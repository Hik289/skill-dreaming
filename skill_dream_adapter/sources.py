from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol, Sequence

from .records import (Change, ChangedFile, Comment, Commit, Conversation, MergedPullRequest, PullRequestState,
                      PullRequestText, RepositoryInfo, Review, Thread, load)

FILE_HEADER = re.compile(r'^diff --git a/(?P<old>.+?) b/(?P<new>.+?)$')


class Unavailable(Exception):
    def __init__(self, reason, *, temporary=True):
        super().__init__(reason)
        self.temporary = temporary


class PullRequestSource(Protocol):
    def repository(self, checkout: str) -> RepositoryInfo: ...

    def merged_since(self, checkout: str, default_branch: str, since: float, limit: int,
                     read: frozenset = frozenset()) -> list[MergedPullRequest]: ...

    def texts(self, checkout: str, numbers: Sequence[int]) -> dict[int, PullRequestText]: ...

    def read(self, checkout: str, number: int) -> Change: ...

    def conversation(self, checkout: str, number: int) -> Conversation: ...

    def state(self, checkout: str, number: int) -> PullRequestState: ...


def split_patch(patch):
    parts = []
    for line in patch.splitlines():
        header = FILE_HEADER.match(line)
        if header:
            parts.append((header.group('new'), [line]))
            continue
        if not parts:
            continue
        path, lines = parts[-1]
        lines.append(line)
        if line == '+++ /dev/null':
            old = FILE_HEADER.match(lines[0])
            parts[-1] = (old.group('old') if old else path, lines)
    return {path: '\n'.join(lines) for path, lines in parts}


def budgeted(paths, patches, budget):
    files, left, truncated = [], budget, False
    for path in paths:
        patch = patches.get(path, '')
        if len(patch) <= left:
            left -= len(patch)
        else:
            patch, truncated = '', True
        files.append(ChangedFile(path=path, patch=patch))
    return files, truncated


def epoch(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value or '').strip()
    if not text:
        return 0.0
    moment = datetime.fromisoformat(text.replace('Z', '+00:00'))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def iso(seconds):
    return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def login(value):
    if isinstance(value, dict):
        return str(value.get('login') or value.get('name') or '')
    return str(value or '')


class StaticPullRequests:
    def __init__(self, repository, pull_requests=(), *, default_branch='main', host='github.com', patch_chars=60000):
        self.info = RepositoryInfo(owner_repo=repository, default_branch=default_branch, host=host)
        self.patch_chars = patch_chars
        self.items = {}
        for item in pull_requests:
            self.add(item)

    @classmethod
    def from_jsonl(cls, path, repository, **options):
        lines = Path(path).expanduser().read_text(encoding='utf-8').splitlines()
        return cls(repository, [json.loads(line) for line in lines if line.strip()], **options)

    def add(self, item):
        number = int(item['number'])
        self.items[number] = {**item, 'number': number}
        return self

    def set_state(self, number, state, *, draft=False, merged_at=0.0):
        item = self.items.setdefault(int(number), {'number': int(number)})
        item['state'], item['draft'] = str(state).upper(), draft
        if merged_at:
            item['merged_at'] = merged_at
        return self

    def repository(self, checkout):
        return self.info

    def merged_since(self, checkout, default_branch, since, limit, read=frozenset()):
        merged = []
        for item in self.items.values():
            when = epoch(item.get('merged_at'))
            if not when or when < since or item['number'] in read:
                continue
            if item.get('base', default_branch) != default_branch:
                continue
            merged.append(MergedPullRequest(
                number=item['number'],
                title=str(item.get('title') or ''),
                author=login(item.get('author')),
                head_ref=str(item.get('head_ref') or ''),
                head_sha=str(item.get('head_sha') or ''),
                merge_sha=str(item.get('merge_sha') or ''),
                merged_at=when,
                url=str(item.get('url') or ''),
            ))
        return sorted(merged, key=lambda pr: (pr.merged_at, pr.number))[:limit]

    def texts(self, checkout, numbers):
        found = {}
        for number in numbers:
            item = self.items.get(int(number))
            if item is not None:
                found[int(number)] = PullRequestText(
                    body=str(item.get('body') or ''),
                    commits=[commit.subject for commit in self._commits(item)],
                    labels=[str(label.get('name', '') if isinstance(label, dict) else label)
                            for label in item.get('labels') or []],
                )
        return found

    def read(self, checkout, number):
        item = self._item(number)
        patches = split_patch(item['diff']) if item.get('diff') else {}
        paths = []
        for entry in item.get('files') or [{'path': path} for path in patches]:
            path = entry if isinstance(entry, str) else str(entry.get('path', ''))
            if isinstance(entry, dict) and entry.get('patch'):
                patches.setdefault(path, str(entry['patch']))
            paths.append(path)
        files, truncated = budgeted(paths, patches, self.patch_chars)
        return Change(title=str(item.get('title') or ''), body=str(item.get('body') or ''), files=files,
                      commits=self._commits(item), patch_truncated=truncated)

    def conversation(self, checkout, number):
        item = self._item(number)
        return Conversation(
            reviews=[load(Review, {**review, 'author': login(review.get('author'))})
                     for review in item.get('reviews') or []],
            threads=[load(Thread, {**thread, 'comments': [{**comment, 'author': login(comment.get('author'))}
                                                          for comment in thread.get('comments') or []]})
                     for thread in item.get('threads') or []],
            comments=[load(Comment, {**comment, 'author': login(comment.get('author'))})
                      for comment in item.get('comments') or []],
        )

    def state(self, checkout, number):
        item = self._item(number)
        merged_at = epoch(item.get('merged_at'))
        state = str(item.get('state') or ('MERGED' if merged_at else 'OPEN')).upper()
        return PullRequestState(state=state, draft=bool(item.get('draft')), merged_at=merged_at)

    def _item(self, number):
        item = self.items.get(int(number))
        if item is None:
            raise KeyError(f'no pull request #{number}')
        return item

    def _commits(self, item):
        commits = []
        for commit in item.get('commits') or []:
            if isinstance(commit, dict):
                commits.append(Commit(sha=str(commit.get('sha') or ''), subject=str(commit.get('subject') or '')))
            else:
                commits.append(Commit(subject=str(commit).splitlines()[0] if str(commit) else ''))
        return commits
