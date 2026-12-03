from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path

from .publish import PULL_REQUEST_URL, apply_tree
from .records import (Change, Comment, Commit, Conversation, MergedPullRequest, Opened, PullRequestState,
                      PullRequestText, RepositoryInfo, Review, Thread, ThreadComment)
from .shell import Runner
from .sources import Unavailable, budgeted, epoch, iso, login, split_patch

QUICK_SECONDS = 60.0
LONG_SECONDS = 180.0
SEARCH_CAP = 1000
REPOSITORY_SECONDS = 600.0
NO_REMOTE = re.compile(r'not a git repository|no git remotes|none of the git remotes|known GitHub host', re.I)
REMOTE_URL = re.compile(r'[:/](?P<repository>(?P<owner>[^/:]+)/[^/]+?)(?:\.git)?/*$')
LIST_FIELDS = 'number,title,author,headRefName,headRefOid,mergeCommit,mergedAt,url'
TEXT_FIELDS = 'body labels(first: 10) { nodes { name } } commits(first: 20) { nodes { commit { messageHeadline } } }'
THREADS_QUERY = '''query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    reviewThreads(first: 100) { nodes { isResolved isOutdated
      comments(first: 100) { nodes {
        databaseId path line originalLine diffHunk body createdAt author { login } } } } } } } }'''


