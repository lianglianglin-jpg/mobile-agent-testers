# Limits and exit codes in CI

By default a run only warns. An agent's findings can be wrong, so they never turn a run red. You can choose three facts that do.

All these settings are repository variables (Settings > Secrets and variables > Actions > Variables), or CI/CD variables on GitLab. None is required.

```bash
gh variable set FAIL_ON --body "crash replay"
gh variable set MAX_BUDGET_USD --body 1
```

| Variable | Default | What it does |
|---|---|---|
| `FAIL_ON` | empty: only warn | the facts that turn a tester's job red, see below |
| `MAX_BUDGET_USD` | `3` | Claude Code stops an agent that has spent this much. `0`: no limit. With `llm_base_url` there is no default, since Claude Code does not know the provider's prices. Codex, Gemini CLI and OpenCode do not report a cost while they run, so it does not stop them |
| `LOOP_LIMIT` | `12` | screenshots in a row with nothing new before the agent gets no more of them. It is told halfway. `24` for `bug_report` and for the map's agent, which go back over the same screens on purpose. `0`: no limit |

On 20 real testers of LocalSend, the longest stretch with nothing new was 3 screenshots, and the most expensive agent of the published runs cost $0.56. The defaults are far above both: they stop an agent that went wrong, not one that works.

## What can turn a run red

| Word in `FAIL_ON` | The job fails when | Read from |
|---|---|---|
| `crash` | the app crashed or stopped responding | the system log of the emulator, the crash reports of the Simulator. Not on the web, where nothing logs it |
| `replay` | a kept trace (`replay_traces`) gave what it recorded in none of its replays | `replays.json`. A replay the tools could not run does not count |
| `agent` | the agent did not test the app: model refused or out of credit, or no screen it could read | the tools' notes and the end of the agent's command |

Without the word, the same fact is a warning on the run page. A word that is not in this table stops the run before any build, so a typing error cannot leave a gate open.

No word reads the agent's report. To block a merge on a bug an agent found, keep its path as a trace once you have checked it, and use `replay`: [docs/replay.md](replay.md).

## Exit codes of a tester

| Code | Meaning |
|---|---|
| 0 | the tester ran. It may have found bugs: read `SUMMARY.md` |
| 3 | a fact named in `FAIL_ON` is true |
| 1, or another code | the run itself broke: build, install, invalid settings or fixture |

The results are encrypted and uploaded in every case.

## How each agent did

Each tester leaves `facts.json` in its results, and `SUMMARY.md` turns them into one table: how the agent ended, turns, cost, screenshots, how many were different, and how many actions changed nothing. It ends as `ok`, `looped`, `out of budget`, `out of turns`, `no report`, `no screen` or `model api`. Read it first: a report by an agent that looped says more about the agent than about the app.

The notes behind it (`progress.jsonl`) are written outside the only folder the agent can write in.
