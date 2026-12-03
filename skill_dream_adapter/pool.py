from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from pathlib import Path

from .records import ArchivedSkill, Op, OperationLine, PoolChange, Relations, SkillRecord, load, unique

NAME = re.compile(r'^[a-z0-9]+(-[a-z0-9]+)*$')
RELATION_OPS = frozenset({Op.SPECIALIZE, Op.EXTEND, Op.CONFLICT, Op.SUPERSEDE})
CHANGING_OPS = frozenset({Op.UPDATE, Op.CONFLICT, Op.SUPERSEDE})
ONE_PULL_REQUEST_OPS = frozenset({Op.UPDATE, Op.SUPERSEDE})
LISTED_FIELDS = ('name', 'when', 'steps', 'avoid', 'touches', 'check')


def one_line(text):
    return ' '.join(str(text).split()).replace('"', "'")[:200]


def fingerprint(record):
    instructions = [
        record.when.strip(),
        [step.strip() for step in record.steps],
        [item.strip() for item in record.avoid],
        [item.strip() for item in record.touches],
        record.check.strip(),
    ]
    return hashlib.sha256(json.dumps(instructions).encode()).hexdigest()[:24]


def text_fingerprint(text):
    return hashlib.sha256(' '.join(text.split()).encode()).hexdigest()[:24]


def operation_key(op, target, record):
    return f'{op.value}:{target}:{fingerprint(record)}'


def well_formed(record):
    texts = (record.name, record.when, record.check, record.text_fingerprint)
    lists = (record.steps, record.avoid, record.touches, record.paths, record.symbols, record.evidence)
    numbers = (record.as_of, record.learned_at)
    return (all(isinstance(text, str) for text in texts)
            and all(isinstance(items, list) and all(isinstance(item, str) for item in items) for items in lists)
            and all(isinstance(number, (int, float)) and not isinstance(number, bool) for number in numbers))


def learned_records(checkout, layout):
    root = Path(checkout)
    records = {}
    for path in sorted((root / layout.records).glob('*.json')):
        try:
            record = load(SkillRecord, json.loads(path.read_text(encoding='utf-8')))
        except (ValueError, TypeError, OSError):
            continue
        if not well_formed(record) or not NAME.match(record.name) or record.name != path.stem:
            continue
        if as_published(root, record, layout):
            records[record.name] = record
    return records


def as_published(root, record, layout):
    try:
        text = (Path(root) / layout.skills / record.name / 'SKILL.md').read_text(encoding='utf-8')
    except OSError:
        return False
    return not record.text_fingerprint or text_fingerprint(text) == record.text_fingerprint


def team_skill_names(checkout, layout, learned=None):
    root = Path(checkout)
    learned = learned_records(root, layout) if learned is None else learned
    names = set()
    for folder in (*layout.team, layout.skills):
        names.update(path.parent.name for path in (root / folder).glob('*/SKILL.md'))
    return sorted(names - set(learned))


def checked_operation(proposal, learned, merged_at):
    name = proposal.record.name
    fallback = Op.UPDATE if name in learned else Op.ADD
    op, target = proposal.op, proposal.target
    if not proposal.reason.strip():
        op = fallback
    if op in RELATION_OPS:
        if target not in learned or target == name or name in learned:
            op = fallback
        elif op is Op.SUPERSEDE and not (proposal.supersedes == target and merged_at > learned[target].as_of):
            op = Op.CONFLICT
    elif op is Op.KEEP:
        op = Op.KEEP if name in learned else Op.ADD
    else:
        op = fallback
    if op in RELATION_OPS:
        return op, target
    return op, name if op in (Op.UPDATE, Op.KEEP) else ''


def related(record, op, target, learned, merged_at):
    relations = Relations()
    changes = {'as_of': merged_at, 'learned_at': merged_at}
    if op is Op.UPDATE:
        old = learned[target]
        relations = replace(old.relations, conflicts_with=list(old.relations.conflicts_with))
        changes = {
            'evidence': unique([*old.evidence, *record.evidence]),
            'as_of': max(old.as_of, merged_at),
            'learned_at': old.learned_at or old.as_of,
        }
    elif op is Op.SPECIALIZE:
        relations.specializes = target
    elif op is Op.EXTEND:
        relations.extends = target
    elif op is Op.CONFLICT:
        relations.conflicts_with = [target]
    elif op is Op.SUPERSEDE:
        relations.supersedes = target
    return replace(record, relations=relations, **changes)


def learned_listing(learned, limit):
    lines, left = [], limit
    for record in learned.values():
        line = json.dumps({key: getattr(record, key) for key in LISTED_FIELDS}, ensure_ascii=False,
                          separators=(',', ':'))
        if len(line) > left:
            return '\n'.join(lines) or 'none', True
        lines.append(line)
        left -= len(line)
    return '\n'.join(lines) or 'none', False


