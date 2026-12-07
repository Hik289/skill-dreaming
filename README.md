<div align="center">

<h1 align="center">Skill Dreaming</h1>

<h3 align="center">Learning from pull requests to extend and maintain evolving repositories.</h3>

<p align="center">
  <a href="https://arxiv.org/abs/2610.36188"><img src="https://img.shields.io/badge/arXiv-2610.36188-b31b1b" alt="arXiv:2610.36188"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-3da639" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&amp;logoColor=white" alt="Python 3.10+">
</p>

<p align="center">
  <a href="#-overview"><b>Overview</b></a> &nbsp;·&nbsp;
  <a href="#-news"><b>News</b></a> &nbsp;·&nbsp;
  <a href="#-results"><b>Results</b></a> &nbsp;·&nbsp;
  <a href="#-workflow"><b>Workflow</b></a> &nbsp;·&nbsp;
  <a href="#-install"><b>Install</b></a> &nbsp;·&nbsp;
  <a href="#-use"><b>Use</b></a> &nbsp;·&nbsp;
  <a href="#-citation"><b>Citation</b></a>
</p>

</div>

## 📖 Overview

<div align="center">

![Skill Dreaming: PR-guided skill generation, alignment, and repository maintenance](assets/main_figure.png)

<sub>[PDF with selectable text](assets/main_figure_selectable.pdf) | [SVG with selectable text](assets/main_figure_selectable.svg)</sub>

</div>

Pull requests capture more than code changes. They reveal how features fit into a repository, which abstractions to reuse, and what testing, documentation, configuration, or compatibility work a complete change requires. **Skill Dreaming** turns these development records into reusable, repository-specific skills. For each new request, it draws on the current repository, earlier PRs, and existing skills to generate and align the skills needed for implementation and maintenance. Subsequent PR outcomes inform the next round of updates, allowing the skill library to evolve with the repository while model weights remain fixed.

## 🔥 News

- **[2026-12-06] 🏆 Opus 5.5 reaches 93.0% on the Python tasks of SWE-bench Pro.** Skill Dreaming combines repository skills learned from earlier pull requests with three other steps: clean-container checks, an independent review against the request, and a judge that picks one of six attempts. It resolves 240 of the 258 valid Python tasks (93.0%), or 240 of all 266 (90.2%). Our earlier result was 88 of 100 (88.0%) on a 100-task subset, with one attempt per task. [`swebench_pro_python/`](swebench_pro_python) holds everything needed to reproduce the run: the agent prompt, the skills each task received, the skill library, the review and judge prompts, the runner and the grading. It also holds the protocol fixed before the last three attempts ran, every attempt's outcome and the 266 chosen patches.

- **[2026-12-02] 🚀 Recent commit: Skill Dreaming now runs inside any app.** Coding agents, IDE extensions, review bots, CI services, and internal developer platforms can now learn repository skills from the pull requests a team has already merged. The new adapter in [`recent_commit/`](recent_commit), `skill_dream_adapter`, ranks merged pull requests to find the kinds of work the team repeats, distills a new skill only after at least two pull requests show the same procedure, aligns each proposal with the learned skills through the seven operations, and publishes approved skills to the repository as a draft pull request for the team to review. Every session the application starts can then receive the learned skills as context or as a plugin folder. The replay and verified-learning code is unchanged.

  ```python
  from skill_dream_adapter import CommandModel, GitHubCLI, GitHubPublisher, SkillDreaming

  dreaming = SkillDreaming(
      source=GitHubCLI(),
      model=CommandModel('your-agent-cli --print'),
      state='~/.your-app/skill-dreaming',
      publisher=GitHubPublisher(),
  )

  repo = 'path/to/checkout'
  dreaming.run(repo)
  for draft in dreaming.drafts(repo):
      print(draft.skill_md)
      dreaming.accept(repo, draft.id)
  dreaming.publish(repo)

  context = dreaming.deliver(repo).context
  ```

  The application supplies where pull requests come from (GitHub through `gh`, or any review system through JSON), the model that reads them (a function, a command-line agent, or the Anthropic API), and, optionally, how approved skills are published. Install it with `pip install ./recent_commit`. Applications written in other languages can follow the same steps through `python -m skill_dream_adapter`, which prints JSON. See [recent_commit/README.md](recent_commit/README.md).

## 📊 Results

Both results are on SWE-bench Pro (public set) in its three Python repositories, `ansible/ansible`, `internetarchive/openlibrary` and `qutebrowser/qutebrowser`. Both use Opus 5.5 and the official grading.

| | 2026-10 | 2026-12 (new) |
| --- | --- | --- |
| Tasks | 100-task subset | All 266 Python tasks (258 valid) |
| Setup | One attempt with skills retrieved from earlier pull requests | Skills, clean-container checks, independent review, and a judge choosing among six attempts |
| Without skills | 79/100 (79.0%) | 238/258 (92.2%), same setup without skills |
| **Skill Dreaming** | **88/100 (88.0%)** | **240/258 (93.0%)**; 240/266 (90.2%) |
| Code | [`miniagent/rebuild_a2_driver.py`](miniagent/rebuild_a2_driver.py) | [`swebench_pro_python/`](swebench_pro_python) |

The 258 valid tasks leave out 8 tasks that even the gold patch fails in the official environment. On those 258 tasks, the unmodified mini-swe-agent prompt with one attempt resolves 223 (86.4%). [swebench_pro_python/README.md](swebench_pro_python/README.md) gives the protocol, the per-task outcomes and how to rerun or re-grade.

## 🧩 Workflow

