from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath


@dataclass(frozen=True)
class Layout:
    root: str = '.skill-dreaming'
    team: tuple[str, ...] = ('.claude/skills',)
    plugin: str = 'skill-dreaming'

    def __post_init__(self):
        for folder in (self.root, *self.team):
            path = PurePosixPath(folder)
            if not path.parts or path.is_absolute() or '..' in path.parts:
                raise ValueError(f'{folder} is not a folder inside the repository')

    @property
    def skills(self):
        return f'{self.root}/skills'

    @property
    def records(self):
        return f'{self.root}/records'

    @property
    def history(self):
        return f'{self.root}/history'

    @property
    def operations(self):
        return f'{self.root}/operations.jsonl'

    @property
    def manifest(self):
        return f'{self.root}/.claude-plugin/plugin.json'


@dataclass(frozen=True)
class Limits:
    ranked_per_run: int = 100
    reads_per_run: int = 20
    reads_per_kind: int = 4
    min_support: int = 2
    skills_per_pull_request: int = 2
    max_active_skills: int = 200
    bundle_chars: int = 120000
    learned_chars: int = 40000
    known_listed: int = 60
    context_chars: int = 24000
    rank_body_chars: int = 500
    rank_commits: int = 8
    evidence_prompts: int = 20
    evidence_chars: int = 2000
    kept_runs: int = 20
    stale_from: int = 2
    min_interval_hours: int = 1
    max_interval_hours: int = 720
    first_read_days: int = 90
    index_lag_seconds: int = 3600
