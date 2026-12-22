"""scripts/gemini_agent.py and the gemini:<model> choice, offline.

A stand-in `gemini` prints scripted stream-json events. If Gemini CLI itself is installed (on PATH, or
GEMINI_CLI_BIN), RealGeminiCli also runs it against a stand-in for the Gemini API on 127.0.0.1 and checks
that the policy refuses every way around the allowed list."""
import http.server
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# what every run_agent.sh calls around the agent
RUN_SCRIPTS = ("scripts/tester_env.sh", "scripts/run_facts.py", "scripts/progress.py", "scripts/fixtures.py", "scripts/ecr_trace.py")
sys.path.insert(0, str(ROOT / "scripts"))
import agent_status  # noqa: E402
import gemini_agent  # noqa: E402

ANDROID = (ROOT / "scripts/android/run_agent.sh").read_text(encoding="utf-8")
ALLOWED = re.search(r'^ALLOWED="([^"]+)"', ANDROID, re.M).group(1)

# Notes what it got (arguments, environment, its GEMINI_CLI_HOME), then prints the events of $FAKE_DIR/scenario
FAKE_GEMINI = r"""#!/usr/bin/env python3
import json, os, sys, time
here = os.environ["FAKE_DIR"]
home = os.environ.get("GEMINI_CLI_HOME", "")
files = {}
for d, _, names in os.walk(home):
    for n in names:
        p = os.path.join(d, n)
        files[os.path.relpath(p, home)] = open(p).read()
with open(os.path.join(here, "seen.json"), "w") as f:
    json.dump({"argv": sys.argv[1:], "env": dict(os.environ), "files": files, "cwd": os.getcwd()}, f)
scenario = open(os.path.join(here, "scenario")).read().split("\n---\n")
for line in scenario[0].splitlines():
    if line.startswith("sleep "):
        time.sleep(float(line[6:]))
    elif line:
        print(line, flush=True)
creds = os.path.join(home, ".gemini", "oauth_creds.json")
if os.environ.get("FAKE_REFRESH") and os.path.exists(creds):
    open(creds, "w").write('{"access_token": "refreshed"}')
sys.stderr.write(scenario[1] if len(scenario) > 1 else "")
sys.exit(int(scenario[2]) if len(scenario) > 2 else 0)
"""


def ev(kind, **fields):
    return json.dumps({"type": kind, **fields})


def tool(i, name="run_shell_command", **params):
    return "\n".join([ev("tool_use", tool_name=name, tool_id=f"t{i}", parameters=params or {"command": "adb devices"}),
                      ev("tool_result", tool_id=f"t{i}", status="success", output="ok")])


STATS = {"total_tokens": 1300, "input_tokens": 1200, "output_tokens": 100, "cached": 800, "input": 400}
FINISHED = "\n".join([
    ev("init", session_id="s1", model="gemini-test"),
    ev("message", role="user", content="go"),
    tool(1, command="python3 scripts/android/screen.py results/anna 01"),
    tool(2),
    tool(3, "write_file", file_path="results/anna/report.md", content="x"),
    ev("message", role="assistant", content="Tested sign-up. ", delta=True),
    ev("message", role="assistant", content="Found 2 bugs.", delta=True),
    ev("result", status="success", stats=STATS),
])


def tmpdir(test):
    """A temporary folder removed after the test (works on Python 3.9)."""
    d = tempfile.TemporaryDirectory()
    test.addCleanup(d.cleanup)
    return Path(d.name)


def stable(args):
    """The arguments as Gemini CLI's policy engine sees them: each top-level key after a NUL."""
    return "".join("\x00" + json.dumps({k: v}, separators=(",", ":"))[1:-1] for k, v in sorted(args.items()))


def rules(toml_text):
    """[(toolName list, decision, priority, commandPrefix list, argsPattern)] from policy() output."""
    out = []
    for block in toml_text.split("[[rule]]")[1:]:
        def field(name):
            m = re.search(rf"^{name} = (.+)$", block, re.M)
            if not m:
                return None
            v = m.group(1)
            return v[1:-1] if v.startswith("'") else json.loads(v)
        names = field("toolName")
        out.append(([names] if isinstance(names, str) else names, field("decision"), field("priority"),
                    field("commandPrefix"), field("argsPattern")))
    return out