The verified-learning workflow follows a sequential loop:

1. **Retrieve relevant PR records.** Identify code relevant to the request and retrieve earlier PRs. Exclude the held-out target PR and any records unavailable at the time of the request.
2. **Construct and verify candidate changes.** Reuse historical patterns, repair outdated approaches, or synthesize a new implementation. Run repository tests and configured checks before treating a candidate as a successful record for skill learning.
3. **Distill and align skills.** Extract reusable procedures, constraints, maintenance requirements, and validation steps. Compare them with existing skills to decide what to retain, revise, extend, specialize, or replace, and identify incompatible rules.
4. **Retrieve and inject applicable skills.** Select relevant active skills, filter out stale records, and prevent conflicting alternatives from being used together. Fit complete skill instructions within the available context budget.
5. **Implement, maintain, and learn.** Use the selected skills to produce the feature and its associated maintenance changes. Check the result, attempt repair within the allotted budget, and record outcomes and skill usage for subsequent requests.

The active skill pool is bounded. Replaced skills and records removed to meet the capacity limit are archived, preserving their history and the decisions behind each update. Pool capacity, the number of retrieved skills, and the size of the injected context are controlled separately.

## 💻 Install

Python 3.10 or later and Git are required.

```bash
git clone https://github.com/Hik289/skill-dreaming.git
cd skill-dreaming
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
skill-dream --help
```

## 🚀 Use

Start with an existing Git repository and a task manifest ordered by time. Initialize a skill store for that repository, optionally populate it from accepted historical PRs, and replay the requests in sequence.

**Default replay** generates a patch from the recorded base checkout and previously learned skills. It evaluates the patch before learning from the observed target PR, making those skill updates available only to **later requests**. Candidate plans are ranked heuristically; selecting a plan does not verify an implementation.

**Verified learning** constructs and tests candidate changes, then distills and aligns skills **before the final implementation**. The final coding agent receives the resulting skill instructions, not a completed candidate patch to copy. The held-out target change remains unavailable until final evaluation is complete.

In both modes, each task starts from its recorded repository state. Generated patches are not automatically merged or carried forward as the next task's base. See [Running the code](docs/reproduction.md) for input formats, temporal filtering, benchmark setup, and optional drivers.

The [three-repository example](examples/pro_3repo/README.md) includes two 600-skill snapshots, their referenced historical PR records, and a local credential template.

Run generated code in a suitably restricted environment. A Git worktree separates working copies; it is not a security sandbox.

## 🔧 Configure

Use [.env.example](.env.example) and [configs/agent.example.json](configs/agent.example.json) as configuration templates. Choose models and configure provider access locally; keep credentials, datasets, and generated outputs out of version control. Detailed setup instructions are in [Running the code](docs/reproduction.md). Model-backed runs may incur provider charges, while the offline checks below make no model calls.

## 📁 Code Layout

| Path | Purpose |
| :-- | :-- |
| `skill_dream/skill_store.py` | Skill storage, relationships, retrieval, usage tracking, and archival |
| `skill_dream/skill_context.py` | Source-date filtering, conflict handling, and context-limited skill injection |
| `skill_dream/workflow.py` | Candidate construction and verification, maintenance planning, and bounded repair |
| `skill_dream/pipeline.py` | Sequential task replay, patch evaluation, and outcome recording |
| `recent_commit/` | Recent commit: the `skill_dream_adapter` package, which learns skills from merged pull requests inside any application |
| `swebench_pro_python/` | The 93.0% SWE-bench Pro setup: agent prompt, skill library and skill blocks, checks, review, six attempts, judge, grading and per-task results |
| `verified_a2_driver.py`, `verified_a2_driver_sonnet.py` | SWE-bench Verified patch generation with separate local skill pools |
| `verified_external_driver.py` | Method-inspired retrieval adapters, not official method implementations |
| `verified_eval.py`, `verified_eval_iso.py` | Wrappers for the official SWE-bench Verified evaluation harness |
| `miniagent/rebuild_a2_driver.py` | SWE-bench Pro patch generation |
| `scripts/legacy/` | Historical pool-building and analysis utilities; some require external adapters |
| `scripts/release_check.py` | Checks for exposed credentials, private paths, concrete model IDs, and excluded release files |
| `tests/` | Offline tests for temporal filtering, skill persistence, workflow behavior, and release checks |

The [Skill dataclass](skill_dream/skill_store.py) defines how skills are stored. Alignment supports seven operations: `ADD`, `UPDATE`, `SPECIALIZE`, `EXTEND`, `CONFLICT`, `SUPERSEDE`, and `KEEP`. Proposed operations are validated before they are applied; invalid decisions fall back to adding a new skill or updating an existing one. Replacing a skill requires an explicit replacement relation and a later source date, not merely overlapping keywords. Conflicting alternatives remain in the store but are not injected together.

## ✅ Check the Code

Run the release checks, offline tests, and command-line help:

```bash
python scripts/release_check.py --staged
python -m unittest discover -s tests -v
python -m skill_dream.cli --help
```

## 📝 Citation

Please cite our paper if you use Skill Dreaming in your research:

```bibtex
@misc{song2026skilldreaming,
  title         = {Skill Dreaming: Evolving Repository Skills through Pull Request Streams},
  author        = {Xinyuan Song and Hasibul Haque and Jay Somasundaram and Ryan Turner and Bowen Zhu and Liang Zhao},
  year          = {2026},
  eprint        = {2610.36188},
  archivePrefix = {arXiv},
  primaryClass  = {cs.AI},
  url           = {https://arxiv.org/abs/2610.36188}
}
```
