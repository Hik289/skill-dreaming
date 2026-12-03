from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass


@dataclass
class Result:
    returncode: int
    stdout: str = ''
    stderr: str = ''
    installed: bool = True

    @property
    def ok(self):
        return self.installed and self.returncode == 0

    def error_text(self):
        return (self.stderr or self.stdout).strip()[:500] or f'exit status {self.returncode}'


class Runner:
    def run(self, argv, *, cwd=None, timeout=None, stdin=None, env=None):
        argv = [str(part) for part in argv]
        if cwd and not os.path.isdir(cwd):
            return Result(1, '', f'{cwd} is not a folder')
        try:
            done = subprocess.run(argv, cwd=cwd or None, input=stdin, capture_output=True, text=True,
                                  encoding='utf-8', errors='replace', timeout=timeout, env=env)
        except FileNotFoundError:
            return Result(127, '', f'{argv[0]} is not installed', installed=False)
        except subprocess.TimeoutExpired:
            return Result(124, '', f'{argv[0]} did not finish in {timeout} seconds')
        return Result(done.returncode, done.stdout or '', done.stderr or '')
