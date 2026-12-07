# Skill Dreaming on SWE-bench Pro (Python): 93.0% with Opus 5.5

This folder contains everything behind our December 2026 result on the 266 Python tasks of the public SWE-bench Pro set (`ansible/ansible`, `internetarchive/openlibrary`, `qutebrowser/qutebrowser`):

- the agent prompt;
- the skill library and the exact skill block each task received;
- the clean-container checks, the independent review and the feedback loop;
- six attempts per arm, and the judge that picks one patch;
- grading with the official harness;
- the outcome of every attempt on every task, and the 266 patches chosen for the primary result.

Every model call used Opus 5.5: the coding agent, the reviewer, the judge and the skill-library stages.

## Result

**240 of the 258 valid tasks are resolved (93.0%).** Counting the 8 invalid tasks as failures, that is 240 of 266 (90.2%).

The primary pool, the 258-task denominator and the 240-task threshold were fixed before attempts 4–6 ran (see [PREREGISTRATION.md](PREREGISTRATION.md)).

| Pool: the attempts the judge chooses from | Selected (of 258) | Any attempt passes (of 258) |
| --- | ---: | ---: |
| **Skill Dreaming: 6 attempts with skills (`skills_k6`, primary)** | **240 (93.0%)** | 242 (93.8%) |
| 6 attempts without skills (`base_k6`) | 238 (92.2%) | 238 (92.2%) |
| 3 with skills + 3 without (`mixed_k6`) | 237 (91.9%) | 241 (93.4%) |
| 3 attempts with skills (`skills`) | 238 (92.2%) | 239 (92.6%) |
| 3 attempts without skills (`base`) | 235 (91.1%) | 237 (91.9%) |
| mini-swe-agent with its original prompt, one attempt | 223 (86.4%) | |

- **Single attempts.** With skills, single attempts resolve 225–234 tasks (mean 229.5, 89.0%). Without skills they resolve 225–232 (mean 228.2, 88.4%).
- **Paired comparisons** (exact McNemar test):
  - against original mini-swe-agent: 18 tasks only `skills_k6` solves, 1 only the baseline solves, p < 0.001;
  - against `base_k6`: 3 vs 1, p = 0.63;
  - against 3 attempts with skills: 3 vs 1, p = 0.63.
- **What each arm is.**
  - "Without skills" is the same agent, checks, review and judge with an empty skill block.
  - "Original mini-swe-agent" is the unmodified mini-swe-agent SWE-bench prompt, one attempt, no checks, review or judge.
- **How the judge is used.** It sees only the request, the candidate patches and their visible check and review results. It never sees hidden tests or grades.
  - It was called only on tasks where the attempts' official outcomes differ. On the other tasks every choice scores the same, so the score equals that of judging every task.
  - A deployment would call it whenever two or more distinct patches exist.
- **Invalid tasks.** Even the gold patch fails these 8 tasks in the official environment. They are listed with reasons in [`data/invalid_tasks.json`](data/invalid_tasks.json), and no attempt in any condition resolves them.
  - 6 openlibrary tasks have pass-to-pass test IDs that contain the current year.
  - 1 ansible task needs a fail-to-pass test ID that the official parser never produces.
  - 1 ansible task has the problem statement `nan`.

Results by repository (selected `skills_k6`, out of all tasks in each repository): ansible 90/96, openlibrary 77/91, qutebrowser 73/79.

`python report.py` recomputes every number in this section from [`data/results.json`](data/results.json).

## How It Works

**1. Skill library** ([`library.py`](library.py)). Each repository is processed separately, with its tasks in base-commit time order.

