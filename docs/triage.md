# How reports are merged and backed

`collect.sh` writes `SUMMARY.md` with no model. [scripts/triage.py](../scripts/triage.py) does two things: it merges the reports that describe the same bug, and it says what backs each issue besides the agent's word.

## Same bug

Two reports are merged when their titles share enough of the words that are rare in this run. Words of one family count as one ("truncated", "cut", "clipped"). Texts quoted from the app are left out, because they change with the language. Two reports of the same tester are never merged, unless their titles are identical. The same reports always give the same groups.

Measured on the two published runs, against the groups published with them:

| Run | Reports | After merging | Published groups | Merged pairs that are right | Right pairs it finds |
|---|---|---|---|---|---|
| [LocalSend](runs/localsend-20.md), grouped by hand | 103 | 74 | 48 | 97% | 31% |
| [AnkiDroid](runs/ankidroid-10.md), grouped by Claude | 83 | 56 | 43 | 95% | 43% |

It would rather leave a duplicate than hide a bug inside another one, so expect some duplicates. The word families were written after reading these two runs, so expect somewhat less on yours. What is alike but not enough is listed under "Maybe the same bug", and every merge lists its reports. The name of the screen is not used: it added wrong merges.

`SUMMARY_GROUPING=1` groups by meaning instead, with one call on your Claude login.

## Severity and evidence

**Severity** is the agent's opinion, never changed. **Class** comes from the words of the title: crash, accessibility, layout, translation, copy... **Evidence** comes from the tools:

| Evidence | What it means |
|---|---|
| `crash` | the system logged a crash of the app, or that it stopped responding, at a screenshot the report cites |
| `stuck` | at a cited screenshot, three actions in a row or more changed nothing on the screen |
| `measured` | the report is about accessibility, and the check of the screen tree finds a problem of that kind on a cited screenshot |
| `text found` | a text quoted in the title is on a cited screenshot |
| `screenshot` | there is a screenshot to look at, and nothing more |
| `none` | the report cites no screenshot, or one that was never taken |

`replayed` is added when the agent's path was replayed with no model (`replay_path=true`, Android) and found the next control on the cited screenshot again. The steps to get there work. It does not say that the bug was seen again.

An issue backed by a crash comes first and one with no evidence comes last. The others follow the agent's severity. Evidence says that the report points at something real, not that it is a bug: open the screenshot before you file it.

Crashes the system logged are listed on their own too, with whether a report mentions them.

`python3 scripts/draft_issues.py runs/<id>` puts the evidence in each draft and, when the path was recorded (Android), the steps from a fresh start to the screenshot.
