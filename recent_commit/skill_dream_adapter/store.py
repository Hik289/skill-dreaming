from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Protocol

from .records import Batch, Draft, Run, Schedule, dump, load

SAFE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')


def safe_name(value):
    if not isinstance(value, str) or not SAFE.match(value) or '..' in value:
        raise ValueError(f'{value!r} is not a safe identifier: letters, digits, dot, dash and underscore')
    return value


def slug(value):
    return re.sub(r'[^A-Za-z0-9._-]+', '-', str(value)).strip('-.')[:120]


class Store(Protocol):
    def schedule(self, project_id: str) -> Schedule: ...

    def schedules(self) -> list[Schedule]: ...

    def save_schedule(self, schedule: Schedule) -> None: ...

    def runs(self, project_id: str, limit: int = 10) -> list[Run]: ...

    def unfinished_runs(self) -> list[Run]: ...

    def save_run(self, run: Run) -> None: ...

    def drafts(self, project_id: str) -> list[Draft]: ...

    def draft(self, project_id: str, draft_id: str) -> Draft: ...

    def save_draft(self, draft: Draft) -> None: ...

    def delete_draft(self, project_id: str, draft_id: str) -> None: ...

    def batches(self, project_id: str | None = None) -> list[Batch]: ...

    def batch(self, project_id: str, batch_id: str) -> Batch: ...

    def save_batch(self, batch: Batch) -> None: ...

    def rejected(self, project_id: str) -> dict: ...

    def save_rejected(self, project_id: str, rejected: dict) -> None: ...

    def sessions(self, project_id: str) -> dict: ...

    def record_session(self, project_id: str, session_id: str, names: list[str]) -> None: ...

    def forget(self, project_id: str) -> None: ...


class FileStore:
    def __init__(self, root, *, kept_runs=20):
        self.root = Path(os.path.abspath(os.path.expanduser(str(root))))
        self.kept_runs = kept_runs
        self._lock = threading.RLock()

    def folder(self, project_id):
        return self.root / 'projects' / safe_name(project_id)

    def schedule(self, project_id):
        data = self._read(self.folder(project_id) / 'schedule.json')
        return load(Schedule, data) if data else Schedule(project_id=project_id)

    def schedules(self):
        return [self.schedule(project_id) for project_id in self._projects()
                if (self.folder(project_id) / 'schedule.json').is_file()]

    def save_schedule(self, schedule):
        self._write(self.folder(schedule.project_id) / 'schedule.json', dump(schedule))

    def runs(self, project_id, limit=10):
        runs = sorted(self._all(project_id, 'runs', Run), key=lambda run: run.started, reverse=True)
        return runs[:limit]

    def unfinished_runs(self):
        return [run for project_id in self._projects() for run in self._all(project_id, 'runs', Run)
                if not run.finished]

    def save_run(self, run):
        with self._lock:
            self._write(self._item(run.project_id, 'runs', run.id), dump(run))
            for old in self.runs(run.project_id, limit=10 ** 9)[self.kept_runs:]:
                self._item(old.project_id, 'runs', old.id).unlink(missing_ok=True)

    def drafts(self, project_id):
        return sorted(self._all(project_id, 'drafts', Draft), key=lambda draft: (draft.created, draft.id))

    def draft(self, project_id, draft_id):
        return self._one(project_id, 'drafts', draft_id, Draft)

    def save_draft(self, draft):
        self._write(self._item(draft.project_id, 'drafts', draft.id), dump(draft))

    def delete_draft(self, project_id, draft_id):
        self._item(project_id, 'drafts', draft_id).unlink(missing_ok=True)

    def batches(self, project_id=None):
        projects = [project_id] if project_id is not None else self._projects()
        batches = [batch for name in projects for batch in self._all(name, 'batches', Batch)]
        return sorted(batches, key=lambda batch: (batch.created, batch.id), reverse=True)

    def batch(self, project_id, batch_id):
        return self._one(project_id, 'batches', batch_id, Batch)

    def save_batch(self, batch):
        self._write(self._item(batch.project_id, 'batches', batch.id), dump(batch))

    def rejected(self, project_id):
        data = self._read(self.folder(project_id) / 'rejected.json')
        return {key: value for key, value in (data or {}).items() if isinstance(value, dict)}

    def save_rejected(self, project_id, rejected):
        self._write(self.folder(project_id) / 'rejected.json', rejected)

    def sessions(self, project_id):
        data = self._read(self.folder(project_id) / 'sessions.json')
        return {key: list(value) for key, value in (data or {}).items() if isinstance(value, list)}

    def record_session(self, project_id, session_id, names):
        with self._lock:
            sessions = self.sessions(project_id)
            if sessions.get(session_id) == list(names):
                return
            sessions[session_id] = list(names)
            self._write(self.folder(project_id) / 'sessions.json', sessions)

    def forget(self, project_id):
        with self._lock:
            shutil.rmtree(self.folder(project_id), ignore_errors=True)

    def _projects(self):
        folder = self.root / 'projects'
        if not folder.is_dir():
            return []
        return sorted(path.name for path in folder.iterdir() if path.is_dir() and SAFE.match(path.name))

    def _item(self, project_id, kind, item_id):
        return self.folder(project_id) / kind / f'{safe_name(item_id)}.json'

    def _one(self, project_id, kind, item_id, cls):
        try:
            path = self._item(project_id, kind, item_id)
        except ValueError:
            raise KeyError(f'no such {kind[:-1]}') from None
        data = self._read(path)
        if data is None:
            raise KeyError(f'no such {kind[:-1]}')
        return load(cls, data)

    def _all(self, project_id, kind, cls):
        folder = self.folder(project_id) / kind
        items = []
        for path in sorted(folder.glob('*.json')) if folder.is_dir() else []:
            data = self._read(path)
            if data is not None:
                try:
                    items.append(load(cls, data))
                except (ValueError, TypeError):
                    continue
        return items

    def _read(self, path):
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except (ValueError, OSError):
            return None

    def _write(self, path, data):
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle, temporary = tempfile.mkstemp(dir=path.parent, prefix='.pending-')
            try:
                with os.fdopen(handle, 'w', encoding='utf-8') as stream:
                    json.dump(data, stream, indent=1, ensure_ascii=False)
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