- **Screen.** For each task, earlier merged changes in the first-parent history of the task's base commit are ranked by BM25 and file overlap. The model labels each change usable, repairable, outdated, irrelevant or unsafe.
- **Distill.** Every usable or repairable change is distilled into at most two reusable skills, from the change alone: title, description and diff, without the task text. A skill records where the code lives, how the repository implements such changes, and pitfalls. It also records how the repository's tests for that area are written: patch targets, fixtures and the exact formats they assert.
- **Maintain.** New skills are aligned with related active skills through `ADD`, `UPDATE`, `SPECIALIZE`, `EXTEND`, `CONFLICT`, `SUPERSEDE` and `KEEP`. The library is snapshotted after each task.
- **Select.** From the task's snapshot, only skills whose source changes are all ancestors of the task's base commit are eligible. The model picks at most three of them, and they are rendered as Markdown notes.

In our run, 233 of the 266 tasks received a skill block (2.0 skills and about 9,400 characters on average).

**2. Coding agent** ([`runner.py`](runner.py), `actor`).

- It is mini-swe-agent 2.4.6's `DefaultAgent`, with a 250-step limit and a 50-minute limit per attempt.
- The prompt is in [`data/agent_config.json`](data/agent_config.json). It holds the request, the skill block (empty in the arm without skills), a work procedure, and the execution and submission checks.
- Every shell command runs with `pipefail` and a failure marker.
- The container's Git history is cut back to ancestors of the base commit, so later commits cannot be read.

**3. Checks on every submission** (`validate`).

- The patch is applied to the base commit in a clean container.
- **The agent's own checks.** It must write one to three validation commands. They run with and without the patch, and at least one must fail without it and pass with it.
- **Nearby existing tests.** Up to five test files near the changed code run with the task's official run script and parser. A test that passes at the base but fails with the patch is a regression.
- **Undefined names.** Newly undefined names are found with pyflakes.
- **Independent review.** A separate model call lists every concrete item the request states, with a verdict for each: ok, missing, different or partial.
- **Feedback.** All problems go back to the agent, with at most two feedback rounds. The last patch submitted is the one graded.

**4. Attempts and selection** (`pair`, `judge`, `select`).

- Each arm makes six independent attempts per task: `base_1..6` without skills and `skills_1..6` with skills.
- The judge sees the request and the distinct candidate patches, each under a letter. With each patch come its check and review results, never any evaluation.
- It votes three times with differently shuffled orders, and the majority wins.

**5. Grading** ([`grading.py`](grading.py)). A task counts as resolved when three things hold:

- the patch applies;
- test results are parsed;
- every `FAIL_TO_PASS` and `PASS_TO_PASS` test of the official dataset passes.

