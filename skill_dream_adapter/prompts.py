from __future__ import annotations

import json
import re

from .pool import NAME, learned_listing, one_line
from .records import OPS, Group, Op, Proposal, PullRequestText, SkillRecord, dump

FENCE = re.compile(r'^\s*```[a-zA-Z]*\s*|\s*```\s*$')
SKILLS_OBJECT = re.compile(r'\{\s*"skills"\s*:')
GROUPS_OBJECT = re.compile(r'\{\s*"groups"\s*:')
LIST_FIELDS = ('steps', 'avoid', 'touches', 'paths', 'symbols', 'evidence')

DISTILL = '''You are looking for the skills of this repository: procedures the team follows again and again, \
for different changes of the same kind. You see one merged pull request at a time, with what it changed, what its \
reviewers asked for and what the author corrected. A skill reaches the team only once {support} or more pull \
requests show it.

Answer with JSON only, nothing before or after it:
{{"skills": [{{"name": "kebab-case-name", "when": "when a session should use it", "steps": ["..."], \
"avoid": ["..."], "touches": ["..."], "check": "how to verify", "paths": ["..."], "symbols": ["..."], \
"evidence": ["..."], "confidence": 0.6, "op": "add", "target": null, "reason": "why this operation", \
"supersedes": null}}]}}

Rules: zero to {per_pull_request} skills, and zero is the usual answer. A skill is never a summary of this pull \
request, its feature or its one-off fix: propose one only when a different future change would clearly follow the \
same steps. When this pull request follows a skill listed under "Already seen", answer it under that exact name, \
its record improved by what this pull request adds; never the same procedure under a new name. Every skill needs a \
name, a "when" and steps; the review threads, the resolved ones first, become "avoid" rules; "touches" lists the \
surfaces a change of this kind must also touch (tests, docs, migrations); "paths" are the files the skill is about \
and "symbols" the functions or classes; "evidence" cites the pull request number, review comment ids and commit \
shas. Never restate what the repository's own instructions already say (CLAUDE.md, AGENTS.md) and never propose a \
skill the team wrote itself: {seed}. You may read the repository to check. When nothing is worth keeping, \
answer {{"skills": []}}.

Each skill carries an operation against the learned skills listed below, the only skills an operation may target: \
"add" (a new skill, and the answer when unsure); "update" (a better version of the learned skill of the same name: \
answer the whole record under that exact name); "specialize" (a narrower case of the target); "extend" (a related \
procedure that builds on the target); "conflict" (an incompatible alternative to the target, both stay); \
"supersede" (the target is out of date and this skill replaces it: only when this pull request explicitly replaces \
what the target describes, and then "supersedes" names the target too); "keep" (this pull request follows the \
learned skill of that name and adds nothing). "target" is the exact name of a learned skill, never an invented one; \
"reason" says why, from this pull request; "confidence" is between 0 and 1.

{picked}Learned skills{cut}:
{learned}

Already seen (name: when):
{known}

The pull request:
{bundle}'''

PICKED = '''This pull request was picked because it is one of {count} that did the same kind of work, \
"{kind}": {why} Propose the skill for that kind of work and no other, under the name {kind} unless "Already seen" \
has it under another name. When this pull request does not show it after all, answer {{"skills": []}}.

'''

RANK = '''You are sorting the merged pull requests of this repository to find the kinds of work its team \
repeats: the same kind of change made again and again for different, unrelated reasons. Adding lint or type-check \
support to one more package, adding tests to code that had none, cleaning up tests, bumping a pinned dependency, \
fixing the CI or the release scripts, adding one more entry of a kind (a plugin, a connector, a migration) are such \
kinds. You see each pull request's title, description, commit messages and labels, never its code, and you do not \
read the repository.

Answer with JSON only, nothing before or after it:
{{"groups": [{{"kind": "kebab-case-name", "why": "what these pull requests repeat, in one sentence", \
"pull_requests": [12, 18]}}]}}

Rules: a group is two or more pull requests that did the same kind of work for different changes. Pull requests \
that build, fix or follow up one feature are one piece of work, not a repetition: never group them for that, however \
many they are. Work that was needed once (a migration to a new version, a rename, one incident) is not a kind. A pull \
request is in one group at most, and most are in none. When a pull request does the work of a kind listed under \
"Known kinds", put it in a group under that exact name, even alone. List the groups from the most repeated and most \
procedural to the least. Zero groups is a fine answer: {{"groups": []}}.

Known kinds (name: when):
{known}

The pull requests, the earliest merge first:
{listed}'''


