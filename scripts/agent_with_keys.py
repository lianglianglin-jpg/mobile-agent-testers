#!/usr/bin/env python3
"""Run an agent command with numbered API keys and an optional fallback model.

GitHub Actions can pass ``LLM_API_KEY`` and ``LLM_API_KEY_2`` through
``LLM_API_KEY_10`` (the wrapper itself supports up to 20 numbered keys locally).
A key is replaced when an attempt fails before any tool turn and the failure is an
authentication, credit/quota, rate-limit or usage-limit error.  When
``LLM_FALLBACK_MODEL`` is set and the first ``LLM_FALLBACK_AFTER`` keys (default 2)
hit a quota, usage or rate limit, the wrapper tries that fallback model instead.
After Claude tools have started, only a quota/usage/rate-limit failure with a saved
session id is resumed on the next key or fallback model, so completed tool actions
are not restarted.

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
RESUME_PROMPT = (
    "Continue the same task from the exact point where the previous API request stopped. "
    "The last request was refused before it completed. Do not repeat actions that already "
    "succeeded; inspect the current screen first, then continue until the final report."
)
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


def turn_note(turns):
    if not turns:
        return "before any tool turn"
    unit = "turn" if turns == 1 else "turns"
    return f"after {turns} {unit}"


def command_for_resume(cmd, session_id):
    """Resume the saved Claude session instead of re-running its original prompt."""
    out = list(cmd)
    for index, arg in enumerate(out[:-1]):
        if arg in ("-p", "--print") and not out[index + 1].startswith("-"):
            out[index + 1] = RESUME_PROMPT
            break
    out.extend(["--resume", session_id])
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

    if len(keys) == 1 and not fallback_model:
        return run_child(cmd, child_env(base, var, keys[0]), out_path, err_path)

    notes = []
    paid_keys = keys[:fallback_after] if fallback_model else keys
    auth_failed = set()
    saw_model_limit = False
    rc = 1
    session_id = ""
    tools_started = False

    def attempt(model, key, resume_session=""):
        argv = command_for_model(cmd, model)
        if resume_session:
            argv = command_for_resume(argv, resume_session)
        env = env_for_model(child_env(base, var, key), model, cli)
        code = run_child(argv, env, out_path, err_path)
        status, details = agent_status.classify(out_path, err_path)
        turns = details.get("num_turns")
        before_tools = turns is None or turns == 0
        attempt_session = str(details.get("session_id") or "")
        return code, status, before_tools, attempt_session, turns

    def main_attempt(model, key, resume_session=""):
        nonlocal rc, session_id, tools_started
        rc, status, before_tools, attempt_session, turns = attempt(model, key, resume_session)
        if attempt_session:
            session_id = attempt_session
        elif not tools_started:
            session_id = ""
        if not before_tools:
            tools_started = True
        return status, before_tools, turns

    def run_fallback(fallback_keys, resume_session=""):
        nonlocal rc, session_id, tools_started
        fb_resume = resume_session
        for fallback_index, fallback_key in enumerate(fallback_keys, 1):
            rc, fb_status, fb_before, fb_session, fb_turns = attempt(fallback_model, fallback_key, fb_resume)
            if fb_session:
                session_id = fb_session
            if not fb_before:
                tools_started = True
            resume_available = tools_started and cli == "claude" and bool(session_id)
            retryable = fb_status in RETRYABLE and (resume_available or (fb_before and not tools_started))
            if retryable:
                if fallback_index < len(fallback_keys):
                    if resume_available:
                        notes.append(
                            f"[agent_with_keys] fallback model {fallback_model} "
                            f"key {fallback_index}/{len(fallback_keys)}: {fb_status} "
                            f"{turn_note(fb_turns)}; resuming same session on key {fallback_index + 1}"
                        )
                        fb_resume = session_id
                    else:
                        notes.append(
                            f"[agent_with_keys] fallback model {fallback_model} "
                            f"key {fallback_index}/{len(fallback_keys)}: {fb_status} "
                            f"{turn_note(fb_turns)}; trying key {fallback_index + 1}"
                        )
                        fb_resume = ""
                    continue
                notes.append(
                    f"[agent_with_keys] fallback model {fallback_model} "
                    f"key {fallback_index}/{len(fallback_keys)}: {fb_status} "
                    f"{turn_note(fb_turns)}; no more keys"
                )
            break
        append_notes(err_path, notes)
        return rc

    for index, key in enumerate(paid_keys, 1):
        resume_session = session_id if (tools_started and cli == "claude") else ""
        status, before_tools, turns = main_attempt(primary_model, key, resume_session)
        if status == "auth":
            auth_failed.add(key)
        if status in MODEL_LIMIT_STATUSES:
            saw_model_limit = True
        resume_available = tools_started and cli == "claude" and bool(session_id)

        if status in RETRYABLE and (before_tools or resume_available):
            if index < len(paid_keys):
                if resume_available:
                    notes.append(
                        f"[agent_with_keys] key {index}/{len(paid_keys)}: {status} "
                        f"{turn_note(turns)}; resuming same session on key {index + 1}"
                    )
                else:
                    notes.append(
                        f"[agent_with_keys] key {index}/{len(paid_keys)}: {status} "
                        f"before any tool turn; trying key {index + 1}"
                    )
                    session_id = ""
                continue
            if fallback_model and not resume_available:
                fallback_keys = [value for value in paid_keys if value not in auth_failed]
                if fallback_keys and (saw_model_limit or status in MODEL_LIMIT_STATUSES):
                    notes.append(
                        f"[agent_with_keys] key {index}/{len(paid_keys)}: {status} "
                        f"before any tool turn; switching to fallback model {fallback_model}"
                    )
                    return run_fallback(fallback_keys)
            if fallback_model and resume_available and status in MODEL_LIMIT_STATUSES:
                fallback_keys = [value for value in paid_keys if value not in auth_failed]
                if fallback_keys:
                    notes.append(
                        f"[agent_with_keys] key {index}/{len(paid_keys)}: {status} "
                        f"{turn_note(turns)}; switching to fallback model {fallback_model} "
                        "and resuming same session"
                    )
                    return run_fallback(fallback_keys, session_id)
            notes.append(
                f"[agent_with_keys] key {index}/{len(paid_keys)}: {status} "
                f"{turn_note(turns)}; no more keys"
            )
        append_notes(err_path, notes)
        return rc

    append_notes(err_path, notes)
    return rc


if __name__ == "__main__":
    sys.exit(main())
