"""scripts/triage.py: which reports are the same bug, and what backs each of them, with no model."""
import json
import sys
import tempfile
import unittest
from itertools import combinations
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import draft_issues  # noqa: E402
import summarize  # noqa: E402
import triage  # noqa: E402


def report(persona, title, severity="minor"):
    return {"persona": persona, "title": title, "severity": severity}


def published(name):
    """(reports, the published group of each) of a run in docs/runs/data."""
    data = json.loads((ROOT / "docs/runs/data" / name).read_text(encoding="utf-8"))
    reports, truth = [], []
    for agent in data["agents_detail"]:
        for r in agent["reports"]:
            truth.append(r.get("group") or f"alone {len(reports)}")
            reports.append(report(agent["persona"], r["title"]))
    return reports, truth


def pairs(groups):
    return {pair for g in groups for pair in combinations(sorted(g), 2)}


class SameBug(unittest.TestCase):
    def test_other_words_for_the_same_thing_are_merged(self):
        groups, _ = triage.group([
            report("anna", "Icon buttons have no accessible name"), report("kenji", "Unlabelled icon buttons"),
            report("malik", "App crashes when the file is saved")])
        self.assertEqual(groups, [[0, 1], [2]])

    def test_one_tester_never_reports_the_same_bug_twice(self):
        groups, maybe = triage.group([report("anna", "Save button cut off"), report("anna", "Save button truncated")])
        self.assertEqual(groups, [[0], [1]])
        self.assertEqual(maybe, {})

    def test_identical_titles_are_one_bug_whoever_wrote_them(self):
        groups, _ = triage.group([report("anna", "Typo in footer"), report("anna", "typo in FOOTER "), report("malik", "Typo in footer")])
        self.assertEqual(groups, [[0, 1, 2]])

    def test_texts_quoted_from_the_app_do_not_count(self):
        self.assertEqual(triage.words_of("Label 'Jogo da velha' is wrong"), triage.words_of("Label \"Tres en raya\" is wrong"))
        self.assertEqual(triage.quoted("Shows 'Erro' only, then “Annuler…”"), ["Erro", "Annuler"])
        self.assertEqual(triage.quoted("The app doesn't say it isn't saved"), [])

    def test_same_groups_whatever_the_run(self):
        reports, _ = published("localsend-20.json")
        self.assertEqual(triage.group(reports), triage.group(list(reports)))

    def test_very_large_runs_merge_identical_titles_only(self):
        with mock.patch.object(triage, "MAX_REPORTS", 1):
            groups, maybe = triage.group([report("anna", "Icon with no name"), report("kenji", "Icons without names"), report("olga", "Icon with no name")])
        self.assertEqual((groups, maybe), ([[0, 2], [1]], {}))

    def test_nothing_to_group(self):
        self.assertEqual(triage.group([]), ([], {}))
        self.assertEqual(triage.group([report("a", "???"), report("b", "!!!")])[0], [[0], [1]])

    def test_the_numbers_in_the_docs_are_those_of_the_published_runs(self):
        for name, reports_in, issues_out, share_right in (("localsend-20.json", 103, 74, 0.97), ("ankidroid-10.json", 83, 56, 0.95)):
            reports, truth = published(name)
            groups, _ = triage.group(reports)
            made = pairs(groups)
            right = {(i, j) for i, j in made if truth[i] == truth[j]}
            self.assertEqual((len(reports), len(groups)), (reports_in, issues_out), name)
            self.assertAlmostEqual(len(right) / len(made), share_right, delta=0.005, msg=name)

    def test_class_of_a_report(self):
        for title, kind in (("App crashes on rotate", "crash"), ("Icon has no accessible name", "accessibility"),
                            ("Title truncated at 200%", "layout and text size"), ("Label left in English", "translation"),
                            ("Clock drift, likely an emulator problem", "likely test artefact"), ("Odd order", "other")):
            self.assertEqual(triage.kind_of(title), kind)
        self.assertLessEqual({name for name, _ in triage.KINDS}, set(summarize.CLASSES))


