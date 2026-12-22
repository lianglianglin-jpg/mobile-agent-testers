# Failure modes

What goes wrong in real runs, how the tool tells you, and what to do. Numbers come from public runs; the run IDs link to their logs.

## The agents

| What happens | How you see it | What to do |
|---|---|---|
| A finding is wrong or a duplicate | the Evidence column of `SUMMARY.md` says what backs it besides the agent's word, and `none` when it cites no screenshot ([docs/triage.md](triage.md)) | read the screenshots before filing anything. On AnkiDroid, 83 reports gave 43 distinct issues after grouping, and only the ones marked in [the run page](runs/ankidroid-10.md) were checked by hand |
| The agent runs out of turns before its goal | run status `out of actions` on the run page | the limit is 400 turns per agent; narrow the brief to one feature rather than raise it |
| The agent goes round in circles | it is told after 6 screenshots with nothing new, and gets no more after 12; it shows as `looped` under "How each agent did" in `SUMMARY.md` | look at its last screenshots: often a screen it cannot pass. `LOOP_LIMIT` changes the limit ([docs/ci.md](ci.md)) |
| The agent spends too much | run status `stopped at its spending limit`, `out of budget` in `SUMMARY.md` | the limit is $3 per agent, `MAX_BUDGET_USD` changes it. Claude Code only: Codex, Gemini and OpenCode are stopped by loops and turns |
| The phone shows nothing | `no screen`: no screenshot, or half of them could not be read | run it again; with `FAIL_ON=agent` such a run is red instead of silently empty |
| Usage limit, refused key, no credit, rate limit, overloaded API | one status line per persona and an annotation ([scripts/agent_status.py](../scripts/agent_status.py)) | the annotation says which secret to set again or how to run fewer personas at once |
| The app needs a login, a payment or a real backend | the agent reports it is stuck at that screen | put a test account in the `TEST_ACCOUNT` secret ([docs/fixtures.md](fixtures.md)), or point the brief past that screen. Never real accounts |
| The app shows ads, analytics or A/B variants | variants show up as different screens between personas | block the hosts with `block_hosts`, and pin the variant in the build when you can |
| A tap is refused on iOS | the agent says the tap did nothing; seen on LocalSend in December 2026 | a known limit of the iOS tools; the Android personas of the same run are not affected |
| Cheaper models miss more | fewer findings for the same mission | Sonnet is the default; whether Haiku's reports are as good is not measured yet ([cost page](runs/cost-2026-12.md)) |

## The replay (Android, experimental)

A replay never says `pass` for a path it did not finish. It stops at the first step it cannot do and says which one, why, and what came before, for example `stopped at step 7 of 22 (target_not_found, tapOn by name, after tapOn by name, eraseText, inputText)`. In the ECR paper's LocalSend evaluation, no injected regression ended green. But a replay that stops is not a bug in your app until you check it, and many stops are drift between the run and the replay:

| Cause | Seen in | Effect |
|---|---|---|
| A first-launch screen (permission, "All files access", outdated WebView) that the agent passed but the replay does not meet in the same state | AnkiDroid 2.25.3, run [50371056042](https://github.com/pierridotite/mobile-agent-testers/actions/runs/50371056042): 0 of 10 first replays passed, all stopped at step 3 | every replay stops early |
| A dialog or the keyboard left open after typing | LocalSend v1.19.1, run [50371068290](https://github.com/pierridotite/mobile-agent-testers/actions/runs/50371068290): 4 of 10 first replays passed | stops right after `inputText` |
| A target named by content that changes per run (a random device name) | same LocalSend run | `target_not_found` |
| A relaunch, or a dialog barrier with a localized label | same LocalSend run | stops after the relaunch or at the barrier |
| Dirty state from an earlier step (data, permissions, login) | any app with a backend | the path is valid on a fresh install only |

What helps: for a permission or a file asked at first launch, [a fixture](fixtures.md) that gives it before the agent and before each replay. For the rest, replay on a fresh emulator from the same build, name targets by id rather than by text where the app has ids, and add a check on the map only for paths that replayed green at least once. With `replay_traces`, `-f repair=N` lets a model propose a fix for the broken step, each proposal checked by `ecr repair`; it uses your model credit and is off by default.

## What this tool does not tell you

- That a path is still valid after a large redesign: the replay stops, it does not adapt.
- How flaky a run is from one run alone. Repeated runs are in [the reliability ledger](reliability.md); a single run's numbers are still one sample.