def render_skill(record, pool=None):
    description = json.dumps(one_line(record.when), ensure_ascii=False)
    lines = ['---', f'name: {record.name}', f'description: {description}', '---', '', f'# {record.name}', '']
    lines += [f'Use this when: {record.when.strip()}', '', '## Steps', '']
    lines += [f'{number}. {step.strip()}' for number, step in enumerate(record.steps, 1)]
    for title, items in (('Avoid', record.avoid), ('Also touch', record.touches), ('Paths', record.paths)):
        if items:
            lines += ['', f'## {title}', '', *(f'- {item.strip()}' for item in items)]
    if record.check.strip():
        lines += ['', '## Check', '', record.check.strip()]
    links = related_lines(record, pool or {})
    if links:
        lines += ['', '## Related skills', '', *links]
    if record.evidence:
        lines += ['', '## Evidence', '', *(f'- {item.strip()}' for item in record.evidence)]
    return '\n'.join(lines) + '\n'


def related_lines(record, pool):
    relations = record.relations
    lines = []
    for name in relations.conflicts_with:
        other = pool.get(name)
        instead = f' Use `{name}` instead when: {one_line(other.when)}' if other else ''
        lines.append(f'- Conflicts with `{name}`: follow one of the two, never both.{instead}')
    if relations.specializes:
        lines.append(f'- A narrower case of `{relations.specializes}`: use this one where both match.')
    if relations.extends:
        lines.append(f'- Builds on `{relations.extends}`.')
    if relations.supersedes:
        lines.append(f'- Replaces `{relations.supersedes}`.')
    return lines


def pool_change(drafts, learned, now):
    change = PoolChange()
    for draft in drafts:
        record, target = draft.record, draft.target
        if draft.op is Op.UPDATE:
            change.archived.append(ArchivedSkill(record=learned[target], reason='updated', replacement=target, at=now))
        elif draft.op is Op.CONFLICT:
            other = change.written.get(target, learned[target])
            others = unique([*other.relations.conflicts_with, record.name])
            change.written[target] = replace(other, relations=replace(other.relations, conflicts_with=others))
        elif draft.op is Op.SUPERSEDE:
            change.archived.append(ArchivedSkill(record=learned[target], reason='superseded',
                                                 replacement=record.name, at=now))
            change.removed.append(target)
        change.written[record.name] = record
        change.log.append(OperationLine(op=draft.op.value, skill=record.name, target=target, reason=draft.reason,
                                        at=now))
    return change


def retire_over_capacity(change, learned, used, now, waiting=(), limit=200):
    arriving = {name for batch in waiting for name in batch.names}
    leaving = {name for batch in waiting for name in batch.removed}
    active = {**learned, **change.written}
    for name in (*change.removed, *leaving):
        active.pop(name, None)
    total = len(active.keys() | arriving)
    excess = total - limit
    if excess <= 0:
        return
    held = {*change.written, *(line.target for line in change.log)}
    ranked = sorted((record.confidence, used.get(name, 0), record.as_of, name)
                    for name, record in active.items() if name not in held)
    if len(ranked) < excess:
        raise ValueError(f'the repository would have {total - len(ranked)} learned skills and the limit is {limit}: '
                         'put some drafts back and publish fewer')
    for _confidence, _used, _as_of, name in ranked[:excess]:
        change.archived.append(ArchivedSkill(record=active[name], reason='capacity', at=now))
        change.removed.append(name)
        change.log.append(OperationLine(op='archive', skill=name, reason='capacity', at=now))


def stale(folder, name, layout, stale_from=2):
    root = Path(folder)
    record = root / layout.records / f'{name}.json'
    if not record.is_file():
        return False
    try:
        paths = [str(path) for path in json.loads(record.read_text(encoding='utf-8')).get('paths', []) if path]
    except (ValueError, OSError, AttributeError, TypeError):
        return False
    if not paths:
        return False
    present = sum(_present(root, path) for path in paths)
    return present == 0 or (len(paths) >= stale_from and present * 2 < len(paths))


def _present(root, path):
    if (root / path).exists():
        return True
    if any(mark in path for mark in '*?['):
        try:
            return next(iter(root.glob(path)), None) is not None
        except (ValueError, NotImplementedError, OSError):
            return False
    return False


def delivery_rank(name, records):
    record = records.get(name)
    if record is None:
        return (False, 0.0, 0.0, name)
    return (True, -record.confidence, -record.as_of, name)


def within_budget(skills, budget):
    kept, left = [], budget
    for name, text in skills:
        if len(text) <= left:
            kept.append((name, text))
            left -= len(text)
    return kept


def kept_skills(folders, layout, stale_from=2):
    kept, records = {}, {}
    for folder in folders:
        root = Path(folder)
        learned = learned_records(root, layout)
        for skill in sorted((root / layout.skills).glob('*/SKILL.md')):
            name = skill.parent.name
            if name in kept or stale(root, name, layout, stale_from):
                continue
            try:
                kept[name] = skill.read_text(encoding='utf-8')
            except OSError:
                continue
            if name in learned:
                records[name] = learned[name]
    return sorted(kept.items(), key=lambda item: delivery_rank(item[0], records))