class Run(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def add(self, persona, issues=None, notes=(), shots=(), **files):
        folder = self.root / persona / "results" / persona
        folder.mkdir(parents=True)
        if issues is not None:
            (folder / "findings.json").write_text(json.dumps({"score": 6, "issues": issues}), encoding="utf-8")
        for nn in shots:
            (folder / f"{nn}.png").write_bytes(b"png")
        if notes:
            (folder / "progress.jsonl").write_text("".join(json.dumps(n) + "\n" for n in notes), encoding="utf-8")
        for name, data in files.items():
            (folder / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")
        return folder


class Evidence(Run):
    def back(self, folder, title, *screens):
        return triage.back(title, triage.cited({"screens": list(screens)}), triage.tester(folder))

    def test_from_the_strongest_to_the_weakest(self):
        notes = [{"nn": "01", "state": "a", "texts": ["Welcome back"]},
                 {"nn": "02", "state": "b", "accessibility": "2 with no name"},
                 *({"nn": f"0{n}", "state": "c"} for n in (3, 4, 5, 6)),
                 {"nn": "07", "state": "d", "problems": [{"kind": "crash", "id": "crash-1"}]}]
        folder = self.add("anna", [], notes, [f"0{n}" for n in range(1, 8)])
        self.assertEqual(self.back(folder, "Save closes the app", "07")[0], "crash")
        self.assertEqual(self.back(folder, "Save does nothing", "04")[0], "stuck")
        self.assertEqual(self.back(folder, "Icons with no accessible name", "02")[0], "measured")
        self.assertEqual(self.back(folder, "Odd colours", "02")[0], "screenshot")
        self.assertEqual(self.back(folder, "'Welcome back' for a new user", "01")[0], "text found")
        self.assertEqual(self.back(folder, "'Goodbye' for a new user", "01")[0], "screenshot")
        self.assertEqual(self.back(folder, "Odd colours", "42")[0], "none")
        self.assertEqual(self.back(folder, "Odd colours")[0], "none")

    def test_waiting_twice_on_one_screen_is_not_stuck(self):
        folder = self.add("anna", [], [{"nn": f"0{n}", "state": "c"} for n in (1, 2, 3)], ["01", "02", "03"])
        self.assertEqual(self.back(folder, "Slow", "02")[0], "screenshot")

    def test_a_run_with_no_notes_reads_the_screen_trees(self):
        folder = self.add("anna", [], shots=["01"])
        (folder / "01.xml").write_text('<hierarchy><node package="a" text="Hello you" bounds="[0,0][100,100]"/></hierarchy>', encoding="utf-8")
        self.assertEqual(self.back(folder, "Shows 'Hello you' twice", "01")[0], "text found")

    def test_screenshots_are_named_in_several_ways(self):
        self.assertEqual(triage.cited({"screens": ["05.png", 5, "5", "06"], "screenshots": "07"}), ["05", "06"])
        self.assertEqual(triage.cited({"screens": [None, True, {}]}), [])

    def test_replayed_only_where_the_replay_found_the_control(self):
        def step(screen, **action):
            return {"action": action, "evidence": {"screen": screen}}
        trace = {"steps": [{"action": {"kind": "launchApp", "clearState": True}}, step("01", kind="tapOn", target={"text": "Add"}),
                           step("02", kind="inputText", text={"param": "TEXT_1"}), step("03", kind="tapOn", target={"text": "Save"})]}
        folder = self.add("anna", [], shots=["01", "02", "03"], trace=trace, replay={"status": "fail", "stepNumber": 4})
        self.assertEqual(triage.replayed_to(folder), {"01"})   # stopped at Save: screenshot 03 was not reached
        self.assertEqual(self.back(folder, "Odd", "01"), ("screenshot", True))
        (folder / "replay.json").write_text('{"status": "pass"}', encoding="utf-8")
        self.assertEqual(triage.replayed_to(folder), {"01", "03"})
        self.assertEqual(triage.steps_to(folder, {"03"}), (["Open the app with no data", 'Tap "Add"', "Type TEXT_1"], "03", True))
        self.assertIsNone(triage.steps_to(folder, {"09"}))

    def test_files_that_make_no_sense_back_nothing(self):
        for trace, replay in (([], {}), ({"steps": 3}, {"status": "pass"}), ({"steps": [1, {"action": 2}]}, {"status": "pass"}),
                              ({"steps": []}, {"status": "fail", "stepNumber": "x"})):
            folder = self.add(f"p{len(list(self.root.iterdir()))}", [], shots=["01"], trace=trace, replay=replay)
            self.assertEqual(self.back(folder, "Odd", "01"), ("screenshot", False))
            self.assertIsNone(triage.steps_to(folder, {"01"}))


class InTheSummary(Run):
    def summary(self):
        findings, scores = summarize.load(self.root)
        return summarize.render(findings, scores, summarize.group_by_words(findings), False, facts=summarize.load_facts(self.root))

    def rows(self, text):
        return [line for line in text.splitlines() if line.startswith(("| blocker", "| major", "| minor", "| cosmetic"))]

    def test_a_logged_crash_comes_first_and_what_cites_nothing_last(self):
        self.add("anna", [{"title": "Everything is lost", "severity": "blocker"},
                             {"title": "Save closes the app", "severity": "minor", "screens": ["02"]},
                             {"title": "Odd colours", "severity": "major", "screens": ["01"]}],
                    [{"nn": "01", "state": "a"}, {"nn": "02", "state": "b", "problems": [{"kind": "crash", "id": "crash-1"}]}], ["01", "02"])
        rows = self.rows(self.summary())
        self.assertEqual([r.split(" | ")[1] for r in rows], ["Save closes the app", "Odd colours", "Everything is lost"])
        self.assertTrue(rows[0].startswith("| minor") and rows[0].endswith("| crash |"))   # the agent's severity stays as it wrote it
        self.assertTrue(rows[2].endswith("| none |"))

    def test_agents_that_got_lost_and_crashes_nobody_reported(self):
        def facts(ended, problems=()):
            return {"agent": {"ended": ended, "turns": 40, "costUsd": 0.25}, "app": {"problems": list(problems)},
                    "screens": {"taken": 20, "distinct": 4, "actionsWithNoEffect": 9}}
        self.add("anna", [], facts=facts("ok"))
        self.add("kenji", facts=facts("looped", [{"kind": "crash", "screen": "07"}, {"kind": "not_responding", "screen": None}]))
        self.add("olga", facts={"agent": "x"})
        text = self.summary()
        self.assertIn("1 of 2 agents finished their session", text)
        self.assertLess(text.index("| kenji | looped | 40 | $0.25 | 20 | 4 | 9 |"), text.index("| anna | ok |"))
        self.assertIn("| kenji | crash | 07 | no |", text)
        self.assertIn("| kenji | not responding | after the last one | no |", text)

    def test_the_draft_issue_says_what_backs_it_and_how_to_get_there(self):
        self.add("anna", [{"title": "Save does nothing", "severity": "major", "screen": "Editor", "screens": ["02"]}],
                    shots=["01", "02"], replay={"status": "pass"}, trace={"steps": [
                        {"action": {"kind": "launchApp", "clearState": True}},
                        {"action": {"kind": "tapOn", "target": {"text": "Add"}}, "evidence": {"screen": "01"}},
                        {"action": {"kind": "tapOn", "target": {"text": "Save"}}, "evidence": {"screen": "02"}}]})
        finding = draft_issues.parse_summary(self.summary())[0]
        self.assertEqual(finding["evidence"], "screenshot, replayed")
        body = draft_issues.build_draft(finding, {}, draft_issues.load_persona_screenshots(self.root), self.root)["body"]
        self.assertIn('### Steps to reproduce\nPath of `anna` to screenshot `02`. A replay with no model got there again.\n\n'
                      '1. Open the app with no data\n2. Tap "Add"\n', body)
        self.assertNotIn('Tap "Save"', body)


if __name__ == "__main__":
    unittest.main()