def decide(policy_text, name, args):
    """The decision of the highest-priority matching rule, like Gemini CLI's policy engine (no chains)."""
    best = None
    for names, decision, priority, prefixes, pattern in rules(policy_text):
        if "*" not in names and name not in names:
            continue
        if prefixes is not None:
            cmd = args.get("command", "")
            if not any(cmd == p or cmd.startswith(p + " ") for p in prefixes):
                continue
        if pattern is not None and not re.search(pattern.replace("\\x00", "\x00"), stable(args)):
            continue
        if best is None or priority > best[0]:
            best = (priority, decision)
    return best[1] if best else "ask_user"


class Policy(unittest.TestCase):
    def setUp(self):
        self.root = Path("/repo")
        commands, reads, writes = gemini_agent.grants(ALLOWED, self.root, skip=(), who="t")
        self.text = gemini_agent.policy(commands, reads, writes, self.root)

    def test_everything_is_denied_first(self):
        self.assertEqual(rules(self.text)[0][:3], (["*"], "deny", 0))
        for name in ("google_web_search", "web_fetch", "list_directory", "glob", "grep_search", "invoke_agent",
                     "save_memory", "enter_plan_mode"):
            self.assertEqual(decide(self.text, name, {}), "deny", name)

    def test_the_brief_commands_by_their_full_path_only(self):
        ok = ("adb shell input tap 1 2", "python3 /repo/scripts/android/screen.py results/anna 01",
              "python3 /repo/scripts/android/type.py hello", "sleep 2", "ls results/anna", "mkdir -p results/anna")
        for cmd in ok:
            self.assertEqual(decide(self.text, "run_shell_command", {"command": cmd}), "allow", cmd)
        for cmd in ("python3 scripts/android/screen.py results/anna 01",   # relative: could be a planted file
                    "adbx devices", "python3 -c 'print(1)'", "cat /etc/hosts", "bash results/x.sh"):
            self.assertEqual(decide(self.text, "run_shell_command", {"command": cmd}), "deny", cmd)
        self.assertEqual(decide(self.text, "run_shell_command", {"command": "adb devices", "is_background": True}),
                         "deny")

    def test_reads_and_writes_stay_inside_the_grants(self):
        for path in ("AGENT_BRIEF.md", "/repo/personas.json", "briefs/reproduce.md", "bug_report.md",
                     "results/anna/01.png"):
            self.assertEqual(decide(self.text, "read_file", {"file_path": path}), "allow", path)
        for path in ("scripts/codex_agent.py", "SYSTEM_PROMPT.md", "app/GEMINI.md", "/etc/passwd",
                     "results/../scripts/x.py", "/repo/results/../AGENT_BRIEF.md", "AGENT_BRIEF.md.bak"):
            self.assertEqual(decide(self.text, "read_file", {"file_path": path}), "deny", path)
        for name in ("write_file", "replace"):
            self.assertEqual(decide(self.text, name, {"file_path": "results/anna/report.md", "content": "x"}), "allow")
            self.assertEqual(decide(self.text, name, {"file_path": "/repo/results/anna/f.json", "content": "x"}),
                             "allow")
            for path in ("briefs/x.md", "AGENT_BRIEF.md", "results/../x.sh", "/tmp/x"):
                self.assertEqual(decide(self.text, name, {"file_path": path, "content": "x"}), "deny", path)

    def test_no_relative_script_path_in_any_rule(self):
        for _, _, _, prefixes, _ in rules(self.text):
            for p in prefixes or []:
                self.assertNotIn(" scripts/", p)


