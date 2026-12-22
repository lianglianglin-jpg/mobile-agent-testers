#!/usr/bin/env python3
"""Run an agent command with numbered API keys and an optional fallback model.

GitHub Actions can pass ``LLM_API_KEY`` and ``LLM_API_KEY_2`` through
``LLM_API_KEY_10`` (the wrapper itself supports up to 20 numbered keys locally).
A key is replaced only when the attempt failed before any agent tool turn and
the failure is an authentication, credit/quota, rate-limit or usage-limit
error.  When ``LLM_FALLBACK_MODEL`` is set and the first
``LLM_FALLBACK_AFTER`` keys (default 2) hit a quota, usage or rate limit before
any tool turn, the wrapper tries that fallback model instead.  Once an agent
has made a tool turn, the run is never restarted, so an exhausted key cannot
double-charge the next account for work already done.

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
MODEL_LIMIT_STATUSES = {"credit", "rate_limit", "usage_limit"}
NUMBERED_KEY = re.compile(r"^(?:LLM|OPENAI|CODEX|GEMINI)_API_KEY_\d+$")
ANTHROPIC_MODEL_SLOTS = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
)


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


def fallback_settings(env):
    """(fallback model, number of primary keys to try before it), or ('', 2)."""
    if not env.get("LLM_BASE_URL"):
        return "", 2
    model = (env.get("LLM_FALLBACK_MODEL") or "").strip()
    if not model:
        return "", 2
    raw = (env.get("LLM_FALLBACK_AFTER") or "2").strip()
    try:
        after = int(raw)
    except ValueError:
        after = 2
    return model, max(1, after)


def command_model(cmd):
    for index, arg in enumerate(cmd[:-1]):
        if arg == "--model":
            return str(cmd[index + 1])
    return ""


def model_from_env(env):
    if env.get("AGENT_CLI") == "codex":
        model = (env.get("CODEX_MODEL") or "").strip()
        if model:
            return model
        raw = (env.get("MODEL") or "").strip()
        if raw.startswith("codex:"):
            return raw[len("codex:"):]
        return ""
    return (env.get("MODEL") or env.get("ANTHROPIC_MODEL") or "").strip()


def command_for_model(cmd, model):
    if not model:
        return list(cmd)
    out = list(cmd)
    for index, arg in enumerate(out[:-1]):
        if arg == "--model":
            out[index + 1] = model
            return out
    return out


def env_for_model(env, model, cli):
    if not model:
        return env
    out = env.copy()
    if cli == "codex":
        out["CODEX_MODEL"] = model
        if (out.get("MODEL") or "").startswith("codex"):
            out["MODEL"] = "codex:" + model
    else:
        for name in ANTHROPIC_MODEL_SLOTS:
            out[name] = model
        if out.get("MODEL"):
            out["MODEL"] = model
    return out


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
    cli = base.get("AGENT_CLI") or "claude"
    primary_model = command_model(cmd) or model_from_env(base)
    fallback_model, fallback_after = fallback_settings(base)
    if fallback_model == primary_model:
        fallback_model = ""

    if not keys:
        return run_child(cmd, child_env(base, var, ""), out_path, err_path)

    def attempt(model, key):
        argv = command_for_model(cmd, model)
        env = env_for_model(child_env(base, var, key), model, cli)
        code = run_child(argv, env, out_path, err_path)
        status, details = agent_status.classify(out_path, err_path)
        turns = details.get("num_turns")
        before_tools = turns is None or turns == 0
        return code, status, before_tools

    if len(keys) == 1 and not fallback_model:
        return run_child(cmd, child_env(base, var, keys[0]), out_path, err_path)

    notes = []
    paid_keys = keys[:fallback_after] if fallback_model else keys
    auth_failed = set()
    saw_model_limit = False
    rc = 1

    for index, key in enumerate(paid_keys, 1):
        rc, status, before_tools = attempt(primary_model, key)
        if status == "auth":
            auth_failed.add(key)
        if status in MODEL_LIMIT_STATUSES:
            saw_model_limit = True
        if status in RETRYABLE and before_tools:
            if index < len(paid_keys):
                notes.append(
                    f"[agent_with_keys] key {index}/{len(paid_keys)}: {status} "
                    f"before any tool turn; trying key {index + 1}"
                )
                continue
            if fallback_model:
                fallback_keys = [value for value in paid_keys if value not in auth_failed]
                if fallback_keys and (saw_model_limit or status in MODEL_LIMIT_STATUSES):
                    notes.append(
                        f"[agent_with_keys] key {index}/{len(paid_keys)}: {status} "
                        f"before any tool turn; switching to fallback model {fallback_model}"
                    )
                    for fallback_index, fallback_key in enumerate(fallback_keys, 1):
                        rc, fb_status, fb_before_tools = attempt(fallback_model, fallback_key)
                        if fb_status in RETRYABLE and fb_before_tools:
                            if fallback_index < len(fallback_keys):
                                notes.append(
                                    f"[agent_with_keys] fallback model {fallback_model} "
                                    f"key {fallback_index}/{len(fallback_keys)}: {fb_status} "
                                    f"before any tool turn; trying key {fallback_index + 1}"
                                )
                                continue
                            notes.append(
                                f"[agent_with_keys] fallback model {fallback_model} "
                                f"key {fallback_index}/{len(fallback_keys)}: {fb_status} "
                                "before any tool turn; no more keys"
                            )
                        break
                    append_notes(err_path, notes)
                    return rc
            notes.append(
                f"[agent_with_keys] key {index}/{len(paid_keys)}: {status} "
                "before any tool turn; no more keys"
            )
        append_notes(err_path, notes)
        return rc

    append_notes(err_path, notes)
    return rc


if __name__ == "__main__":
    sys.exit(main())
