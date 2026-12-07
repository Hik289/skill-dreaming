# Pre-registration

Written on 2026-12-05, before attempts 4–6 ran. The outcome is added at the end.

**Question.** Can the 266 Python tasks reach 93%? That means 240 of the 258 valid tasks (the 8 invalid tasks are listed in `data/invalid_tasks.json`), with the same method and more attempts.

**What changes.** Only the number of attempts: attempts 4–6 for each arm, and three new pools.

- These stay the same as in the three-attempt run of 2026-11-29/30: the agent, the prompts, the skills (`data/skills.json`), the clean-container checks, the feedback, the review, the judge prompt, the three shuffled votes and the official grading.
- That run's attempts 1–3, their gradings and its selections for the pools `base`, `skills`, `mixed_k3` and `mixed_k4` are kept unchanged.

**Pools.** Every pool uses the same judge: three votes with seeded shuffled orders, majority wins. The judge is called only where the members' official outcomes differ.

- `skills_k6` = `skills_1` to `skills_6`. **Primary.**
- `base_k6` = `base_1` to `base_6`.
- `mixed_k6` = `skills_1` to `skills_3` + `base_1` to `base_3`.

**Primary endpoint.** `skills_k6` selected on the 258 valid tasks. Success means at least 240 (93.0%).

- Every pool is reported whatever the result.
- The three-attempt result (238) stays the result for three attempts.
- A later pairwise re-selection of the three-attempt pools is not used.

**Infrastructure.**

- Attempts cut short by the infrastructure are rerun.
- Gradings with the infrastructure signature are re-graded. The signature is container exit -1, no parsed tests and about 300 s.
- Neither is ever scored as wrong.

**Skill file.** The md5 of the skill blocks was recorded as `e4e565da3d8fbb4246b4e8a8a05e4f7a`. This is the md5 of `data/skills.json`.

**Outcome (added 2026-12-06).** `skills_k6` selected 240 of the 258 valid tasks (93.0%), which meets the threshold. `base_k6` selected 238 and `mixed_k6` 237. Attempts cut short by rate limits were rerun; no grading of attempts 4–6 had the infrastructure signature.
