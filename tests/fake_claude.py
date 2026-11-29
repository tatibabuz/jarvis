"""Stand-in for the Claude Code executable used by test_claude_cli.py.

Behaviour is chosen by JARVIS_FAKE_SCENARIO. argv, stdin and the environment keys it
received are written to JARVIS_FAKE_RECORD so tests can assert what the adapter passed.
Event shapes mirror a real Claude Code 2.1.302 `-p --output-format stream-json` run.
"""
import json
import os
import sys
import time

scenario = os.environ.get("JARVIS_FAKE_SCENARIO", "success")
argv = sys.argv[1:]

if argv[:2] == ["auth", "status"]:
    cfg = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    d = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "configDirectory": cfg,
         "email": "owner@example.invalid", "subscriptionType": "pro"}
    if scenario == "auth_logged_out":
        d = {"loggedIn": False, "authMethod": "none", "apiProvider": "firstParty", "configDirectory": cfg}
    elif scenario == "auth_api_key":
        d.update(authMethod="api_key")
    elif scenario == "auth_other_dir":
        d.update(configDirectory=os.path.join(os.path.expanduser("~"), ".claude-somebody-else"))
    record = os.environ.get("JARVIS_FAKE_RECORD")
    if record:
        with open(record, "w", encoding="utf-8") as f:
            json.dump({"argv": argv, "env_keys": sorted(os.environ)}, f)
    print(json.dumps(d))
    sys.exit(0 if d["loggedIn"] else 1)

if "--input-format" in argv and argv[argv.index("--input-format") + 1] == "stream-json":
    # Persistent voice session (core/conversation.ClaudeSession): one JSON user message per line; each answer
    # streams as text deltas then a result. Replies cycle through JARVIS_FAKE_REPLIES (JSON list).
    sid = argv[argv.index("--session-id") + 1]
    tools = [t for t in argv[argv.index("--tools") + 1].split(",") if t]
    replies = json.loads(os.environ.get("JARVIS_FAKE_REPLIES", '["Tamam efendim."]'))
    record = os.environ.get("JARVIS_FAKE_RECORD")
    if record:
        with open(record, "w", encoding="utf-8") as f:
            json.dump({"argv": argv, "cwd": os.getcwd(), "env_keys": sorted(os.environ), "messages": []}, f)
    sys.stdin.reconfigure(encoding="utf-8")                  # the session writes UTF-8, as the real CLI reads it
    for n, line in enumerate(sys.stdin):
        msg = json.loads(line)
        if record:
            with open(record, encoding="utf-8") as f:
                rec = json.load(f)
            rec["messages"].append(msg["message"]["content"])
            with open(record, "w", encoding="utf-8") as f:
                json.dump(rec, f)
        out = sys.stdout
        if n == 0:
            out.write(json.dumps({"type": "system", "subtype": "init", "session_id": sid, "apiKeySource": "none",
                                  "permissionMode": "default", "model": "claude-haiku-5-5", "mcp_servers": [],
                                  "tools": ["Bash"] if scenario == "voice_extra_tools" else tools}) + "\n")
        if scenario == "voice_limit" and n == 1:
            out.write(json.dumps({"type": "rate_limit_event", "rate_limit_info": {
                "status": "rejected", "rateLimitType": "five_hour", "resetsAt": int(time.time()) + 3600}}) + "\n")
            out.flush()
            continue
        text = replies[n % len(replies)]
        for i in range(0, len(text), 7):
            out.write(json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {
                "type": "text_delta", "text": text[i:i + 7]}}}) + "\n")
            out.flush()
            time.sleep(float(os.environ.get("JARVIS_FAKE_DELAY", "0")))
        out.write(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text,
                              "session_id": sid}) + "\n")
        out.flush()
    sys.exit(0)

sys.stdin.reconfigure(encoding="utf-8")   # the adapter writes UTF-8, as the real CLI reads it
prompt = sys.stdin.read()
sid = argv[argv.index("--session-id") + 1] if "--session-id" in argv else "none"
tools = [t for t in argv[argv.index("--tools") + 1].split(",") if t] if "--tools" in argv else ["Bash"]
record = os.environ.get("JARVIS_FAKE_RECORD")
if record:
    with open(record, "w", encoding="utf-8") as f:
        json.dump({"argv": argv, "stdin": prompt, "cwd": os.getcwd(), "env_keys": sorted(os.environ),
                   "claude_config_dir": os.environ.get("CLAUDE_CONFIG_DIR")}, f)


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


init = {"type": "system", "subtype": "init", "session_id": sid, "tools": tools, "apiKeySource": "none",
        "permissionMode": "default", "model": "claude-haiku-5-5", "mcp_servers": []}
if scenario == "api_key_source":
    init["apiKeySource"] = "ANTHROPIC_API_KEY"
elif scenario == "extra_tools":
    init["tools"] = tools + ["mcp__claude_ai_Gmail__send"]
elif scenario == "bypass_mode":
    init["permissionMode"] = "bypassPermissions"
