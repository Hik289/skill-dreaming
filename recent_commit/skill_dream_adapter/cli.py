from __future__ import annotations

import argparse
import json
import os
import sys

from .engine import Project, RunUnderway, SkillDreaming
from .github import GitHubCLI, GitHubPublisher
from .llm import AnthropicModel, CommandModel
from .publish import FolderPublisher
from .records import dump
from .sources import StaticPullRequests


def build(args):
    if args.pull_requests:
        if not args.repository:
            raise ValueError('--repository owner/name goes with --pull-requests')
        source = StaticPullRequests.from_jsonl(args.pull_requests, args.repository,
                                               default_branch=args.default_branch)
    else:
        source = GitHubCLI()
    model = None
    if args.model_command:
        model = CommandModel(args.model_command)
    elif args.anthropic:
        model = AnthropicModel()
    publisher = {'github': GitHubPublisher, 'folder': FolderPublisher}.get(getattr(args, 'via', ''))
    return SkillDreaming(source, model, args.state, publisher=publisher() if publisher else None,
                         rank=not args.no_rank)


def project_of(args):
    repos = args.repo or ['.']
    if args.project:
        return Project(args.project, repos)
    if len(repos) > 1:
        raise ValueError('name the project with --project when there is more than one --repo')
    return Project.of(repos[0])


def parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--repo', action='append', help='a repository checkout; repeat for a project of several')
    common.add_argument('--project', help='the project id, needed with more than one --repo')
    common.add_argument('--state', default=os.environ.get('SD_ADAPTER_STATE', '~/.skill-dreaming'),
                        help='the folder for runs, drafts and staged files (SD_ADAPTER_STATE, ~/.skill-dreaming)')
    common.add_argument('--pull-requests', help='read pull requests from a JSON Lines file instead of gh')
    common.add_argument('--repository', help='owner/name of the repository the JSON Lines file describes')
    common.add_argument('--default-branch', default='main', help='the base branch of the JSON Lines pull requests')
    common.add_argument('--model-command', help='a command that reads a prompt on stdin and prints the answer')
    common.add_argument('--anthropic', action='store_true', help='ask the Anthropic API (SD_MODEL, ANTHROPIC_API_KEY)')
    common.add_argument('--no-rank', action='store_true', help='read the earliest pull requests without ranking them')
    main = argparse.ArgumentParser(prog='python -m skill_dream_adapter',
                                   description='Learn repository skills from merged pull requests in any app.')
    commands = main.add_subparsers(dest='command', required=True)
    commands.add_parser('run', parents=[common], help='read the pull requests merged since the last run')
    commands.add_parser('status', parents=[common], help='the schedule, the latest runs and the published batches')
    drafts = commands.add_parser('drafts', parents=[common], help='the drafts waiting for review')
    drafts.add_argument('--candidates', action='store_true', help='also list candidates waiting for support')
    edit = commands.add_parser('edit', parents=[common], help="edit a draft's text")
    edit.add_argument('draft')
    edit.add_argument('--when')
    edit.add_argument('--step', action='append', dest='steps')
    edit.add_argument('--avoid', action='append')
    edit.add_argument('--touch', action='append', dest='touches')
    edit.add_argument('--check')
    accept = commands.add_parser('accept', parents=[common], help='accept a draft for the next publish')
    accept.add_argument('draft')
    accept.add_argument('--undo', action='store_true', help='put an accepted draft back')
    reject = commands.add_parser('reject', parents=[common], help='reject a draft and never propose it again')
    reject.add_argument('draft')
    publish = commands.add_parser('publish', parents=[common], help='publish the accepted drafts of one checkout')
    publish.add_argument('--checkout', help='the checkout to publish, when the project has several')
    publish.add_argument('--via', choices=('github', 'folder', 'none'), default='github',
                         help='open a draft pull request, write into the checkout, or only stage the files')
    number = commands.add_parser('number', parents=[common], help='record the pull request a batch opened')
    number.add_argument('batch')
    number.add_argument('number', type=int)
    number.add_argument('--url', default='')
    commands.add_parser('check', parents=[common], help='follow the published pull requests')
    deliver = commands.add_parser('deliver', parents=[common], help='the learned skills for a session')
    deliver.add_argument('--mode', choices=('context', 'plugin'), default='context')
    deliver.add_argument('--session', default='', help='record which skills this session got')
    deliver.add_argument('--folder', action='append', help='folders the session sees, the checkouts by default')
    deliver.add_argument('--text', action='store_true', help='print only the context or the plugin folder')
    schedule = commands.add_parser('schedule', parents=[common], help='turn scheduled runs on or off')
    switch = schedule.add_mutually_exclusive_group()
    switch.add_argument('--on', action='store_true')
    switch.add_argument('--off', action='store_true')
    schedule.add_argument('--every', type=int, help='hours between two runs')
    schedule.add_argument('--from', dest='read_from', help='the day runs read pull requests from, YYYY-MM-DD')
    loop = commands.add_parser('loop', parents=[common], help='run on schedule until stopped')
    loop.add_argument('--every', type=float, default=60.0, help='seconds between two ticks')
    commands.add_parser('forget', parents=[common], help="delete the project's runs, drafts and files")
    return main


def execute(args):
    dreaming = build(args)
    project = project_of(args)
    command = args.command
    if command == 'run':
        return dreaming.run(project)
    if command == 'status':
        return dreaming.overview(project)
    if command == 'drafts':
        return dreaming.drafts(project, candidates=args.candidates)
    if command == 'edit':
        return dreaming.edit(project, args.draft, when=args.when, steps=args.steps, avoid=args.avoid,
                             touches=args.touches, check=args.check)
    if command == 'accept':
        return dreaming.accept(project, args.draft, accepted=not args.undo)
    if command == 'reject':
        dreaming.reject(project, args.draft)
        return {'rejected': args.draft}
    if command == 'publish':
        return dreaming.publish(project, args.checkout)
    if command == 'number':
        return dreaming.set_number(project, args.batch, args.number, args.url)
    if command == 'check':
        return {'changed': dreaming.check()}
    if command == 'deliver':
        delivery = dreaming.deliver(project, args.folder, mode=args.mode, session=args.session)
        return (delivery.context or delivery.plugin_dir) if args.text else delivery
    if command == 'schedule':
        enabled = True if args.on else False if args.off else None
        return dreaming.schedule(project, enabled=enabled, every_hours=args.every, read_from=args.read_from)
    if command == 'loop':
        dreaming.run_forever([project], every=args.every)
        return {'stopped': True}
    dreaming.forget(project)
    return {'forgotten': project.id}


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = execute(args)
    except (ValueError, KeyError, RunUnderway) as error:
        print(json.dumps({'error': str(error).strip("'")}), file=sys.stderr)
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    if isinstance(result, str):
        print(result)
    else:
        print(json.dumps(dump(result), indent=1, ensure_ascii=False))
