"""What stops or fails a run: loops (progress.py), the spending limit, FAIL_ON (run_facts.py), and the
phone's state before it (fixtures.py). No phone, no model."""
import contextlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import agent_status  # noqa: E402
import device_state  # noqa: E402
import fixtures  # noqa: E402
import progress  # noqa: E402
import run_facts  # noqa: E402

APP = "com.example.app"
JAVA_CRASH = f"E AndroidRuntime: FATAL EXCEPTION: main\nE AndroidRuntime: Process: {APP}, PID: 41\n"


class Folder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def env(self, **values):
        patch = mock.patch.dict(os.environ, values)
        patch.start()
        self.addCleanup(patch.stop)


class Loops(Folder):
    def setUp(self):
        super().setUp()
        for name in ("LOOP_LIMIT", "BRIEF", "MAP"):
            self.env(**{name: ""})
        self.env(PROGRESS_LOG=str(self.dir / "progress.jsonl"))

    def test_warns_halfway_then_stops(self):
        self.env(LOOP_LIMIT="6")
        said = [progress.note(f"{n:02}", ["same screen"]) for n in range(1, 8)]
        self.assertEqual([bool(s) for s in said], [False, False, False, True, False, False, False])
        self.assertTrue(said[3].startswith("LOOP: the last 3 "))
        self.assertTrue(progress.stopped().startswith("STOP: the last 6 "))

    def test_a_new_screen_starts_again(self):
        self.env(LOOP_LIMIT="3")
        for content in ("a", "b", "a", "b", "c"):
            progress.note("01", [content])
        self.assertIsNone(progress.stopped())
        self.assertEqual(progress.longest_without_new(["a", "b", "a", None, "b", "c"]), (0, 2))

    def test_the_limit(self):
        self.assertEqual(progress.limit(), 12)
        for name, value, most in (("BRIEF", "briefs/reproduce.md", 24), ("MAP", "robot+agent", 24), ("LOOP_LIMIT", "0", 0), ("LOOP_LIMIT", "x", 24)):
            self.env(**{name: value})
            self.assertEqual(progress.limit(), most)

    def test_off(self):
        self.env(LOOP_LIMIT="0")
        for _ in range(40):
            self.assertIsNone(progress.note("01", ["same"]))
        self.assertIsNone(progress.stopped())
        self.env(PROGRESS_LOG="")
        self.assertIsNone(progress.note("01", ["same"]))

    def test_noting_never_breaks_seeing_the_screen(self):
        self.env(PROGRESS_LOG=str(self.dir / "missing" / "log"))
        self.assertIsNone(progress.note("01", ["a"]))
        self.assertIsNone(progress.stopped())

    def test_no_platform_takes_a_screenshot_once_stopped(self):
        self.env(LOOP_LIMIT="1")
        progress.note("01", ["a"])
        progress.note("02", ["a"])
        self.env(UDID="U-1")
        for platform in ("android", "ios"):
            spec = importlib.util.spec_from_file_location(f"{platform}_screen_stop", ROOT / "scripts" / platform / "screen.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            said = io.StringIO()
            with mock.patch.object(sys, "argv", ["screen.py", str(self.dir / "out"), "03"]), contextlib.redirect_stdout(said), \
                    mock.patch.dict(sys.modules, {"PIL": mock.Mock(), "PIL.Image": mock.Mock()}), \
                    mock.patch.object(subprocess, "run", side_effect=AssertionError("the phone was used")):
                module.main()
            self.assertTrue(said.getvalue().startswith("STOP:"), platform)
        self.assertFalse((self.dir / "out").exists())

    def test_only_the_problems_of_this_app(self):
        native = f"F DEBUG   : pid: 77, tid: 78, name: x  >>> {APP}:push <<<\n"
        other = "E AndroidRuntime: Process: com.google.android.gms, PID: 9\nE ActivityManager: ANR in com.android.systemui\n"
        found = progress.android_problems(JAVA_CRASH + JAVA_CRASH + native + other, APP)
        self.assertEqual(found, [{"kind": "crash", "id": "crash-41"}, {"kind": "crash", "id": "crash-77"}])
        self.assertEqual([p["kind"] for p in progress.android_problems(f"E ActivityManager: ANR in {APP} (x)", APP)], ["not_responding"])
        self.assertEqual(progress.android_problems(JAVA_CRASH, ""), [])


class Budget(Folder):
    def args(self, **env):
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC_", "LLM_", "MAX_BUDGET"))}
        done = subprocess.run(["bash", "-c", f'source "{ROOT / "scripts/llm_env.sh"}" >/dev/null && printf %s "$BUDGET_ARGS"'],
                              capture_output=True, text=True, env=dict(clean, **env))
        return done.returncode, done.stdout

    def test_the_limit_given_to_claude_code(self):
        self.assertEqual(self.args(), (0, "--max-budget-usd 3"))
        self.assertEqual(self.args(MAX_BUDGET_USD="0.50"), (0, "--max-budget-usd 0.50"))
        self.assertEqual(self.args(MAX_BUDGET_USD="0"), (0, ""))
        self.assertNotEqual(self.args(MAX_BUDGET_USD="2 --tools all")[0], 0)
        self.assertNotEqual(self.args(MAX_BUDGET_USD="two")[0], 0)

    def test_every_platform_uses_it(self):
        for platform in ("android", "ios", "web"):
            self.assertIn("$BUDGET_ARGS", (ROOT / "scripts" / platform / "run_agent.sh").read_text(encoding="utf-8"), platform)

    def test_status_of_an_agent_stopped_by_it(self):
        out = self.dir / "out.json"
        out.write_text(json.dumps({"type": "result", "subtype": "error_max_budget_usd", "is_error": True, "total_cost_usd": 3.01}), encoding="utf-8")
        self.assertEqual(agent_status.classify(str(out), "")[0], "max_budget")


class Facts(Folder):
    def setUp(self):
        super().setUp()
        self.log, self.results = self.dir / "progress.jsonl", self.dir / "results"
        self.results.mkdir()
        self.env(PROGRESS_LOG=str(self.log), FAIL_ON="", LOOP_LIMIT="", BRIEF="", MAP="", GITHUB_ACTIONS="", GITHUB_STEP_SUMMARY="")

    def run_it(self, notes, result=None, report=True, platform="ios"):
        self.log.write_text("".join(json.dumps(n) + "\n" for n in notes), encoding="utf-8")
        output = self.dir / "agent-output.json"
        output.write_text(json.dumps(result or {"type": "result", "subtype": "success", "is_error": False, "num_turns": 9, "total_cost_usd": 0.2, "result": "done"}), encoding="utf-8")
        if report:
            (self.results / "findings.json").write_text("{}", encoding="utf-8")
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            code = run_facts.main([str(self.results), "--persona", "anna", "--platform", platform, "--app-id", APP, "--agent-output", str(output)])
        return code, json.loads((self.results / "facts.json").read_text(encoding="utf-8")), said.getvalue()

    CRASH = [{"nn": "01", "state": "a", "texts": ["a private text"]}, {"nn": "02", "state": "b", "problems": [{"kind": "crash", "id": "crash-1"}]},
             {"nn": "03", "state": "b", "problems": [{"kind": "crash", "id": "crash-1"}]}]

    def test_a_crash_only_warns_by_default(self):
        code, facts, said = self.run_it(self.CRASH)
        self.assertEqual(code, 0)
        self.assertEqual(facts["app"], {"crashes": 1, "notResponding": 0, "problems": [{"kind": "crash", "screen": "02"}]})
        self.assertIn("::warning", said)
        self.assertNotIn("private", said)   # the log is public
        self.assertTrue((self.results / "progress.jsonl").is_file())

    def test_a_crash_fails_the_run_when_asked(self):
        self.env(FAIL_ON="crash, agent")
        self.assertEqual(self.run_it(self.CRASH)[0], run_facts.FAILED)
        self.env(FAIL_ON="replay")
        self.assertEqual(self.run_it(self.CRASH)[0], 0)

    def test_what_the_agent_wrote_never_fails_a_run(self):
        self.env(FAIL_ON="crash replay agent")
        (self.results / "findings.json").write_text(json.dumps({"issues": [{"severity": "blocker", "title": "The app crashed"}]}), encoding="utf-8")
        self.assertEqual(self.run_it([{"nn": "01", "state": "a"}], report=False)[0], 0)

    def test_how_the_agent_ended(self):
        seen = [{"nn": "01", "state": "a"}, {"nn": "02", "state": "b"}]
        blind = [{"nn": "01", "state": None}, {"nn": "02", "state": "b"}]
        circles = [{"nn": f"{n:02}", "state": "a"} for n in range(1, 15)]
        def stopped(kind):
            return {"type": "result", "subtype": kind, "is_error": True}
        for notes, result, ended in ((seen, None, "ok"), (blind, None, "no screen"), ([], None, "no screen"), (circles, None, "looped"),
                                     (seen, stopped("error_max_turns"), "out of turns"), (seen, stopped("error_max_budget_usd"), "out of budget"),
                                     (seen, {"is_error": True, "result": "Claude usage limit reached"}, "model api")):
            self.assertEqual(self.run_it(notes, result)[1]["agent"]["ended"], ended)
        (self.results / "findings.json").unlink()
        self.assertEqual(self.run_it(seen, report=False)[1]["agent"]["ended"], "no report")

    def test_kept_traces(self):
        def trace(recorded, *outcomes):
            return {"recorded": recorded, "replays": [{"outcome": o} for o in outcomes]}
        (self.results / "replays.json").write_text(json.dumps({"traces": [
            trace("pass", "pass", "fail"), trace("pass", "fail", "timeout"), trace("fail", "fail"), trace("pass", "timeout", "not_run"), 3]}), encoding="utf-8")
        self.assertEqual(run_facts.broken_traces(self.results), (3, 1))

    def test_words_of_fail_on(self):
        self.assertEqual(run_facts.policy(" Crash,replay agent "), (["crash", "replay", "agent"], []))
        self.assertEqual(run_facts.policy("none"), ([], []))
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(run_facts.main(["--check", ""]), 0)
            self.assertEqual(run_facts.main(["--check", "crashes"]), 1)
        self.assertNotIn("crashes", said.getvalue())


class Fixtures(Folder):
    GOOD = {"app_id": APP, "android": {"permissions": ["android.permission.CAMERA"], "appops": {"MANAGE_EXTERNAL_STORAGE": "allow"},
                                       "files": [{"from": "deck.apkg", "to": "/sdcard/Download/deck.apkg"}],
                                       "start_url": "myapp://a?b=1&c=2", "sms": [{"from": "+15550100", "text": "Your code is 123456"}]},
            "ios": {"permissions": ["photos"], "start_url": "myapp://a", "push": [{"aps": {"alert": "Hi"}}]}}

    def setUp(self):
        super().setUp()
        (self.dir / "deck.apkg").write_bytes(b"x")
        self.env(FIXTURES_DIR=str(self.dir), UDID="U-1")

    def save(self, data):
        (self.dir / "app.json").write_text(json.dumps(data), encoding="utf-8")

    def main(self, *args, answer=(0, "")):
        ran, said = [], io.StringIO()
        def run(command):
            ran.append(command)
            return answer
        with contextlib.redirect_stdout(said):
            code = fixtures.main([*args, "--app-id", APP], run)
        return code, ran, said.getvalue()

    def test_android(self):
        self.save(self.GOOD)
        code, ran, said = self.main("state")
        self.assertEqual((code, ran), (0, [["adb", "shell", "pm", "grant", APP, "android.permission.CAMERA"],
                                           ["adb", "shell", "appops", "set", APP, "MANAGE_EXTERNAL_STORAGE", "allow"],
                                           ["adb", "push", str(self.dir / "deck.apkg"), "/sdcard/Download/deck.apkg"]]))
        self.assertEqual(said, "fixtures: 1 of 1 permission, 1 of 1 app op, 1 of 1 file set\n")
        _, ran, said = self.main("start")
        self.assertIn("'myapp://a?b=1&c=2'", ran[0])   # quoted for the phone's shell
        self.assertEqual(ran[1], ["adb", "emu", "sms", "send", "+15550100", "Your code is 123456"])
        self.assertNotIn("123456", said)

    def test_ios(self):
        self.save(self.GOOD)
        self.assertEqual(self.main("state", "--platform", "ios")[1], [["xcrun", "simctl", "privacy", "U-1", "grant", "photos", APP]])
        ran = self.main("start", "--platform", "ios")[1]
        self.assertEqual([c[2] for c in ran], ["openurl", "push"])

    def test_a_refusal_is_counted_not_fatal(self):
        self.save(self.GOOD)
        code, _, said = self.main("state", answer=(0, "Exception occurred while executing 'grant'"))
        self.assertEqual(code, 0)
        self.assertIn("::warning title=fixtures::0 of 1 permission", said)

    def test_no_fixture_for_this_app(self):
        self.save(dict(self.GOOD, app_id="com.other"))
        self.assertEqual(self.main("state"), (0, [], ""))

    def test_a_file_that_is_not_valid_stops_the_run(self):
        (self.dir / "link").symlink_to(self.dir / "deck.apkg")
        file_to = lambda to, name="deck.apkg": {"files": [{"from": name, "to": to}]}  # noqa: E731
        for android in ({"permission": []}, {"permissions": ["a; reboot"]}, {"permissions": "x"}, {"appops": {"A": "maybe"}},
                        file_to("/data/x"), file_to("/sdcard/../data/x"), file_to("/sdcard/x", "../x"), file_to("/sdcard/x", "/etc/passwd"),
                        file_to("/sdcard/x", "link"), file_to("/sdcard/x", "missing"), {"start_url": "a://b'; reboot"}, {"start_url": "no"},
                        {"sms": [{"from": "Bank", "text": "x"}]}, {"sms": [{"from": "+1555", "text": "a\nb"}]}):
            self.save({"app_id": APP, "android": android})
            code, ran, said = self.main("state")
            self.assertEqual((code, ran), (1, []), android)
            self.assertIn("::error title=fixtures::app.json", said)
        for data in ([], {"app_id": ""}, {"app_id": APP, "web": {}}, {"app_id": APP, "ios": {"push": [{}]}}):
            self.save(data)
            self.assertEqual(self.main("check")[0], 1, data)

    def test_the_state_is_put_back_before_a_replay(self):
        self.save({"app_id": APP, "android": {"permissions": ["android.permission.CAMERA"]}})
        ran = []
        def run(command, cwd, env, limit):
            ran.append(command[2:])
            return 0, "Success"
        self.assertTrue(device_state.fresh_start(run, {}, APP))
        self.assertEqual(ran[-2:], [["pm", "clear", APP], ["pm", "grant", APP, "android.permission.CAMERA"]])

        trace = self.dir / "a.trace"
        trace.write_text(json.dumps({"steps": [{"action": {"kind": "launchApp", "clearState": True}}]}), encoding="utf-8")
        played = device_state.keep_state(trace, APP, self.dir)
        self.assertNotIn("clearState", played.read_text(encoding="utf-8"))   # or the replay takes the state away
        self.assertIn("clearState", trace.read_text(encoding="utf-8"))
        self.assertEqual(device_state.keep_state(trace, "com.other", self.dir), trace)

    def test_the_example_in_the_docs_is_valid(self):
        page = (ROOT / "docs/fixtures.md").read_text(encoding="utf-8")
        examples = re.findall(r"```json\n(.*?)```", page, re.S)
        self.assertTrue(examples)
        for example in examples:
            fixtures.parse(json.loads(example), self.dir)


class Account(Folder):
    def test_the_account_goes_to_one_file_and_leaves_the_environment(self):
        done = subprocess.run(["bash", "-c", f'source "{ROOT / "scripts/tester_env.sh"}"; echo "[$ACCOUNT_NOTE]"; env'], cwd=self.dir, capture_output=True, text=True,
                              env=dict(os.environ, PERSONA="anna", RUNNER_TEMP=str(self.dir), TEST_ACCOUNT="me@example.com / hunter2"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("hunter2", done.stdout)
        self.assertIn("test_account.md", done.stdout)
        self.assertEqual((self.dir / "test_account.md").read_text(), "me@example.com / hunter2\n")
        self.assertIn("test_account.md", (ROOT / ".gitignore").read_text())


class Workflow(unittest.TestCase):
    TEXT = (ROOT / ".github/workflows/agent-testers.yml").read_text(encoding="utf-8")

    def test_github_accepts_at_most_25_inputs(self):
        block = re.search(r"^  workflow_dispatch:\n    inputs:\n(.*?)^\S", self.TEXT, re.S | re.M).group(1)
        self.assertLessEqual(len(re.findall(r"^      \w+:", block, re.M)), 25)

    def test_every_tester_job_gets_the_settings(self):
        for name in ("MAX_BUDGET_USD", "LOOP_LIMIT"):
            self.assertEqual(self.TEXT.count(f"{name}: ${{{{ vars.{name} }}}}"), 3, name)


if __name__ == "__main__":
    unittest.main()