The run scripts, parsers and Dockerfiles come from the [official SWE-bench Pro repository](https://github.com/scaleapi/SWE-bench_Pro-os) at commit `ca10a60a5fcae51e6948ffe1485d4153d421e6c5`.

## Files

| Path | Contents |
| --- | --- |
| `runner.py` | Agent, clean-container checks, review, feedback, six attempts per arm, grading, judge and run summary |
| `mechanisms.py` | Command guard, submission parsing, validation-plan checks, undefined-name check, Git history isolation |
| `regression.py` | Choice of nearby existing test files |
| `grading.py` | Official SWE-bench Pro grading in Docker; also re-grades a predictions file |
| `library.py` | Skill library: screening, distillation, maintenance, selection and rendering |
| `report.py` | Every number above, computed from `data/results.json` or from a new run's `summary.json` |
| `common.py` | Model calls and paths |
| `data/agent_config.json` | mini-swe-agent configuration, including the full prompt template |
| `data/skills.json` | The skill block and skill IDs each task received in our run |
| `data/library/` | The three skill libraries (`*.library.json`), their per-task snapshots and operation logs, and the screening labels |
| `data/tasks.json`, `data/invalid_tasks.json` | The 266 task IDs, and the 8 invalid tasks with reasons |
| `data/results.json` | For every task: the official outcome of all 12 attempts, each pool's choice, the original mini-swe-agent outcome, and token accounting |
| `data/predictions_skills_k6.json` | The 266 patches chosen from the six attempts with skills |
| `PREREGISTRATION.md` | The protocol fixed before attempts 4–6 |

## Reproduce

You need Linux with Docker, Python 3.11 and an Anthropic API key. Set `SD_MODEL` to the Opus 5.5 model ID. Task images (`jefzda/sweap-images`) are pulled from Docker Hub for each task and removed afterwards.

```bash
cd swebench_pro_python
python -m pip install -r requirements.txt
git clone https://github.com/scaleapi/SWE-bench_Pro-os.git workspace/SWE-bench_Pro-os
git -C workspace/SWE-bench_Pro-os checkout ca10a60a5fcae51e6948ffe1485d4153d421e6c5
export ANTHROPIC_API_KEY=your-key
export SD_MODEL=your-model-id
python runner.py prepare
python runner.py run --workers 5
python report.py workspace/run/summary.json
```

`prepare` reads the task statements, base commits and images from the official dataset file. Each worker runs one task's twelve attempts at the same time, so lower `--workers` on a small machine. To stop after the current tasks, create `workspace/run/STOP`.

To check the published result without running the agents:

```bash
python report.py
python grading.py data/predictions_skills_k6.json --workers 4
```

The first command recomputes the tables from the released outcomes. The second re-grades the 266 chosen patches with the official harness.

The released `data/skills.json` is the file used in our run. To rebuild the skill library instead (new model calls give a different library):

```bash
for repo in ansible/ansible internetarchive/openlibrary qutebrowser/qutebrowser; do
  git clone --mirror "https://github.com/$repo.git" "workspace/repos/${repo/\//__}.git"
done
python library.py --workers 8
SD_PRO_SKILLS=workspace/run/library/skills.json python runner.py run --workers 5
```

| Variable | Purpose |
| --- | --- |
| `SD_MODEL` | Opus 5.5 model ID, used for every call (required) |
| `ANTHROPIC_API_KEY` | API key (required) |
| `ANTHROPIC_BASE_URL` | Optional endpoint; defaults to the public Anthropic API |
| `SD_PRO_OFFICIAL` | Official SWE-bench Pro checkout; default `workspace/SWE-bench_Pro-os` |
| `SD_PRO_RUN` | Run directory; default `workspace/run` |
| `SD_PRO_SKILLS` | Skill blocks for the arm with skills; default `data/skills.json` |
| `SD_PRO_REPOS` | Bare mirrors used by `library.py`; default `workspace/repos` |

**What to expect**

- **Variation between runs.** Results vary from run to run: in ours, single attempts on the same tasks ranged from 225 to 234.
- **Our own run differed in three ways.**
  - Attempts 1–3 and the three-attempt selections ran on 2026-11-29/30, and attempts 4–6 on 2026-12-05/06, with the same code. `runner.py` runs all six at once.
  - Our calls went through an API gateway that adds a one-line metadata block to the system prompt.
  - Attempts cut short by infrastructure errors were rerun, and gradings that failed for infrastructure reasons were repeated. These are attempts that end in any state other than `Submitted`, `LimitsExceeded` or `RepeatedFormatError`, and gradings with container exit `-1` and no parsed tests. None of them was scored as a failure.
- **Cost of our run.** All 3,192 attempts together used:
  - 61,773 agent calls;
  - 1.87 billion prompt tokens (95% cache reads) and 34 million output tokens;
  - 5,069 review calls and 468 judge calls;
  - about 300 hours of agent time.

## Earlier Result

The earlier Skill Dreaming result on SWE-bench Pro, 88 of 100 tasks (88.0%, against 79 without skills, also with Opus 5.5), used a 100-task subset of these three repositories. It made one attempt per task, with skills retrieved from earlier pull requests and no choice among attempts. Its driver is [`miniagent/rebuild_a2_driver.py`](../miniagent/rebuild_a2_driver.py). This folder is a separate, later setup.