class GitHubCLI:
    def __init__(self, *, gh='gh', runner=None, patch_chars=60000, clock=time.time):
        self.gh = gh
        self.runner = runner or Runner()
        self.patch_chars = patch_chars
        self.clock = clock
        self._known = {}

    def repository(self, checkout):
        cached = self._known.get(checkout)
        if cached is not None and self.clock() - cached[0] < REPOSITORY_SECONDS:
            return cached[1]
        if not Path(checkout).is_dir():
            raise Unavailable(f'{checkout} is not a folder')
        view = self.runner.run([self.gh, 'repo', 'view', '--json', 'nameWithOwner,defaultBranchRef,url'],
                               cwd=checkout, timeout=QUICK_SECONDS)
        if not view.installed:
            raise Unavailable(f'{self.gh} is not installed')
        if not view.ok:
            auth = self.runner.run([self.gh, 'auth', 'status'], cwd=checkout, timeout=QUICK_SECONDS)
            if auth.returncode != 0:
                raise Unavailable(f'{self.gh} is not signed in')
            if NO_REMOTE.search(view.stderr or ''):
                raise Unavailable('no GitHub remote', temporary=False)
            raise Unavailable(f'{self.gh} repo view failed: {view.error_text()[:200]}')
        data = json.loads(view.stdout or '{}')
        host = str(data.get('url', '')).removeprefix('https://').removeprefix('http://').split('/')[0]
        info = RepositoryInfo(owner_repo=data['nameWithOwner'],
                              default_branch=(data.get('defaultBranchRef') or {}).get('name') or 'main',
                              host=host or 'github.com')
        self._known[checkout] = (self.clock(), info)
        return info

    def merged_since(self, checkout, default_branch, since, limit, read=frozenset()):
        landed = {}
        now = self.clock()
        start, end = since, 0.0
        while len(landed) < limit:
            listed = self._merged_between(checkout, default_branch, start, end)
            if len(listed) >= SEARCH_CAP and (end or now) - start > 1:
                end = start + ((end or now) - start) / 2
                continue
            landed.update((pr.number, pr) for pr in listed if pr.merged_at >= since and pr.number not in read)
            if not end:
                break
            start, end = end, 0.0
        return sorted(landed.values(), key=lambda pr: (pr.merged_at, pr.number))[:limit]

    def texts(self, checkout, numbers):
        if not numbers:
            return {}
        info = self.repository(checkout)
        owner, name = info.owner_repo.split('/', 1)
        asked = ' '.join(f'p{int(number)}: pullRequest(number: {int(number)}) {{ {TEXT_FIELDS} }}' for number in numbers)
        query = f'query($owner: String!, $name: String!) {{ repository(owner: $owner, name: $name) {{ {asked} }} }}'
        graph = self._dict(checkout, [self.gh, 'api', 'graphql', '--hostname', info.host, '-f', f'query={query}',
                                      '-f', f'owner={owner}', '-f', f'name={name}'], LONG_SECONDS)
        found = (graph.get('data') or {}).get('repository') or {}
        return {int(number): _text(found.get(f'p{int(number)}') or {}) for number in numbers}

    def read(self, checkout, number):
        view = self._dict(checkout, [self.gh, 'pr', 'view', str(number), '--json', 'title,body,commits,files'],
                          QUICK_SECONDS)
        patches = split_patch(self._run(checkout, [self.gh, 'pr', 'diff', str(number)], LONG_SECONDS))
        files, truncated = budgeted([entry['path'] for entry in view.get('files') or []], patches, self.patch_chars)
        commits = [Commit(sha=c.get('oid', ''), subject=c.get('messageHeadline', '')) for c in view.get('commits') or []]
        return Change(title=view.get('title') or '', body=view.get('body') or '', files=files, commits=commits,
                      patch_truncated=truncated)

    def conversation(self, checkout, number):
        view = self._dict(checkout, [self.gh, 'pr', 'view', str(number), '--json', 'reviews,comments'], QUICK_SECONDS)
        info = self.repository(checkout)
        owner, name = info.owner_repo.split('/', 1)
        graph = self._dict(checkout, [self.gh, 'api', 'graphql', '--hostname', info.host, '-f',
                                      f'query={THREADS_QUERY}', '-f', f'owner={owner}', '-f', f'name={name}',
                                      '-F', f'number={int(number)}'], LONG_SECONDS)
        pull_request = ((graph.get('data') or {}).get('repository') or {}).get('pullRequest') or {}
        nodes = (pull_request.get('reviewThreads') or {}).get('nodes') or []
        return Conversation(
            reviews=[Review(author=login(r.get('author')), state=r.get('state') or '', body=r.get('body') or '',
                            submitted_at=r.get('submittedAt') or '') for r in view.get('reviews') or []],
            threads=[thread for thread in map(_thread, nodes) if thread is not None],
            comments=[Comment(author=login(c.get('author')), body=c.get('body') or '',
                              created_at=c.get('createdAt') or '') for c in view.get('comments') or []],
        )

    def state(self, checkout, number):
        view = self._dict(checkout, [self.gh, 'pr', 'view', str(number), '--json', 'state,isDraft,mergedAt'],
                          QUICK_SECONDS)
        return PullRequestState(state=view.get('state') or '', draft=bool(view.get('isDraft')),
                                merged_at=epoch(view.get('mergedAt') or ''))

    def _merged_between(self, checkout, default_branch, start, end):
        span = f'{iso(start)}..{iso(end)}' if end else f'>={iso(start)}'
        rows = self._list(checkout, [self.gh, 'pr', 'list', '--state', 'merged', '--base', default_branch,
                                     '--search', f'merged:{span}', '--limit', str(SEARCH_CAP), '--json', LIST_FIELDS],
                          LONG_SECONDS)
        return [MergedPullRequest(
            number=row['number'],
            title=row.get('title') or '',
            author=login(row.get('author')),
            head_ref=row.get('headRefName') or '',
            head_sha=row.get('headRefOid') or '',
            merge_sha=(row.get('mergeCommit') or {}).get('oid') or '',
            merged_at=epoch(row.get('mergedAt') or ''),
            url=row.get('url') or '',
        ) for row in rows]

    def _dict(self, checkout, argv, timeout):
        data = json.loads(self._run(checkout, argv, timeout) or '{}')
        return data if isinstance(data, dict) else {}

    def _list(self, checkout, argv, timeout):
        data = json.loads(self._run(checkout, argv, timeout) or '[]')
        return data if isinstance(data, list) else []

    def _run(self, checkout, argv, timeout):
        result = self.runner.run(argv, cwd=checkout, timeout=timeout)
        if not result.ok:
            raise RuntimeError(f'{" ".join(argv[:3])}: {result.error_text()}')
        return result.stdout


