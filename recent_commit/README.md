# Skill Dreaming adapter (recent commit)

`skill_dream_adapter` brings Skill Dreaming into any application that works with Git repositories: coding agents, IDE extensions, review bots, CI services, chat assistants, or internal developer platforms. It learns repository skills from the pull requests a team has already merged, keeps them as reviewed files in the repository, and hands them to every session the application starts.

The adapter uses only the Python standard library. The GitHub source and publisher call the `gh` and `git` command-line tools, and the optional Anthropic model uses the `anthropic` package.

## How It Works

1. **Rank.** A run lists the pull requests merged since the previous run, up to 100 per repository, and asks the model to group them by their words alone (title, description, commit messages, labels) into kinds of work the team repeats. Pull requests that build or follow up one feature are not a kind. A pull request in no group is not read; it keeps waiting so a later pull request can pair with it.
2. **Read.** For each kind, a share of up to four pull requests is read in full: the patch within a size budget, reviews, review threads with their replies and resolution, and conversation comments. The application can add what its own sessions saw, such as follow-up prompts and review notes.
3. **Distill.** The model proposes zero to two skill records per pull request: when to use the skill, its steps, what to avoid (from review threads), what else a change of that kind must touch, how to check it, the paths and symbols involved, evidence, and a confidence.
4. **Align.** Each proposal is checked against the learned skills with the seven operations: `add`, `update`, `specialize`, `extend`, `conflict`, `supersede`, and `keep`. An invalid choice falls back to `add` or `update`; a replacement needs an explicit `supersedes` and a newer pull request, otherwise it becomes a conflict. Skills the team wrote are never targets, and a learned skill whose file the team edited by hand becomes theirs.
5. **Confirm.** A new skill stays a hidden candidate until a second pull request shows it. Updates and replacements of a learned skill become drafts at once.
6. **Review and publish.** A person edits, accepts, or rejects drafts; a rejected draft is remembered and never proposed again. The accepted drafts of a repository go out together as one draft pull request with the skill files, their records, archived versions, and an operations log. The active pool is bounded (200 skills by default); over the limit, the least useful learned skills are archived in the same pull request.
7. **Follow.** The adapter watches each published pull request. A merge marks its skills merged, and a pull request closed without a merge returns its drafts for review. The team's review is the gate: the adapter never marks a pull request ready and never merges it.
8. **Deliver.** Each session receives the learned skills of the folders it works in, either as a context section within a character budget (the team's own skills first, then the most confident and newest learned ones) or as a plugin folder. Skills whose paths no longer exist are left out, and drafts are never delivered.

## Install

```bash
pip install ./recent_commit
pip install "./recent_commit[anthropic]"
```

The base install has no dependencies. The `anthropic` extra adds the client that `AnthropicModel` uses.

## Quick Start

```python
from skill_dream_adapter import CommandModel, GitHubCLI, GitHubPublisher, SkillDreaming

dreaming = SkillDreaming(
    source=GitHubCLI(),
    model=CommandModel('your-agent-cli --print'),
    state='~/.your-app/skill-dreaming',
    publisher=GitHubPublisher(),
)

repo = 'path/to/checkout'
run = dreaming.run(repo)
for draft in dreaming.drafts(repo):
    print(draft.op.value, draft.name, draft.support)
    print(draft.skill_md)
    dreaming.accept(repo, draft.id)
batch = dreaming.publish(repo)
print(batch.url)

delivery = dreaming.deliver(repo, session='session-42')
system_prompt = 'You are a coding agent.\n\n' + delivery.context
```

`dreaming.schedule(repo, enabled=True, every_hours=24)` turns on scheduled runs. `dreaming.run_forever([repo])`, or `dreaming.tick([repo])` from the application's own scheduler, starts the runs that are due and follows published pull requests. A project with several repositories is `Project('workspace', ['path/a', 'path/b'])`.

## Plug In Your Application

| Port | What the application provides | Built in |
| --- | --- | --- |
| Pull request source | Where merged pull requests come from | `GitHubCLI` (read-only `gh`), `StaticPullRequests` (any review system through JSON) |
| Model | Who reads them: an object with `ask(prompt, cwd=, title=)` or a plain function of the prompt | `FunctionModel`, `CommandModel` (prompt on standard input, or `{prompt}` in the arguments), `AnthropicModel` (`SD_MODEL`, `ANTHROPIC_API_KEY`) |
| Publisher | How accepted skills reach the repository | `GitHubPublisher` (draft pull request from a separate worktree), `FolderPublisher` (writes into the checkout), or none (stage the files and record the pull request later with `set_number`) |
| Store | Where runs, drafts, and batches are kept | `FileStore` (JSON files under `state`) |
| Evidence | What the application's own sessions saw for a pull request | `evidence=lambda project, repository, pull_request: {'prompts': [...], 'notes': [...]}` |

`CommandModel` runs in the repository checkout, so an agent command-line tool can read the code while it answers; give it read-only permissions. `Layout` sets the folders used in the repository, and `Limits` sets the budgets: pull requests ranked and read per run, reads per kind, required support, pool capacity, and prompt and context sizes.

### Other Review Systems

`StaticPullRequests` reads one JSON object per pull request, so GitLab merge requests, Gerrit changes, Bitbucket pull requests, or an internal review tool can feed the same loop:

```json
{"number": 12, "title": "Add the CSV exporter", "author": "dev", "merged_at": "2026-03-02T10:00:00Z",
 "body": "Adds an exporter next to the JSON one.", "labels": ["exporter"], "commits": ["Add CSV exporter"],
 "diff": "diff --git a/exporters/csv.py b/exporters/csv.py\n...",
 "reviews": [{"author": "lead", "state": "APPROVED", "body": "Register it in the exporter table."}],
 "threads": [{"path": "exporters/csv.py", "line": 7, "resolved": true,
              "comments": [{"author": "lead", "body": "Reuse the shared writer."}]}],
 "comments": [{"author": "ci", "body": "All checks passed."}]}
```

`files` (`[{"path": ..., "patch": ...}]`) can replace `diff`, `merged_at` can also be seconds since 1970, and `base` keeps a record to one target branch. For a live connection, implement the `PullRequestSource` protocol: `repository`, `merged_since`, `texts`, `read`, `conversation`, and `state`.

## Command Line

Applications written in any language can drive the adapter through its command line, which prints JSON:

```bash
python -m skill_dream_adapter run --repo path/to/checkout --model-command "your-agent-cli --print"
python -m skill_dream_adapter drafts --repo path/to/checkout
python -m skill_dream_adapter accept --repo path/to/checkout DRAFT_ID
python -m skill_dream_adapter publish --repo path/to/checkout --via github
python -m skill_dream_adapter deliver --repo path/to/checkout --text
```

Other commands are `status`, `edit`, `reject`, `number`, `check`, `schedule`, `loop`, and `forget`. Add `--pull-requests records.jsonl --repository owner/name` to read pull requests from a JSON Lines file, and `--state` (or `SD_ADAPTER_STATE`) to choose where the adapter keeps its files; the default is `~/.skill-dreaming`, outside any checkout. Several processes can share one state folder: runs of a project never overlap, and a run is marked interrupted only when no process still holds it.

## In the Repository

| Path | Holds |
| --- | --- |
| `.skill-dreaming/skills/<name>/SKILL.md` | A learned skill, readable by people and agents |
| `.skill-dreaming/records/<name>.json` | Its record: trigger, steps, evidence, confidence, relations, and the fingerprint of the text the adapter wrote |
| `.skill-dreaming/history/<name>.<batch>.json` | Versions that were updated, replaced, or retired for capacity |
| `.skill-dreaming/operations.jsonl` | One line per operation |
| `.skill-dreaming/.claude-plugin/plugin.json` | Makes the folder a plugin folder for agents that load one |

Skills in `.claude/skills/`, or in any other folder listed in `Layout.team`, belong to the team. The adapter reads their names so that it never proposes them again and never changes them.

## Tests

```bash
python -m unittest discover -s recent_commit/tests -v
```

The tests run offline. They replay recorded `gh` output, use a local bare repository as the GitHub remote, and never call a model provider.

## Safety

The GitHub source only reads. Publishing works in a separate worktree, opens a draft pull request, and leaves the decision to the team's review. Prompts carry pull request text and code, so use a model provider that your organization approves for the repository. Model answers are parsed as data, and skill names are checked before they become folder or file names.