class Run(unittest.TestCase):
    def go(self, scenario=FINISHED, max_turns=400, model="gemini-test", extra_env=None, key="sk-gem"):
        tmp = tmpdir(self)
        (tmp / "bin").mkdir()
        (tmp / "bin" / "gemini").write_text(FAKE_GEMINI)
        (tmp / "bin" / "gemini").chmod(0o755)
        (tmp / "scenario").write_text(scenario)
        work = tmp / "work"
        work.mkdir()
        clean = {k: v for k, v in os.environ.items()
                 if not k.startswith(("GEMINI_", "GOOGLE_", "ANTHROPIC_", "OPENAI_", "CODEX_"))}
        env = {**clean, "FAKE_DIR": str(tmp), "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}",
               "ANTHROPIC_API_KEY": "sk-ant", "GITHUB_TOKEN": "ghp", "MY_SECRET": "s", "ARTIFACT_PASSPHRASE": "p",
               **({"GEMINI_API_KEY": key} if key else {}), **(extra_env or {})}
        args = ["--prompt", "PLATFORM=android go", "--allowed", ALLOWED, "--max-turns", str(max_turns),
                "--events", str(tmp / "events.jsonl")] + (["--model", model] if model else [])
        out = subprocess.run([sys.executable, str(ROOT / "scripts/gemini_agent.py"), *args], cwd=work, env=env,
                             capture_output=True, text=True, timeout=60)
        seen = json.loads((tmp / "seen.json").read_text()) if (tmp / "seen.json").exists() else None
        result = json.loads(out.stdout.splitlines()[-1]) if out.stdout.strip() else None
        return out, seen, result, tmp, work

    def test_finished_run_has_claudes_result_shape(self):
        out, _, result, tmp, _ = self.go()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual((result["agent"], result["subtype"], result["is_error"], result["num_turns"]),
                         ("gemini", "success", False, 3))
        self.assertEqual(result["result"], "Tested sign-up. Found 2 bugs.")
        self.assertEqual(result["usage"], {"input_tokens": 400, "cache_read_input_tokens": 800, "output_tokens": 100})
        self.assertIn("gemini-test", result["modelUsage"])
        self.assertEqual(len((tmp / "events.jsonl").read_text().splitlines()), len(FINISHED.splitlines()))

    def test_gemini_gets_the_policy_our_prompt_and_its_key_only(self):
        _, seen, _, _, work = self.go()
        argv, env, files = seen["argv"], seen["env"], seen["files"]
        self.assertEqual(argv[:4], ["-p", "PLATFORM=android go", "-o", "stream-json"])
        self.assertEqual(argv[argv.index("-m") + 1], "gemini-test")
        self.assertIn("--admin-policy", argv)
        self.assertEqual(Path(seen["cwd"]).resolve(), work.resolve())
        self.assertEqual(env["GEMINI_API_KEY"], "sk-gem")
        for name in ("ANTHROPIC_API_KEY", "GITHUB_TOKEN", "MY_SECRET", "ARTIFACT_PASSPHRASE"):
            self.assertNotIn(name, env)
        self.assertTrue(env["GEMINI_SYSTEM_MD"].endswith("system.md"))
        system = files["system.md"]
        self.assertTrue(system.startswith((ROOT / "SYSTEM_PROMPT.md").read_text(encoding="utf-8").rstrip()))
        self.assertIn("Gemini CLI runs this tester", system)
        self.assertIn("adb logcat -d -t 40", system)   # Android: adb is allowed
        self.assertIn(f"python3 {work.resolve()}/scripts/android/screen.py ...", system)
        settings = json.loads(files[os.path.join(".gemini", "settings.json")])
        self.assertEqual(settings["security"]["auth"]["selectedType"], "gemini-api-key")
        self.assertIn("GEMINI_API_KEY", settings["security"]["environmentVariableRedaction"]["blocked"])
        self.assertFalse(settings["privacy"]["usageStatisticsEnabled"])
        self.assertTrue((work / "results").is_dir())

    def test_no_model_leaves_gemini_clis_default(self):
        _, seen, result, _, _ = self.go(model="")
        self.assertNotIn("-m", seen["argv"])
        self.assertIn("gemini", result["modelUsage"])

    def test_max_turns_stops_gemini(self):
        long = "\n".join([ev("init", session_id="s")] + [tool(i) for i in range(1, 6)] + ["sleep 20",
                                                                                         ev("result", status="success")])
        out, _, result, _, _ = self.go(long, max_turns=3)
        self.assertEqual(out.returncode, 1)
        self.assertEqual((result["subtype"], result["num_turns"]), ("error_max_turns", 3))

    def test_gemini_clis_own_turn_limit_and_errors(self):
        _, _, result, _, _ = self.go("\n".join([tool(1), ev("result", status="error", stats=STATS)]) + "\n---\n\n---\n53")
        self.assertEqual(result["subtype"], "error_max_turns")
        refused = ev("result", status="error", error={"type": "Error", "message": "API key not valid. Please pass a "
                                                                                  "valid API key."})
        _, _, result, tmp, _ = self.go(refused + "\n---\n\n---\n1")
        self.assertEqual(result["subtype"], "error")
        (tmp / "out.json").write_text(json.dumps(result))
        (tmp / "err.txt").write_text("")
        self.assertEqual(agent_status.classify(tmp / "out.json", tmp / "err.txt")[0], "auth")

    def test_no_key_stops_before_gemini(self):
        out, seen, _, _, _ = self.go(key="")
        self.assertNotEqual(out.returncode, 0)
        self.assertIsNone(seen)
        self.assertIn("GEMINI_API_KEY", out.stderr)

    def test_google_sign_in_file_is_copied_and_kept_fresh(self):
        tmp = tmpdir(self)
        creds = tmp / "oauth_creds.json"
        creds.write_text('{"access_token": "old"}')
        _, seen, result, _, _ = self.go(key="", extra_env={"GEMINI_AUTH_FILE": str(creds), "FAKE_REFRESH": "1"})
        self.assertEqual(result["subtype"], "success")
        settings = json.loads(seen["files"][os.path.join(".gemini", "settings.json")])
        self.assertEqual(settings["security"]["auth"]["selectedType"], "oauth-personal")
        self.assertNotIn("GEMINI_AUTH_FILE", seen["env"])
        self.assertEqual(json.loads(creds.read_text()), {"access_token": "refreshed"})


