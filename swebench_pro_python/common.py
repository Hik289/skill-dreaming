import json
import os
from pathlib import Path
import subprocess
import time
import urllib.error
import urllib.request

HOME = Path(__file__).resolve().parent
DATA = HOME / 'data'
WORKSPACE = HOME / 'workspace'
RUN = Path(os.environ.get('SD_PRO_RUN', WORKSPACE / 'run'))
OFFICIAL = Path(os.environ.get('SD_PRO_OFFICIAL', WORKSPACE / 'SWE-bench_Pro-os'))
REPOS = Path(os.environ.get('SD_PRO_REPOS', WORKSPACE / 'repos'))
API = os.environ.get('ANTHROPIC_BASE_URL', 'https://api.anthropic.com').rstrip('/')


def model():
    return os.environ['SD_MODEL']


def read(path):
    return json.loads(Path(path).read_text())


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=1))
    os.replace(temporary, path)


def git(repo, *args):
    return subprocess.run(['git', '-C', str(REPOS / (repo.replace('/', '__') + '.git')), *args],
                          capture_output=True, text=True, errors='replace', check=True).stdout


def invoke(prompt, max_tokens):
    body = json.dumps({'model': model(), 'max_tokens': max_tokens,
                       'messages': [{'role': 'user', 'content': prompt}]}).encode()
    for attempt in range(6):
        request = urllib.request.Request(
            f'{API}/v1/messages', data=body, method='POST',
            headers={'x-api-key': os.environ['ANTHROPIC_API_KEY'], 'anthropic-version': '2023-06-01',
                     'content-type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=900) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code not in (408, 429, 500, 502, 503, 529) or attempt == 5:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == 5:
                raise
        time.sleep(15 * (attempt + 1))


def response_json(payload):
    text = ''.join(part.get('text', '') for part in payload['content'] if part.get('type') == 'text')
    return json.JSONDecoder().raw_decode(text[text.find('{'):])[0]
