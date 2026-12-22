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
    "env_names": sorted(os.environ),
    "LLM_API_KEY": os.environ.get("LLM_API_KEY"),
    "OPENAI_API_KEY": os.environ.get("OPENAI_API_KEY"),
    "ANTHROPIC_AUTH_TOKEN": os.environ.get("ANTHROPIC_AUTH_TOKEN"),
    "ANTHROPIC_API_KEY": os.environ.get("ANTHROPIC_API_KEY"),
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
        with mock.patch.dict(os.environ, values, clear=True):
            rc = agent_with_keys.main(
                ["--out", str(self.out), "--err", str(self.err), "--", sys.executable, str(self.fake)]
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


if __name__ == "__main__":
    unittest.main()