class GitHubPublisher:
    def __init__(self, *, remote='origin', draft=True, gh='gh', git='git', runner=None):
        self.remote = remote
        self.draft = draft
        self.gh = gh
        self.git = git
        self.runner = runner or Runner()

    def open(self, request):
        checkout = str(Path(request.checkout).resolve())
        staged = Path(request.staged).resolve()
        body_file = str(Path(request.body_file).resolve())
        base = request.base or self._default_branch(checkout)
        self._ok([self.git, 'fetch', self.remote, base], checkout)
        worktree = Path(request.workdir).resolve() if request.workdir else staged / 'worktree'
        shutil.rmtree(worktree, ignore_errors=True)
        worktree.parent.mkdir(parents=True, exist_ok=True)
        self._ok([self.git, 'worktree', 'add', '-B', request.branch, str(worktree), f'{self.remote}/{base}'], checkout)
        pushed = False
        try:
            apply_tree(staged, worktree, request.layout, request.removed)
            self._ok([self.git, 'add', '-A', '-f', '--', request.layout.root], worktree)
            self._ok([self.git, 'commit', '-q', '-m', request.title], worktree)
            self._ok([self.git, 'push', '-q', '-u', self.remote, request.branch], worktree)
            pushed = True
            argv = [self.gh, 'pr', 'create', '--title', request.title, '--body-file', body_file, '--base', base,
                    '--head', self._head(request, worktree)]
            if request.repository:
                host = request.host if request.host and request.host != 'github.com' else ''
                argv += ['--repo', f'{host}/{request.repository}' if host else request.repository]
            if self.draft:
                argv.append('--draft')
            found = PULL_REQUEST_URL.search(self._ok(argv, worktree))
        except BaseException:
            if pushed:
                self.runner.run([self.git, 'push', '-q', self.remote, '--delete', request.branch], cwd=checkout,
                                timeout=LONG_SECONDS)
            raise
        finally:
            self.runner.run([self.git, 'worktree', 'remove', '--force', str(worktree)], cwd=checkout)
        if found is None:
            return Opened(branch=request.branch)
        return Opened(number=int(found.group(1)), url=found.group(0), branch=request.branch)

    def _head(self, request, worktree):
        if not request.repository:
            return request.branch
        url = self.runner.run([self.git, 'remote', 'get-url', self.remote], cwd=str(worktree))
        found = REMOTE_URL.search(url.stdout.strip()) if url.ok else None
        if found and found.group('owner').lower() != request.repository.split('/')[0].lower():
            return f'{found.group("owner")}:{request.branch}'
        return request.branch

    def _default_branch(self, checkout):
        result = self.runner.run([self.git, 'symbolic-ref', '--short', f'refs/remotes/{self.remote}/HEAD'],
                                 cwd=checkout)
        if result.ok and result.stdout.strip():
            return result.stdout.strip().split('/', 1)[-1]
        return 'main'

    def _ok(self, argv, cwd):
        result = self.runner.run(argv, cwd=str(cwd), timeout=LONG_SECONDS)
        if not result.ok:
            raise RuntimeError(f'{" ".join(str(part) for part in argv[:3])}: {result.error_text()}')
        return result.stdout


def _thread(node):
    comments = [comment for comment in (node.get('comments') or {}).get('nodes') or [] if comment]
    if not comments:
        return None
    root = comments[0]
    return Thread(
        path=root.get('path') or '',
        line=int(root.get('line') or root.get('originalLine') or 0),
        diff_hunk=root.get('diffHunk') or '',
        resolved=bool(node.get('isResolved')),
        outdated=bool(node.get('isOutdated')),
        comments=[ThreadComment(id=int(c.get('databaseId') or 0), author=login(c.get('author')),
                                body=c.get('body') or '', created_at=c.get('createdAt') or '') for c in comments],
    )


def _text(node):
    return PullRequestText(
        body=node.get('body') or '',
        commits=[(item.get('commit') or {}).get('messageHeadline', '')
                 for item in (node.get('commits') or {}).get('nodes') or []],
        labels=[item.get('name', '') for item in (node.get('labels') or {}).get('nodes') or []],
    )