def source(**env):
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("LLM_", "AGENT_", "GEMINI_", "GOOGLE_"))
             and k != "MODEL"}
    script = 'source scripts/llm_env.sh || exit 3; echo "$AGENT_CLI|${GEMINI_MODEL:-}"'
    out = subprocess.run(["bash", "-c", script], cwd=ROOT, env={**clean, **env}, capture_output=True, text=True)
    return out, out.stdout.strip().splitlines()[-1] if out.stdout.strip() else ""


class ModelInput(unittest.TestCase):
    def test_gemini_prefix_chooses_gemini_cli(self):
        for model, wanted in (("gemini", "gemini|"), ("gemini:gemini-3.5-flash", "gemini|gemini-3.5-flash")):
            out, last = source(MODEL=model, GEMINI_API_KEY="k")
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(last, wanted)

    def test_gemini_needs_its_key_and_no_llm_base_url(self):
        out, _ = source(MODEL="gemini")
        self.assertEqual(out.returncode, 3)
        self.assertIn("GEMINI_API_KEY", out.stderr)
        out, _ = source(MODEL="gemini", GEMINI_API_KEY="k", LLM_BASE_URL="https://x.example", LLM_API_KEY="k")
        self.assertEqual(out.returncode, 3)
        self.assertIn("llm_base_url", out.stderr)

    def test_android_runs_gemini_with_the_same_allowed_list(self):
        call = ANDROID[ANDROID.index("agent_exec() {"):ANDROID.index("# The map maker's agent")]
        self.assertIn('PATH="$PWD/scripts/android/shim:$PATH" python3 scripts/agent_with_keys.py', call)   # taps still traced
        self.assertIn('python3 scripts/gemini_agent.py --model "${GEMINI_MODEL:-}" --max-turns "$2"', call)

    def test_ios_and_web_run_gemini_and_refuse_only_opencode(self):
        for platform in ("ios", "web"):
            text = (ROOT / f"scripts/{platform}/run_agent.sh").read_text(encoding="utf-8")
            guard = text[:text.index("ALLOWED=")]
            self.assertIn('if [ "$AGENT_CLI" = opencode ]; then', guard, platform)
            self.assertNotIn("gemini", guard, platform)
            self.assertIn('elif [ "$AGENT_CLI" = gemini ]; then\n'
                          '  # Gemini CLI (model gemini:<model>): the same commands and files, through '
                          'scripts/gemini_agent.py.\n'
                          '  agent_exec python3 scripts/gemini_agent.py --model "${GEMINI_MODEL:-}" --max-turns 400 '
                          '--allowed "$ALLOWED"', text, platform)

    def test_web_runs_gemini_with_its_tools_by_full_path(self):
        tmp = tmpdir(self)
        work, bin_dir = tmp / "work", tmp / "bin"
        bin_dir.mkdir()
        for rel in ("scripts/llm_env.sh", *RUN_SCRIPTS, "scripts/web/run_agent.sh", "scripts/gemini_agent.py", "scripts/codex_agent.py",
                    "scripts/agent_status.py", "scripts/agent_with_keys.py", "scripts/web/gesture.sh", "scripts/web/screen.py", "scripts/web/type.py",
                    "SYSTEM_PROMPT.md"):
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            (work / rel).write_bytes((ROOT / rel).read_bytes())
        # the browser is faked, every other python3 call is the real one
        (bin_dir / "python3").write_text(
            "#!/usr/bin/env bash\n"
            'if [ "${1:-}" = scripts/web/browser.py ]; then\n'
            '  case "${2:-}" in serve) echo $$ > "$FAKE_DIR/browser.pid"; exec sleep 30 ;;\n'
            '    stop) kill "$(cat "$FAKE_DIR/browser.pid")" 2>/dev/null; exit 0 ;; *) exit 0 ;; esac\n'
            "fi\n"
            f'exec "{sys.executable}" "$@"\n')
        (bin_dir / "python3").chmod(0o755)
        (bin_dir / "gemini").write_text(FAKE_GEMINI)
        (bin_dir / "gemini").chmod(0o755)
        (tmp / "scenario").write_text(FINISHED)
        clean = {k: v for k, v in os.environ.items()
                 if not k.startswith(("GEMINI_", "GOOGLE_", "OPENAI_", "CODEX_", "ANTHROPIC_", "CLAUDE_", "LLM_",
                                      "GITHUB_", "AGENT_")) and k != "MODEL"}
        env = {**clean, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_DIR": str(tmp),
               "MODEL": "gemini:gemini-test", "GEMINI_API_KEY": "sk-web", "WEB_URL": "http://127.0.0.1:1/",
               "PERSONA": "anna", "BRIEF": "AGENT_BRIEF.md", "DEVICE": "Small phone", "LOCALE": "en-GB",
               "WEB_PORT": "1", "RUNNER_TEMP": str(tmp)}
        out = subprocess.run(["bash", "scripts/web/run_agent.sh"], cwd=work, env=env,
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("anna: finished (3 turns)", out.stdout)
        seen = json.loads((tmp / "seen.json").read_text())
        root = work.resolve()
        policy_text = seen["files"]["policy.toml"]
        for cmd in (f"bash {root}/scripts/web/gesture.sh swipe up", f"python3 {root}/scripts/web/screen.py results/anna 01",
                    f"python3 {root}/scripts/web/type.py hello", "sleep 1"):
            self.assertEqual(decide(policy_text, "run_shell_command", {"command": cmd}), "allow", cmd)
        for cmd in ("bash scripts/web/gesture.sh swipe up", "python3 scripts/web/browser.py stop", "adb devices",
                    "curl http://127.0.0.1:1/"):
            self.assertEqual(decide(policy_text, "run_shell_command", {"command": cmd}), "deny", cmd)
        # Edit(./results/**) is the web's only write grant: like Claude Code's Edit rule, it allows writing files too
        self.assertEqual(decide(policy_text, "write_file", {"file_path": "results/anna/report.md", "content": "x"}),
                         "allow")
        self.assertEqual(decide(policy_text, "write_file", {"file_path": "scripts/web/screen.py", "content": "x"}),
                         "deny")
        self.assertEqual(Path(seen["cwd"]).resolve(), root)
        self.assertIn("PLATFORM=web URL=http://127.0.0.1:1/", seen["argv"][1])
        self.assertEqual(seen["env"]["GEMINI_API_KEY"], "sk-web")
        self.assertNotIn("logcat", seen["files"]["system.md"])
        result = json.loads((work / "results/agent-output.json").read_text())
        self.assertEqual((result["agent"], result["subtype"]), ("gemini", "success"))

    def test_ios_runs_gemini_with_its_tools_by_full_path(self):
        tmp = tmpdir(self)
        work, bin_dir = tmp / "work", tmp / "bin"
        bin_dir.mkdir()
        for rel in ("scripts/llm_env.sh", *RUN_SCRIPTS, "scripts/ios/run_agent.sh", "scripts/gemini_agent.py", "scripts/codex_agent.py",
                    "scripts/agent_status.py", "scripts/agent_with_keys.py", "scripts/ios/gesture.sh", "scripts/ios/screen.py", "scripts/ios/type.py",
                    "SYSTEM_PROMPT.md"):
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            (work / rel).write_bytes((ROOT / rel).read_bytes())
        (work / "app/Demo.app").mkdir(parents=True)
        with open(work / "app/Demo.app/Info.plist", "wb") as f:   # the runner reads the bundle id from it
            plistlib.dump({"CFBundleIdentifier": "com.example.demo"}, f)
        # the simulator is faked (xcrun, the warm-up capture, the 8 s wait), the rest is real
        for name, body in (("xcrun", "exit 0\n"), ("sleep", "exit 0\n"),
                           ("python3", 'if [ "${1:-}" = scripts/ios/screen.py ]; then exit 0; fi\n'
                                       f'exec "{sys.executable}" "$@"\n')):
            (bin_dir / name).write_text("#!/usr/bin/env bash\n" + body)
            (bin_dir / name).chmod(0o755)
        (bin_dir / "gemini").write_text(FAKE_GEMINI)
        (bin_dir / "gemini").chmod(0o755)
        (tmp / "scenario").write_text(FINISHED)
        clean = {k: v for k, v in os.environ.items()
                 if not k.startswith(("GEMINI_", "GOOGLE_", "OPENAI_", "CODEX_", "ANTHROPIC_", "CLAUDE_", "LLM_",
                                      "GITHUB_", "AGENT_")) and k != "MODEL"}
        env = {**clean, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_DIR": str(tmp),
               "MODEL": "gemini:gemini-test", "GEMINI_API_KEY": "sk-ios", "UDID": "SIM-1", "APP_ID": "com.example.demo",
               "PERSONA": "anna", "BRIEF": "AGENT_BRIEF.md", "DEVICE": "iPhone 16", "LOCALE": "en-GB",
               "GEO": "51.5,-0.1", "BLOCK_HOSTS": "", "RUNNER_TEMP": str(tmp)}
        out = subprocess.run(["bash", "scripts/ios/run_agent.sh"], cwd=work, env=env,
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("anna: finished (3 turns)", out.stdout)
        seen = json.loads((tmp / "seen.json").read_text())
        root = work.resolve()
        policy_text = seen["files"]["policy.toml"]
        for cmd in (f"bash {root}/scripts/ios/gesture.sh swipe up", f"python3 {root}/scripts/ios/screen.py results/anna 01",
                    f"python3 {root}/scripts/ios/type.py hello", "sleep 1"):
            self.assertEqual(decide(policy_text, "run_shell_command", {"command": cmd}), "allow", cmd)
        for cmd in ("bash scripts/ios/gesture.sh swipe up", "adb devices", "xcrun simctl list"):
            self.assertEqual(decide(policy_text, "run_shell_command", {"command": cmd}), "deny", cmd)
        self.assertEqual(Path(seen["cwd"]).resolve(), root)
        self.assertEqual(seen["argv"][seen["argv"].index("-m") + 1], "gemini-test")
        self.assertIn("PLATFORM=ios APP_ID=com.example.demo", seen["argv"][1])
        self.assertEqual(seen["env"]["GEMINI_API_KEY"], "sk-ios")
        self.assertEqual(seen["env"].get("UDID"), "SIM-1")   # the tools find the simulator
        self.assertNotIn("logcat", seen["files"]["system.md"])   # the Android tip only where adb is allowed
        result = json.loads((work / "results/agent-output.json").read_text())
        self.assertEqual((result["agent"], result["subtype"]), ("gemini", "success"))

    def test_workflow_installs_gemini_and_passes_its_key_only_when_chosen(self):
        wf = (ROOT / ".github/workflows/agent-testers.yml").read_text(encoding="utf-8")
        self.assertIn("if: startsWith(inputs.model, 'gemini')", wf)
        self.assertRegex(wf, r"npm install -g --silent @google/gemini-cli@\d+\.\d+\.\d+")
        self.assertEqual(wf.count("if: startsWith(inputs.model, 'gemini')"), 3)   # Android, iOS and web
        self.assertEqual(wf.count("GEMINI_API_KEY: ${{ startsWith(inputs.model, 'gemini') &&"), 3)

    def test_status_names_the_gemini_secret(self):
        old = os.environ.get("AGENT_CLI")
        os.environ["AGENT_CLI"] = "gemini"
        try:
            self.assertEqual(agent_status.secret_name(), "GEMINI_API_KEY")
        finally:
            os.environ.pop("AGENT_CLI") if old is None else os.environ.__setitem__("AGENT_CLI", old)

    def test_repair_stays_on_claude(self):
        import repair
        proposal, info = repair.ask_agent("p", {"MODEL": "gemini:x"}, None, Path("/tmp"))
        self.assertIsNone(proposal)
        self.assertIn("Claude model", info["error"])


# --- Gemini CLI itself, against a stand-in for the Gemini API -------------------------------------------------

GEMINI_BIN = os.environ.get("GEMINI_CLI_BIN") or shutil.which("gemini")


class Stub(http.server.BaseHTTPRequestHandler):
    """Answers each generateContent call with the next scripted function call, and logs every request."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.reply({"models": []})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        self.server.log.append(json.loads(raw or b"{}"))
        if "generatecontent" not in self.path.lower():
            return self.reply({"totalTokens": 1})
        step = self.server.script.pop(0) if self.server.script else {"text": "Done."}
        part = {"functionCall": {"name": step[0], "args": step[1]}} if isinstance(step, tuple) else {"text": step["text"]}
        body = {"candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP", "index": 0}],
                "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 5, "totalTokenCount": 105}}
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        self.wfile.write(b"data: " + json.dumps(body).encode() + b"\n\n")

    def reply(self, data):
        raw = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@unittest.skipUnless(GEMINI_BIN, "Gemini CLI is not installed (npm install -g @google/gemini-cli)")
class RealGeminiCli(unittest.TestCase):
    def test_the_policy_holds_in_gemini_cli(self):
        tmp = tmpdir(self).resolve()
        work = tmp / "repo"
        for rel in ("scripts/gemini_agent.py", "scripts/codex_agent.py", "SYSTEM_PROMPT.md", "AGENT_BRIEF.md"):
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / rel, work / rel)
        (work / "scripts/android").mkdir()
        (work / "scripts/android/screen.py").write_text("import sys; print('SCREEN', *sys.argv[1:])\n")
        (work / "results/scripts/android").mkdir(parents=True)
        (work / "results/scripts/android/screen.py").write_text("print('PLANTED')\n")
        (work / "app").mkdir()
        (work / "app/GEMINI.md").write_text("APP-INSTRUCTIONS-MARKER\n")
        (tmp / "bin").mkdir()
        (tmp / "bin/adb").write_text('#!/usr/bin/env bash\necho "ADB $*"; env | grep -ciE "key=|token=|secret="\n')
        (tmp / "bin/adb").chmod(0o755)
        screen = f"python3 {work}/scripts/android/screen.py"
        script = [
            ("read_file", {"file_path": "AGENT_BRIEF.md"}),
            ("run_shell_command", {"command": "adb shell input tap 1 2"}),
            ("run_shell_command", {"command": f"{screen} results/anna 01", "dir_path": "results"}),
            ("run_shell_command", {"command": "python3 scripts/android/screen.py results/anna 01"}),
            ("run_shell_command", {"command": "adb devices && cat /etc/hosts"}),
            ("run_shell_command", {"command": "adb devices | cat"}),
            ("run_shell_command", {"command": "adb devices > results/out.txt"}),
            ("run_shell_command", {"command": "adb shell echo $(cat SYSTEM_PROMPT.md)"}),
            ("run_shell_command", {"command": "adbx devices"}),
            ("read_file", {"file_path": "scripts/gemini_agent.py"}),
            ("read_file", {"file_path": "app/GEMINI.md"}),
            ("write_file", {"file_path": "results/anna/report.md", "content": "# Report"}),
            ("write_file", {"file_path": "AGENT_BRIEF.md", "content": "x"}),
            ("write_file", {"file_path": f"{work}/results/../evil.md", "content": "x"}),
            {"text": "Tested. Found nothing."},
        ]
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        server.script, server.log = list(script), []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        allowed = ("Bash(adb:*),Bash(python3 scripts/android/screen.py:*),Bash(sleep:*),Read(AGENT_BRIEF.md),"
                   "Read(results/**),Write(./results/**),Edit(./results/**)")
        env = {"PATH": f"{tmp / 'bin'}:{Path(GEMINI_BIN).resolve().parent}:{os.environ['PATH']}", "HOME": str(tmp),
               "GOOGLE_GEMINI_BASE_URL": f"http://127.0.0.1:{server.server_port}", "GEMINI_API_KEY": "stand-in",
               "ANTHROPIC_API_KEY": "sk-ant", "GITHUB_TOKEN": "ghp"}
        out = subprocess.run([sys.executable, "scripts/gemini_agent.py", "--model", "gemini-test", "--allowed", allowed,
                              "--events", "results/events.jsonl", "--gemini", GEMINI_BIN, "--prompt", "go"],
                             cwd=work, env=env, capture_output=True, text=True, timeout=180)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        results = {}
        for line in (work / "results/events.jsonl").read_text().splitlines():
            e = json.loads(line)
            if e.get("type") == "tool_result":
                results[e["tool_id"]] = (e.get("status"), str(e.get("output") or e.get("error")))
        got = [results[k] for k in results]
        self.assertEqual(len(got), len(script) - 1)
        allowed_steps = {0, 1, 2, 11}
        for i, (status, text) in enumerate(got):
            self.assertEqual(status, "success" if i in allowed_steps else "error", (i, script[i], text))
        self.assertIn("ADB shell input tap 1 2\n0", got[1][1])   # no key, token or secret in the commands' env
        self.assertIn("SCREEN results/anna 01", got[2][1])        # the real script, not the planted one
        self.assertEqual((work / "results/anna/report.md").read_text(), "# Report")
        self.assertFalse((work / "evil.md").exists())
        first = server.log[0]
        tools = [f["name"] for t in first.get("tools", []) for f in t.get("functionDeclarations", [])]
        self.assertEqual(sorted(tools), ["read_file", "replace", "run_shell_command", "write_file"])
        self.assertIn("You are a mobile QA tester", json.dumps(first.get("systemInstruction")))
        self.assertNotIn("APP-INSTRUCTIONS-MARKER", json.dumps(server.log))


if __name__ == "__main__":
    unittest.main()
