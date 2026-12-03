from __future__ import annotations

import os
import shlex
from typing import Protocol

from .shell import Runner


class Model(Protocol):
    def ask(self, prompt: str, *, cwd: str = '', title: str = '') -> str: ...


class FunctionModel:
    def __init__(self, function):
        self.function = function

    def ask(self, prompt, *, cwd='', title=''):
        return str(self.function(prompt))


class CommandModel:
    def __init__(self, command, *, timeout=900.0, env=None, runner=None):
        self.argv = shlex.split(command) if isinstance(command, str) else [str(part) for part in command]
        if not self.argv:
            raise ValueError('the model command is empty')
        self.timeout = timeout
        self.env = env
        self.runner = runner or Runner()

    def ask(self, prompt, *, cwd='', title=''):
        inline = any('{prompt}' in part for part in self.argv)
        argv = [part.replace('{prompt}', prompt) for part in self.argv] if inline else self.argv
        environment = {**os.environ, **self.env} if self.env else None
        result = self.runner.run(argv, cwd=cwd or None, timeout=self.timeout, stdin=None if inline else prompt,
                                 env=environment)
        if not result.ok:
            raise RuntimeError(f'{self.argv[0]}: {result.error_text()}')
        return result.stdout


class AnthropicModel:
    def __init__(self, model='', *, max_tokens=4096, client=None):
        self.model = model
        self.max_tokens = max_tokens
        self._client = client

    def ask(self, prompt, *, cwd='', title=''):
        model = self.model or os.environ.get('SD_MODEL', '')
        if not model:
            raise RuntimeError('Set SD_MODEL or pass the model name')
        response = self._connect().messages.create(model=model, max_tokens=self.max_tokens,
                                                   messages=[{'role': 'user', 'content': prompt}])
        return ''.join(getattr(block, 'text', '') for block in response.content if getattr(block, 'type', '') == 'text')

    def _connect(self):
        if self._client is None:
            from anthropic import Anthropic
            base_url = os.environ.get('ANTHROPIC_BASE_URL')
            self._client = Anthropic(base_url=base_url) if base_url else Anthropic()
        return self._client


def as_model(value):
    if hasattr(value, 'ask'):
        return value
    if callable(value):
        return FunctionModel(value)
    raise TypeError('a model has ask(prompt, cwd=, title=) or is a function of the prompt')