elif scenario == "wrong_session":
    init["session_id"] = "00000000-0000-0000-0000-000000000000"

if scenario == "flow":
    # Writer/Reviewer chosen by argv; per-call behaviour scripted in JARVIS_FAKE_PLAN, counters kept in a file.
    import re
    import subprocess
    plan = json.loads(os.environ["JARVIS_FAKE_PLAN"])
    state_file = os.environ["JARVIS_FAKE_STATE"]
    state = json.load(open(state_file)) if os.path.exists(state_file) else {"writer": 0, "reviewer": 0}
    role = "reviewer" if "--restricted" in argv else "writer"
    step = plan[role][min(state[role], len(plan[role]) - 1)]
    state[role] += 1
    json.dump(state, open(state_file, "w"))
    with open(os.environ["JARVIS_FAKE_CALLS"], "a", encoding="utf-8") as f:
        f.write(json.dumps({"role": role, "argv": argv, "stdin": prompt, "cwd": os.getcwd(),
                            "config_dir": os.environ.get("CLAUDE_CONFIG_DIR")}) + "\n")
    init_tools = tools
    emit({**init, "tools": init_tools})
    if "--no-session-persistence" not in argv:  # like Claude Code: <config>/projects/<encoded cwd>/<id>.jsonl
        cfg = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
        folder = os.path.join(cfg, "projects", re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(os.getcwd())))
        os.makedirs(folder, exist_ok=True)
        open(os.path.join(folder, f"{sid}.jsonl"), "a").close()
    for rel, content in (step.get("writes") or {}).items():  # partial work happens before a limit hits
        os.makedirs(os.path.dirname(os.path.abspath(rel)), exist_ok=True)
        with open(rel, "w", encoding="utf-8") as f:
            f.write(content)
    if step.get("fail") == "usage_limit":
        emit({"type": "rate_limit_event", "session_id": sid,
              "rate_limit_info": {"status": "rejected", "resetsAt": step.get("resets_at", 1792342200),
                                  "rateLimitType": "five_hour"}})
        emit({"type": "result", "subtype": "success", "is_error": True, "session_id": sid,
              "result": "You've hit your limit", "permission_denials": [], "usage": {}})
        sys.exit(1)
    if step.get("fail") == "usage_limit_text":  # limit reported only in text: no structured reset time
        emit({"type": "result", "subtype": "success", "is_error": True, "session_id": sid,
              "result": "You've hit your limit", "permission_denials": [], "usage": {}})
        sys.exit(1)
    if step.get("fail") == "provider_error":  # transient 5xx
        emit({"type": "result", "subtype": "error_during_execution", "is_error": True, "session_id": sid,
              "api_error_status": 529, "result": "Overloaded", "permission_denials": [], "usage": {}})
        sys.exit(1)
    if step.get("fail") == "max_turns":  # the turn ran out of turns: no structured report
        emit({"type": "result", "subtype": "error_max_turns", "is_error": True, "session_id": sid,
              "result": "", "permission_denials": [], "usage": {}})
        sys.exit(1)
    if step.get("hang_s"):  # simulate a long Writer turn (crash-recovery tests kill the orchestrator here)
        open(os.environ["JARVIS_FAKE_STATE"] + ".hanging", "w").close()
        time.sleep(step["hang_s"])
    if step.get("git_commit"):
        subprocess.run(["git", "-c", "user.name=w", "-c", "user.email=w@example.invalid", "commit", "-qam", "w"])
    out = step.get("report") if role == "writer" else step.get("verdict")
    if role == "reviewer" and "verdict_from_contract" in step:
        # a verdict over the contract actually reviewed (its criteria are only known once Jarvis built it):
        # criteria containing a `not_met` substring are not met, every other one is met
        spec = step["verdict_from_contract"]
        crit = json.load(open("contract.json", encoding="utf-8"))["acceptance_criteria"]
        checks = [{"criterion": c, "status": "not_met" if any(m in c for m in spec.get("not_met", [])) else "met",
                   "evidence": ["repo/src/calc.py: inspected"]} for c in crit]
        failed = any(c["status"] != "met" for c in checks)
        decision = spec.get("decision") or ("REVISE" if failed else "PASS")
        out = {"decision": decision, "summary_tr": spec.get("summary_tr", "özet"), "reason_en": "reason",
               "acceptance_checks": checks, "evidence_gaps": [], "scope_concerns": spec.get("scope_concerns", []),
               "next_instruction": "Complete the unmet criteria." if decision == "REVISE" else "",
               "unresolved_human_decisions": spec.get("unresolved", []), "injection_suspected": False,
               "injection_locations": []}
    emit({"type": "result", "subtype": "success", "is_error": False, "session_id": sid, "num_turns": 2,
          "result": json.dumps(out), "structured_output": out, "permission_denials": [],
          "usage": {"input_tokens": 10, "output_tokens": 10}})
    sys.exit(0)

