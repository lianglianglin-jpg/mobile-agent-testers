"""scripts/agent_with_keys.py: fail over exhausted company keys before tool use."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import agent_with_keys  # noqa: E402

FAKE_AGENT = r'''
import json
import os
import pathlib
import sys

state_path = pathlib.Path(os.environ["FAKE_STATE"])
count = int(state_path.read_text(encoding="utf-8")) if state_path.exists() else 0
state_path.write_text(str(count + 1), encoding="utf-8")

scenarios = json.loads(os.environ["FAKE_SCENARIOS"])
scenario = scenarios[min(count, len(scenarios) - 1)]
record = {
    "attempt": count + 1,
    "argv": sys.argv[1:],
    "env_names": sorted(os.environ),
    "LLM_API_KEY": os.environ.get("LLM_API_KEY"),
    "OPENAI_API_KEY": os.environ.get("OPENAI_API_KEY"),
    "ANTHROPIC_AUTH_TOKEN": os.environ.get("ANTHROPIC_AUTH_TOKEN"),
    "ANTHROPIC_API_KEY": os.environ.get("ANTHROPIC_API_KEY"),
    "MODEL": os.environ.get("MODEL"),
    "CODEX_MODEL": os.environ.get("CODEX_MODEL"),
    "ANTHROPIC_MODEL": os.environ.get("ANTHROPIC_MODEL"),
}
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(record) + "\n")
if scenario.get("stderr"):
    sys.stderr.write(scenario["stderr"])
sys.stdout.write(json.dumps(scenario["output"]))
sys.exit(scenario.get("rc", 0))
'''

QUOTA = {
    "type": "result",
    "subtype": "error",
    "is_error": True,
    "num_turns": 0,
    "result": "Quota exceeded. Check your plan and billing details.",
}
SUCCESS = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "num_turns": 3,
    "result": "finished",
}

QUOTA_AFTER_TOOLS = {
    "type": "result",
    "subtype": "error",
    "is_error": True,
    "num_turns": 4,
    "session_id": "926e047f-923c-456d-a8ed-dc3b1d01062d",
    "result": (
        "API Error: 403 Not enough quota to pre-consume for this request: "
        "$0.014682 remaining, $0.031496 required"
    ),
}
RESUMED_SUCCESS = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "num_turns": 2,
    "session_id": "926e047f-923c-456d-a8ed-dc3b1d01062d",
    "result": "finished after resume",
}


class Failover(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.fake = self.tmp / "fake_agent.py"
        self.fake.write_text(FAKE_AGENT, encoding="utf-8")
        self.out = self.tmp / "agent-output.json"
        self.err = self.tmp / "agent-errors.txt"
        self.state = self.tmp / "state"
        self.log = self.tmp / "log.jsonl"
        self.clean = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("LLM_", "OPENAI_", "CODEX_", "GEMINI_", "ANTHROPIC_", "CLAUDE_CODE_"))
        }

    def run_wrapper(self, scenarios, **env):
        values = {
            **self.clean,
            "FAKE_STATE": str(self.state),
            "FAKE_SCENARIOS": json.dumps(scenarios),
            "FAKE_LOG": str(self.log),
            "LLM_BASE_URL": "https://crs.skyunion.net/v1",
            "AGENT_CLI": "claude",
            **env,
        }
        model = values.get("CODEX_MODEL") or values.get("MODEL") or "claude-sonnet-5"
        if values.get("AGENT_CLI") == "codex" and model.startswith("codex:"):
            model = model[len("codex:"):]
        with mock.patch.dict(os.environ, values, clear=True):
            rc = agent_with_keys.main(
                ["--out", str(self.out), "--err", str(self.err), "--",
                 sys.executable, str(self.fake), "--model", model]
            )
        calls = []
        if self.log.exists():
            calls = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        return rc, calls

    def test_quota_failure_before_tools_tries_the_next_key(self):
        rc, calls = self.run_wrapper(
            [{"rc": 1, "output": QUOTA}, {"rc": 0, "output": SUCCESS}],
            LLM_API_KEY="company-key-one",
            LLM_API_KEY_2="company-key-two",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["LLM_API_KEY"], "company-key-one")
        self.assertEqual(calls[0]["ANTHROPIC_AUTH_TOKEN"], "company-key-one")
        self.assertEqual(calls[1]["LLM_API_KEY"], "company-key-two")
        self.assertEqual(calls[1]["ANTHROPIC_AUTH_TOKEN"], "company-key-two")
        self.assertEqual(json.loads(self.out.read_text(encoding="utf-8")), SUCCESS)
        errors = self.err.read_text(encoding="utf-8")
        self.assertIn("key 1/2: credit before any tool turn; trying key 2", errors)
        self.assertNotIn("company-key-one", errors)
        self.assertNotIn("company-key-two", errors)
        self.assertNotIn("company-key-one", self.out.read_text(encoding="utf-8"))
        self.assertNotIn("company-key-two", self.out.read_text(encoding="utf-8"))

    def test_company_gateway_invalid_token_tries_the_next_key(self):
        invalid = {
            "type": "result",
            "subtype": "error",
            "is_error": True,
            "num_turns": 0,
            "result": "401 Invalid token",
        }
        rc, calls = self.run_wrapper(
            [{"rc": 1, "output": invalid}, {"rc": 0, "output": SUCCESS}],
            LLM_API_KEY="company-key-one",
            LLM_API_KEY_2="company-key-two",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 2)
        self.assertIn("key 1/2: auth", self.err.read_text(encoding="utf-8"))

    def test_no_retry_after_a_tool_turn_started(self):
        after_tools = {
            "type": "result",
            "subtype": "error",
            "is_error": True,
            "num_turns": 1,
            "result": "Quota exceeded. Check your plan and billing details.",
        }
        rc, calls = self.run_wrapper(
            [{"rc": 1, "output": after_tools}, {"rc": 0, "output": SUCCESS}],
            LLM_API_KEY="company-key-one",
            LLM_API_KEY_2="company-key-two",
        )
        self.assertEqual(rc, 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["LLM_API_KEY"], "company-key-one")
        self.assertNotIn("trying key 2", self.err.read_text(encoding="utf-8"))

    @staticmethod
    def resume_session_of(call):
        argv = call["argv"]
        if "--resume" not in argv:
            return ""
        return argv[argv.index("--resume") + 1]

    def test_quota_after_tools_resumes_same_session_on_next_key(self):
        rc, calls = self.run_wrapper(
            [{"rc": 1, "output": QUOTA_AFTER_TOOLS}, {"rc": 0, "output": RESUMED_SUCCESS}],
            LLM_API_KEY="company-key-one",
            LLM_API_KEY_2="company-key-two",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 2)
        session = QUOTA_AFTER_TOOLS["session_id"]
        self.assertEqual(self.resume_session_of(calls[0]), "")
        self.assertEqual(self.resume_session_of(calls[1]), session)
        self.assertEqual(calls[1]["LLM_API_KEY"], "company-key-two")
        self.assertEqual(calls[1]["argv"][calls[1]["argv"].index("--model") + 1], "claude-sonnet-5")
        errors = self.err.read_text(encoding="utf-8")
        self.assertIn("key 1/2: credit after 4 turns; resuming same session on key 2", errors)
        self.assertNotIn("company-key-one", errors)
        self.assertNotIn("company-key-two", errors)
        self.assertNotIn("company-key-one", self.out.read_text(encoding="utf-8"))

    def test_two_quota_after_tools_fall_back_to_free_model_resuming_same_session(self):
        rc, calls = self.run_wrapper(
            [
                {"rc": 1, "output": QUOTA_AFTER_TOOLS},
                {"rc": 1, "output": QUOTA_AFTER_TOOLS},
                {"rc": 0, "output": RESUMED_SUCCESS},
            ],
            LLM_API_KEY="company-key-one",
            LLM_API_KEY_2="company-key-two",
            LLM_FALLBACK_MODEL="deepseek-flash-latest",
            LLM_FALLBACK_AFTER="2",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 3)
        session = QUOTA_AFTER_TOOLS["session_id"]
        self.assertEqual(
            [self.resume_session_of(call) for call in calls],
            ["", session, session],
        )
        self.assertEqual(
            [call["argv"][call["argv"].index("--model") + 1] for call in calls],
            ["claude-sonnet-5", "claude-sonnet-5", "deepseek-flash-latest"],
        )
        errors = self.err.read_text(encoding="utf-8")
        self.assertIn("key 1/2: credit after 4 turns; resuming same session on key 2", errors)
        self.assertIn(
            "key 2/2: credit after 4 turns; switching to fallback model deepseek-flash-latest "
            "and resuming same session",
            errors,
        )

    def test_resume_keeps_the_known_session_when_a_refusal_omits_its_id(self):
        refused = {key: value for key, value in QUOTA_AFTER_TOOLS.items() if key != "session_id"}
        refused["num_turns"] = 0
        rc, calls = self.run_wrapper(
            [
                {"rc": 1, "output": QUOTA_AFTER_TOOLS},
                {"rc": 1, "output": refused},
                {"rc": 0, "output": RESUMED_SUCCESS},
            ],
            LLM_API_KEY="company-key-one",
            LLM_API_KEY_2="company-key-two",
            LLM_FALLBACK_MODEL="deepseek-flash-latest",
            LLM_FALLBACK_AFTER="2",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 3)
        session = QUOTA_AFTER_TOOLS["session_id"]
        self.assertEqual(
            [self.resume_session_of(call) for call in calls],
            ["", session, session],
        )
        self.assertEqual(calls[2]["argv"][calls[2]["argv"].index("--model") + 1], "deepseek-flash-latest")
        errors = self.err.read_text(encoding="utf-8")
        self.assertIn(
            "key 2/2: credit before any tool turn; switching to fallback model "
            "deepseek-flash-latest and resuming same session",
            errors,
        )

    def test_auth_failure_on_second_key_still_falls_back_to_the_free_model(self):
        # Matches run 50979997475: key 1 was out of quota, key 2 was rejected with 401.
        quota_turn = dict(QUOTA_AFTER_TOOLS, num_turns=1)
        invalid = {
            "type": "result",
            "subtype": "success",
            "is_error": True,
            "num_turns": 1,
            "session_id": QUOTA_AFTER_TOOLS["session_id"],
            "api_error_status": 401,
            "result": "Failed to authenticate. API Error: 401 Invalid token",
        }
        rc, calls = self.run_wrapper(
            [
                {"rc": 1, "output": quota_turn},
                {"rc": 1, "output": invalid},
                {"rc": 0, "output": RESUMED_SUCCESS},
            ],
            LLM_API_KEY="company-key-one",
            LLM_API_KEY_2="company-key-two",
            LLM_FALLBACK_MODEL="deepseek-flash-latest",
            LLM_FALLBACK_AFTER="2",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 3)
        session = QUOTA_AFTER_TOOLS["session_id"]
        self.assertEqual(
            [self.resume_session_of(call) for call in calls],
            ["", session, session],
        )
        self.assertEqual(
            [call["LLM_API_KEY"] for call in calls],
            ["company-key-one", "company-key-two", "company-key-one"],
        )
        self.assertEqual(
            [call["argv"][call["argv"].index("--model") + 1] for call in calls],
            ["claude-sonnet-5", "claude-sonnet-5", "deepseek-flash-latest"],
        )
        errors = self.err.read_text(encoding="utf-8")
        self.assertIn("key 1/2: credit after 1 turn; resuming same session on key 2", errors)
        self.assertIn(
            "key 2/2: auth after 1 turn; switching to fallback model deepseek-flash-latest "
            "and resuming same session",
            errors,
        )

    def test_no_resume_after_tools_for_a_non_quota_error(self):
        broken = {
            "type": "result",
            "subtype": "error",
            "is_error": True,
            "num_turns": 4,
            "session_id": QUOTA_AFTER_TOOLS["session_id"],
            "result": "Execution error: the screen tool failed",
        }
        rc, calls = self.run_wrapper(
            [{"rc": 1, "output": broken}, {"rc": 0, "output": RESUMED_SUCCESS}],
            LLM_API_KEY="company-key-one",
            LLM_API_KEY_2="company-key-two",
            LLM_FALLBACK_MODEL="deepseek-flash-latest",
        )
        self.assertEqual(rc, 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.resume_session_of(calls[0]), "")

    def test_numbered_only_keys_work_and_unused_keys_are_not_in_child_env(self):
        rc, calls = self.run_wrapper(
            [{"rc": 1, "output": QUOTA}, {"rc": 0, "output": SUCCESS}],
            LLM_API_KEY_2="company-key-two",
            LLM_API_KEY_3="company-key-three",
            GEMINI_API_KEY_3="unrelated-numbered-key",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["LLM_API_KEY"], "company-key-two")
        self.assertEqual(calls[1]["LLM_API_KEY"], "company-key-three")
        for call in calls:
            for hidden in ("LLM_API_KEY_2", "LLM_API_KEY_3", "GEMINI_API_KEY_3"):
                self.assertNotIn(hidden, call["env_names"])
        self.assertNotIn("company-key-two", self.out.read_text(encoding="utf-8"))
        self.assertNotIn("company-key-three", self.err.read_text(encoding="utf-8"))

    def test_all_exhausted_stops_after_the_last_key(self):
        rc, calls = self.run_wrapper(
            [{"rc": 1, "output": QUOTA}],
            LLM_API_KEY="company-key-one",
            LLM_API_KEY_2="company-key-two",
        )
        self.assertEqual(rc, 1)
        self.assertEqual(len(calls), 2)
        errors = self.err.read_text(encoding="utf-8")
        self.assertIn("key 1/2: credit before any tool turn; trying key 2", errors)
        self.assertIn("key 2/2: credit before any tool turn; no more keys", errors)

    def test_two_quota_failures_switch_to_free_fallback_model(self):
        rc, calls = self.run_wrapper(
            [{"rc": 1, "output": QUOTA}, {"rc": 1, "output": QUOTA}, {"rc": 0, "output": SUCCESS}],
            LLM_API_KEY="company-key-one",
            LLM_API_KEY_2="company-key-two",
            LLM_FALLBACK_MODEL="deepseek-flash-latest",
            LLM_FALLBACK_AFTER="2",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0]["argv"][calls[0]["argv"].index("--model") + 1], "claude-sonnet-5")
        self.assertEqual(calls[1]["argv"][calls[1]["argv"].index("--model") + 1], "claude-sonnet-5")
        self.assertEqual(calls[2]["argv"][calls[2]["argv"].index("--model") + 1], "deepseek-flash-latest")
        self.assertEqual(calls[2]["ANTHROPIC_MODEL"], "deepseek-flash-latest")
        self.assertEqual(calls[2]["LLM_API_KEY"], "company-key-one")
        errors = self.err.read_text(encoding="utf-8")
        self.assertIn("switching to fallback model deepseek-flash-latest", errors)
        self.assertNotIn("company-key-one", errors)
        self.assertNotIn("company-key-two", errors)

    def test_only_first_two_paid_keys_are_tried_before_free_fallback(self):
        rc, calls = self.run_wrapper(
            [{"rc": 1, "output": QUOTA}, {"rc": 1, "output": QUOTA}, {"rc": 0, "output": SUCCESS}],
            LLM_API_KEY="company-key-one",
            LLM_API_KEY_2="company-key-two",
            LLM_API_KEY_3="company-key-three",
            LLM_FALLBACK_MODEL="deepseek-flash-latest",
            LLM_FALLBACK_AFTER="2",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 3)
        self.assertEqual([call["LLM_API_KEY"] for call in calls],
                         ["company-key-one", "company-key-two", "company-key-one"])
        self.assertEqual(calls[2]["argv"][calls[2]["argv"].index("--model") + 1], "deepseek-flash-latest")

    def test_a_single_key_still_switches_to_the_free_fallback_model(self):
        rc, calls = self.run_wrapper(
            [{"rc": 1, "output": QUOTA}, {"rc": 0, "output": SUCCESS}],
            LLM_API_KEY="company-key-one",
            LLM_FALLBACK_MODEL="deepseek-flash-latest",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["argv"][calls[1]["argv"].index("--model") + 1], "deepseek-flash-latest")

    def test_auth_failures_do_not_switch_to_the_fallback_model(self):
        invalid = {
            "type": "result",
            "subtype": "error",
            "is_error": True,
            "num_turns": 0,
            "result": "401 Invalid token",
        }
        rc, calls = self.run_wrapper(
            [{"rc": 1, "output": invalid}, {"rc": 1, "output": invalid}, {"rc": 0, "output": SUCCESS}],
            LLM_API_KEY="company-key-one",
            LLM_API_KEY_2="company-key-two",
            LLM_FALLBACK_MODEL="deepseek-flash-latest",
        )
        self.assertEqual(rc, 1)
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertEqual(call["argv"][call["argv"].index("--model") + 1], "claude-sonnet-5")
        self.assertNotIn("fallback model", self.err.read_text(encoding="utf-8"))

    def test_no_fallback_after_a_tool_turn_started(self):
        after_tools = {
            "type": "result",
            "subtype": "error",
            "is_error": True,
            "num_turns": 1,
            "result": "Quota exceeded. Check your plan and billing details.",
        }
        rc, calls = self.run_wrapper(
            [{"rc": 1, "output": after_tools}, {"rc": 0, "output": SUCCESS}],
            LLM_API_KEY="company-key-one",
            LLM_API_KEY_2="company-key-two",
            LLM_FALLBACK_MODEL="deepseek-flash-latest",
        )
        self.assertEqual(rc, 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["argv"][calls[0]["argv"].index("--model") + 1], "claude-sonnet-5")

    def test_codex_fallback_rewrites_its_model_argument_and_environment(self):
        rc, calls = self.run_wrapper(
            [{"rc": 1, "output": QUOTA}, {"rc": 0, "output": SUCCESS}],
            AGENT_CLI="codex",
            MODEL="codex:claude-sonnet-5",
            CODEX_MODEL="claude-sonnet-5",
            LLM_API_KEY="company-key-one",
            LLM_FALLBACK_MODEL="deepseek-flash-latest",
            LLM_FALLBACK_AFTER="1",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["argv"][calls[1]["argv"].index("--model") + 1], "deepseek-flash-latest")
        self.assertEqual(calls[1]["CODEX_MODEL"], "deepseek-flash-latest")
        self.assertEqual(calls[1]["MODEL"], "codex:deepseek-flash-latest")

    def test_codex_custom_gateway_prefers_numbered_llm_keys(self):
        var, keys = agent_with_keys.configured_keys(
            {
                "AGENT_CLI": "codex",
                "LLM_BASE_URL": "https://crs.skyunion.net/v1",
                "LLM_API_KEY_2": "company-key-two",
                "OPENAI_API_KEY": "official-openai-key",
            }
        )
        self.assertEqual(var, "LLM_API_KEY")
        self.assertEqual(keys, ["company-key-two"])

    def test_api_keys_are_ordered_deduplicated_and_capped_at_twenty(self):
        keys = agent_with_keys.api_keys(
            "LLM_API_KEY",
            {
                "LLM_API_KEY": " one ",
                "LLM_API_KEY_2": "two",
                "LLM_API_KEY_3": "one",
                "LLM_API_KEY_20": "twenty",
                "LLM_API_KEY_21": "ignored",
            },
        )
        self.assertEqual(keys, ["one", "two", "twenty"])


class ResumeCommand(unittest.TestCase):
    def test_resume_replaces_the_original_prompt_and_appends_the_session(self):
        cmd = ["claude", "-p", "original brief", "--model", "claude-sonnet-5", "--max-turns", "200"]
        out = agent_with_keys.command_for_resume(cmd, "sess-1")
        self.assertEqual(out[0:3], ["claude", "-p", agent_with_keys.RESUME_PROMPT])
        self.assertEqual(out[-2:], ["--resume", "sess-1"])
        self.assertEqual(cmd[2], "original brief")


class Wiring(unittest.TestCase):
    def test_every_platform_uses_the_key_wrapper(self):
        for runner in ("scripts/android/run_agent.sh", "scripts/ios/run_agent.sh", "scripts/web/run_agent.sh"):
            with self.subTest(runner=runner):
                text = (ROOT / runner).read_text(encoding="utf-8")
                self.assertIn("python3 scripts/agent_with_keys.py", text)

    def test_workflow_passes_the_free_fallback_to_all_three_agent_jobs(self):
        wf = (ROOT / ".github/workflows/agent-testers.yml").read_text(encoding="utf-8")
        self.assertEqual(wf.count("LLM_FALLBACK_MODEL:"), 3)
        self.assertEqual(wf.count("LLM_FALLBACK_AFTER:"), 3)
        self.assertIn("deepseek-flash-latest", wf)

    def test_workflow_can_route_through_optional_relay(self):
        wf = (ROOT / ".github/workflows/agent-testers.yml").read_text(encoding="utf-8")
        self.assertEqual(wf.count("vars.LLM_RELAY_URL || inputs.llm_base_url"), 4)
        self.assertEqual(wf.count("LLM_RELAY_TOKEN: ${{"), 4)


if __name__ == "__main__":
    unittest.main()

