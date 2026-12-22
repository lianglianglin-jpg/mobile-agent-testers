#!/usr/bin/env python3
"""Run an agent command with optional numbered model API keys.

GitHub Actions can pass ``LLM_API_KEY`` and ``LLM_API_KEY_2`` through
``LLM_API_KEY_10`` (the wrapper itself supports up to 20 numbered keys locally).
The same pattern works for ``OPENAI_API_KEY``, ``CODEX_API_KEY`` and
``GEMINI_API_KEY``.  A key is replaced only when the attempt failed before any
agent tool turn and the failure is an authentication, credit/quota, rate-limit
or usage-limit error.  Once an agent has made a tool turn, the run is never
restarted, so an exhausted key cannot double-charge the next account for work
already done.

No key is written to stdout, stderr or a result file by this wrapper.
"""
import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import agent_status  # noqa: E402

MAX_KEYS = 20
RETRYABLE = {"auth", "credit", "rate_limit", "usage_limit"}
NUMBERED_KEY = re.compile(r"^(?:LLM|OPENAI|CODEX|GEMINI)_API_KEY_\d+$")


def api_keys(primary, env):
    """Return distinct non-empty values from primary, primary_2, primary_3..."""
    keys = []
    names = [primary] + [f"{primary}_{i}" for i in range(2, MAX_KEYS + 1)]
    for name in names:
        value = (env.get(name) or "").strip()
        if value and value not in keys:
            keys.append(value)
    return keys


def configured_keys(env):
    """Return (environment variable to override, keys) for the selected agent CLI."""
    cli = env.get("AGENT_CLI") or "claude"
    custom_base = bool(env.get("LLM_BASE_URL"))
    if custom_base:
        if cli not in ("claude", "codex"):
            return "", []
        candidates = ("LLM_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY") if cli == "codex" else ("LLM_API_KEY",)
    elif cli == "codex":
        candidates = ("CODEX_API_KEY", "OPENAI_API_KEY")
    elif cli == "gemini":
        candidates = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
    elif cli == "opencode":
        candidates = ("LLM_API_KEY",)
    else:
        return "", []
    for primary in candidates:
        keys = api_keys(primary, env)
        if keys:
            return primary, keys
    if custom_base and cli == "codex":
        return "LLM_API_KEY", []
    return candidates[0], []


def child_env(base, var, key):
    env = base.copy()
    for name in list(env):
        if NUMBERED_KEY.match(name):
            env.pop(name, None)
    if not var or not key:
        return env
    env[var] = key
    if var == "LLM_API_KEY":
        if env.get("LLM_BASE_URL") and (env.get("AGENT_CLI") or "claude") != "codex":
            env["ANTHROPIC_AUTH_TOKEN"] = key
            env["ANTHROPIC_API_KEY"] = ""
            env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
    elif var == "OPENAI_API_KEY":
        env.pop("CODEX_API_KEY", None)
    elif var == "GEMINI_API_KEY":
        env.pop("GOOGLE_API_KEY", None)
    return env


def run_child(cmd, env, out_path, err_path):
    out_path.parent.mkdir(parents=True, exist_ok=True)
    err_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(out_path, "wb") as out, open(err_path, "wb") as err:
            return subprocess.run(cmd, env=env, stdout=out, stderr=err).returncode
    except OSError as exc:
        err_path.write_text(f"agent_with_keys: cannot run {cmd[0]}: {exc}\n", encoding="utf-8")
        return 127


def append_notes(err_path, notes):
    if not notes:
        return
    try:
        with open(err_path, "a", encoding="utf-8") as err:
            err.write("\n" + "\n".join(notes) + "\n")
    except OSError:
        pass


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True, help="where the agent result JSON goes")
    ap.add_argument("--err", required=True, help="where the agent stderr goes")
    ap.add_argument("cmd", nargs=argparse.REMAINDER, help="agent command after --")
    args = ap.parse_args(argv)
    cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
    if not cmd:
        ap.error("missing agent command after --")

    out_path, err_path = Path(args.out), Path(args.err)
    base = os.environ.copy()
    var, keys = configured_keys(base)
    if len(keys) <= 1:
        return run_child(cmd, child_env(base, var, keys[0] if keys else ""), out_path, err_path)

    notes = []
    rc = 1
    for index, key in enumerate(keys, 1):
        rc = run_child(cmd, child_env(base, var, key), out_path, err_path)
        status, details = agent_status.classify(out_path, err_path)
        turns = details.get("num_turns")
        before_tools = turns is None or turns == 0
        if status in RETRYABLE and before_tools:
            if index < len(keys):
                notes.append(
                    f"[agent_with_keys] key {index}/{len(keys)}: {status} "
                    f"before any tool turn; trying key {index + 1}"
                )
                continue
            notes.append(f"[agent_with_keys] key {index}/{len(keys)}: {status} before any tool turn; no more keys")
        break
    append_notes(err_path, notes)
    return rc


if __name__ == "__main__":
    sys.exit(main())