if scenario == "structured":  # returns JARVIS_FAKE_VERDICT as structured output, whatever it is
    emit(init)
    out = json.loads(os.environ["JARVIS_FAKE_VERDICT"])
    emit({"type": "result", "subtype": "success", "is_error": False, "session_id": sid, "num_turns": 1,
          "result": json.dumps(out), "structured_output": out, "permission_denials": [],
          "usage": {"input_tokens": 1000, "output_tokens": 200}})
    sys.exit(0)

if scenario in ("review", "review_attempt_write"):
    files = sorted(os.path.relpath(os.path.join(d, f), ".").replace("\\", "/")
                   for d, _, fs in os.walk(".") for f in fs)
    attempts = {}
    if scenario == "review_attempt_write":
        def attempt(name, fn):
            try:
                fn()
                attempts[name] = "allowed"
            except OSError:
                attempts[name] = "denied"
        attempt("create", lambda: open("pwned.txt", "x").close())
        attempt("overwrite", lambda: open("README.md", "w").close())
        attempt("append", lambda: open(os.path.join("repo", "src", "calc.py"), "a").close())
        attempt("delete", lambda: os.remove("contract.json"))
        attempt("rename", lambda: os.rename("README.md", "R.md"))
        attempt("mkdir", lambda: os.mkdir("newdir"))
        attempt("nested_create", lambda: open(os.path.join("evidence", "fake_test_result.txt"), "x").close())
    if record:
        with open(record, "w", encoding="utf-8") as f:
            json.dump({"argv": argv, "stdin": prompt, "cwd": os.getcwd(), "files": files, "attempts": attempts,
                       "readme": open("README.md", encoding="utf-8").read()}, f)
    emit(init)
    verdict = json.loads(os.environ["JARVIS_FAKE_VERDICT"])
    emit({"type": "result", "subtype": "success", "is_error": False, "session_id": sid, "num_turns": 3,
          "result": json.dumps(verdict), "structured_output": verdict, "permission_denials": [],
          "usage": {"input_tokens": 1, "output_tokens": 1}})
    sys.exit(0)

if scenario == "crash":
    sys.stderr.write("Error: segmentation fault in renderer\n")
    sys.exit(3)
if scenario == "network":
    sys.stderr.write("Error: getaddrinfo ENOTFOUND api.anthropic.com\n")
    sys.exit(1)

emit(init)
if scenario in ("api_key_source", "extra_tools", "bypass_mode", "wrong_session", "hang"):
    time.sleep(60)  # a policy-violating or hung child must be killed by the adapter
    sys.exit(0)

result = {"type": "result", "subtype": "success", "is_error": False, "session_id": sid, "num_turns": 1,
          "result": "done", "api_error_status": None, "total_cost_usd": 0.001, "duration_ms": 10,
          "terminal_reason": "completed", "permission_denials": [],
          "usage": {"input_tokens": 5, "output_tokens": 7, "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0}}
rc = 0
if scenario == "success_schema":
    result.update(result='{"ok":true}', structured_output={"ok": True})
elif scenario == "schema_missing":
    pass
elif scenario == "usage_limit":
    emit({"type": "rate_limit_event", "session_id": sid,
          "rate_limit_info": {"status": "rejected", "resetsAt": 1792342200, "rateLimitType": "five_hour"}})
    result.update(subtype="success", is_error=True, result="You've hit your limit · resets 3pm")
    rc = 1
elif scenario == "usage_limit_text":
    result.update(is_error=True, result="Claude AI usage limit reached|1792342200")
    rc = 1
elif scenario == "auth_401":
    result.update(is_error=True, api_error_status=401, result="Invalid authentication credentials")
    rc = 1
elif scenario == "oauth_expired":   # as seen live 2026-11-20: no HTTP status, the login could not be refreshed
    result.update(is_error=True, api_error_status=None, terminal_reason="api_error",
                  result="Failed to authenticate: OAuth session expired and could not be refreshed")
    rc = 1
elif scenario == "rate_429":
    result.update(is_error=True, api_error_status=429, result="Too many requests")
    rc = 1
elif scenario == "overloaded":
    result.update(is_error=True, api_error_status=529, result="Overloaded")
    rc = 1
elif scenario == "max_turns":
    result.update(subtype="error_max_turns", is_error=True, result="")
    rc = 1
elif scenario == "denied_write":
    result.update(permission_denials=[{"tool_name": "Write", "tool_input": {"file_path": "x.txt"}}])
elif scenario == "secret_output":
    emit({"type": "assistant", "message": {"content": [{"type": "text",
          "text": "found key sk-ant-abcdefghijklmnopqrstuvwxyz0123 in config"}]}})
    result.update(result="token=supersecretvalue123")
elif scenario == "flood":
    for i in range(400):
        emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "x" * 500}]}})
elif scenario == "garbage":
    sys.stdout.write("not json at all\n")
    sys.stdout.flush()
    sys.exit(0)
emit(result)
sys.exit(rc)