def distill_prompt(bundle, team, learned, known, kind, limits):
    listing, cut = learned_listing(learned, limits.learned_chars)
    listed = '\n'.join(f'- {line}' for line in list(known)[:limits.known_listed]) or 'none'
    data = {key: value for key, value in dump(bundle).items() if key not in ('checkout', 'gathered_at')}
    text = json.dumps(data, indent=1, ensure_ascii=False)
    if len(text) > limits.bundle_chars:
        text = text[:limits.bundle_chars] + '\n... (cut)'
    picked = ''
    if kind is not None:
        picked = PICKED.format(count=len(kind.pull_requests), kind=kind.kind, why=kind.why or 'the same steps.')
    return DISTILL.format(
        support=limits.min_support,
        per_pull_request=limits.skills_per_pull_request,
        picked=picked,
        seed=', '.join(team) or 'none',
        learned=listing,
        cut=' (the first that fit; there are more)' if cut else '',
        known=listed,
        bundle=text,
    )


def rank_prompt(merged, texts, known, limits):
    kinds = '\n'.join(f'- {name}: {one_line(when)}' for name, when in list(known.items())[:limits.known_listed])
    listed = '\n'.join(listed_line(pr, texts.get(pr.number) or PullRequestText(), limits) for pr in merged)
    return RANK.format(known=kinds or 'none', listed=listed)


def listed_line(pr, text, limits):
    lines = [f'#{pr.number} · {one_line(pr.title)} · by {pr.author or "unknown"}']
    if text.labels:
        lines[0] += f' · labels: {", ".join(text.labels)}'
    body = ' '.join(text.body.split())
    if body:
        lines.append(f'  description: {body[:limits.rank_body_chars]}')
    commits = [' '.join(line.split()) for line in text.commits if line.strip()][:limits.rank_commits]
    if commits:
        lines.append(f'  commits: {"; ".join(commits)}')
    return '\n'.join(lines)


def parse_proposals(answer, limit=2):
    data = answer_object(answer, SKILLS_OBJECT)
    skills = data.get('skills') if isinstance(data, dict) else None
    if not isinstance(skills, list):
        raise ValueError('the answer is not {"skills": [...]}')
    proposals = [proposal for proposal in map(_proposal, skills) if proposal is not None]
    return proposals[:limit]


def parse_groups(answer, repository, numbers, known=frozenset(), min_support=2):
    data = answer_object(answer, GROUPS_OBJECT)
    groups = data.get('groups') if isinstance(data, dict) else None
    if not isinstance(groups, list):
        raise ValueError('the answer is not {"groups": [...]}')
    listed, taken, found = set(numbers), set(), []
    for item in groups:
        if not isinstance(item, dict) or not isinstance(item.get('pull_requests'), list):
            continue
        kind = _text(item.get('kind')).strip()
        asked = [number for number in map(_number, item['pull_requests']) if number is not None]
        mine = [number for number in dict.fromkeys(asked) if number in listed and number not in taken]
        if not NAME.match(kind) or len(mine) < (1 if kind in known else min_support):
            continue
        taken.update(mine)
        found.append(Group(repository=repository, kind=kind, why=one_line(_text(item.get('why'))), pull_requests=mine))
    return found


def answer_object(answer, opening):
    text = FENCE.sub('', answer.strip())
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        decoder = json.JSONDecoder()
        for match in opening.finditer(answer):
            try:
                return decoder.raw_decode(answer, match.start())[0]
            except json.JSONDecodeError:
                continue
        raise ValueError(f'the answer is not JSON: {error.msg}') from None


def _proposal(item):
    if not isinstance(item, dict):
        return None
    name = _text(item.get('name')).strip()
    when = _text(item.get('when')).strip()
    steps = _items(item.get('steps'))
    if not NAME.match(name) or not when or not steps:
        return None
    record = SkillRecord(name=name, when=when, steps=steps, check=_text(item.get('check')).strip(),
                         confidence=item.get('confidence', 0.5),
                         **{key: _items(item.get(key)) for key in LIST_FIELDS if key != 'steps'})
    asked = _text(item.get('op')).strip().lower()
    return Proposal(
        record=record,
        op=OPS.get(asked, Op.ADD),
        target=_text(item.get('target')).strip(),
        reason=_text(item.get('reason')).strip(),
        supersedes=_text(item.get('supersedes')).strip(),
    )


def _text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ''


def _items(value):
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [text.strip() for text in map(_text, value) if text.strip()]


def _number(value):
    if isinstance(value, dict):
        value = value.get('number')
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lstrip('#').isdigit():
        return int(value.strip().lstrip('#'))
    return None
