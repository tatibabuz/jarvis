"""Claude Code CLI adapter (Phase B): one bounded `claude -p` subprocess per call.

Enforced in code, not in prompts:
- the child runs under an explicit profile: CLAUDE_CONFIG_DIR is set to the profile's
  directory, or removed for the Claude Code default profile; a missing profile directory
  is refused before Claude is started (Claude would silently create it);
- no API-key or provider routing is inherited: every ANTHROPIC_*, OPENAI_* and CLAUDE*
  variable of the parent is dropped (this also detaches the child from a parent Claude
  Code session's messaging socket);
- subscription auth only: `claude auth status` must report claude.ai / firstParty, and the
  run is aborted if the init event reports any apiKeySource other than "none";
- tools are explicit: `--tools` is always passed, MCP servers are excluded with
  `--strict-mcp-config`, and the run is aborted if the init event exposes any tool that
  was not requested, or a bypass/auto permission mode (e.g. from a settings file);
- nothing ever waits on a permission prompt (`--permission-prompts none`);
- wall-clock timeout kills the whole process tree;
- evidence (request, redacted event stream capped in size, stderr tail, result) is
  written under state/runs/<run_id>/ and the run row in SQLite is written before the
  process starts, so a crash leaves a visible interrupted run;
- failures are classified; usage limits are read from the structured rate_limit_event
  and their reset time is only recorded when Claude Code reports one.

The prompt is passed on stdin, never on the command line.
"""
from __future__ import annotations
import hashlib
import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Literal, Optional

from pydantic import BaseModel, Field, field_validator

from .audit import log_event
from .config import CONFIG_DIR, RUNS_DIR
from .db import transaction
from .guards import GuardViolation, assert_outside_registered_repos
from .procs import NO_WINDOW
from .redact import redact

PROFILES_FILE = CONFIG_DIR / "claude_profiles.json"
PINS_FILE = CONFIG_DIR / "claude_profiles.local.json"   # git-ignored
DEFAULT_CONFIG_DIR = Path.home() / ".claude"

_DROP_PREFIXES = ("ANTHROPIC_", "OPENAI_", "CLAUDE")
STRUCTURED_OUTPUT_TOOL = "StructuredOutput"
FORBIDDEN_PERMISSION_MODES = {"bypassPermissions", "auto"}
PermissionMode = Literal["manual", "acceptEdits", "plan", "dontAsk"]


class FailureClass(str, Enum):
    CLI_NOT_FOUND    = "CLI_NOT_FOUND"
    AUTH_FAILURE     = "AUTH_FAILURE"      # not logged in, expired OAuth, missing profile dir
    WRONG_IDENTITY   = "WRONG_IDENTITY"    # logged in, but not the account pinned for this profile
    POLICY_VIOLATION = "POLICY_VIOLATION"  # API-key billing, unrequested tools, bypass permission mode
    USAGE_LIMIT      = "USAGE_LIMIT"       # subscription 5-hour / weekly limit reached
    RATE_LIMITED     = "RATE_LIMITED"      # transient 429
    PROVIDER_ERROR   = "PROVIDER_ERROR"    # 5xx / overloaded
    NETWORK          = "NETWORK"
    TIMEOUT          = "TIMEOUT"
    MAX_TURNS        = "MAX_TURNS"
    INVALID_OUTPUT   = "INVALID_OUTPUT"    # no result event, or required structured output missing
    CLI_ERROR        = "CLI_ERROR"         # crash / unexplained non-zero exit


# Recoverable = the task is blocked, not failed: preserve work, alert, retry only under a bounded policy.
RECOVERABLE = {FailureClass.USAGE_LIMIT, FailureClass.RATE_LIMITED, FailureClass.PROVIDER_ERROR,
               FailureClass.NETWORK, FailureClass.TIMEOUT}


class ClaudeCliError(RuntimeError):
    def __init__(self, failure: FailureClass, detail: str):
        super().__init__(f"{failure.value}: {detail}")
        self.failure = failure
        self.detail = detail


# ---------------------------------------------------------------- profiles

class ClaudeProfile(BaseModel):
    """A locally authenticated Claude Code configuration. Jarvis stores only its name and
    directory; credentials stay inside that directory and are never read by Jarvis."""
    name: str
    config_dir: Optional[Path] = None           # None = Claude Code default (CLAUDE_CONFIG_DIR unset)
    expected_account_sha256: Optional[str] = None  # sha256 of the lower-cased account email, optional pin
    label: Optional[str] = None                  # the owner's name for the account ("A" -> "A hesabı"); default name

    @field_validator("name")
    @classmethod
    def _name_format(cls, v: str) -> str:
        if not v.replace("-", "").isalnum() or v.lower() != v:
            raise ValueError("profile name must be lowercase letters, digits and dashes")
        return v

    @property
    def effective_config_dir(self) -> Path:
        return Path(os.path.expandvars(os.path.expanduser(str(self.config_dir)))) if self.config_dir \
            else DEFAULT_CONFIG_DIR


def load_profiles(path: Path = PROFILES_FILE, pins_path: Optional[Path] = None) -> dict[str, ClaudeProfile]:
    """Profiles from the tracked registry, with account pins merged from the git-ignored local file."""
    if not path.exists():
        raise FileNotFoundError(f"Claude profil dosyası bulunamadı: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    profiles = {p.name: p for p in (ClaudeProfile.model_validate(x) for x in data["profiles"])}
    for name, pin in load_pins(pins_path or path.with_name(PINS_FILE.name)).items():
        if name in profiles:
            profiles[name] = profiles[name].model_copy(update={"expected_account_sha256": pin})
    return profiles


def load_pins(path: Path = None) -> dict[str, str]:
    path = path or PINS_FILE
    if not path.exists():
        return {}
    return dict(json.loads(path.read_text(encoding="utf-8")).get("pins", {}))


def save_pin(profile_name: str, fingerprint: str, path: Path = None) -> None:
    if not re.fullmatch(r"[0-9a-f]{64}", fingerprint or ""):
        raise ValueError("fingerprint must be a sha256 hex digest")
    path = path or PINS_FILE
    pins = load_pins(path)
    pins[profile_name] = fingerprint
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"_comment": "Local only (git-ignored). sha256 of each profile's account email.",
                               "pins": pins}, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def ensure_profile_ready(profile: ClaudeProfile, command: Optional[list[str]] = None,
                         runner: Callable[..., Any] = subprocess.run) -> "AuthStatus":
    """Auth gate used before every Writer/Reviewer run; raises instead of returning a failed status."""
    st = check_auth(profile, command=command, runner=runner)
    if not st.ok:
        raise ClaudeCliError(st.failure, f"profile {profile.name}: {st.detail}")
    return st


def account_fingerprint(email: Optional[str]) -> Optional[str]:
    return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest() if email else None


def scrubbed_env(base: Optional[dict[str, str]] = None) -> dict[str, str]:
    """Parent environment without any model-provider keys or parent Claude Code session variables."""
    return {k: v for k, v in (os.environ if base is None else base).items()
            if not k.upper().startswith(_DROP_PREFIXES)}


def child_env(profile: ClaudeProfile, base: Optional[dict[str, str]] = None) -> dict[str, str]:
    env = scrubbed_env(base)
    if profile.config_dir:
        env["CLAUDE_CONFIG_DIR"] = str(profile.effective_config_dir)
    return env


def run_env(req: "RunRequest") -> dict[str, str]:
    """Child env for a run. git commands started inside the session cannot climb above the working
    directory. (Claude Code's own repository detection is handled separately: no-write sessions run
    in SANDBOX_DIR, outside every repository; see guards.assert_no_git_ancestor.)"""
    env = child_env(req.profile)
    env["GIT_CEILING_DIRECTORIES"] = str(Path(req.cwd).resolve().parent)
    return env


def resolve_claude_command(which: Callable[[str], Optional[str]] = shutil.which) -> list[str]:
    """Return the argv prefix that starts Claude Code. npm installs a .cmd shim on Windows;
    the real executable is called directly so arguments are not re-parsed by cmd.exe."""
    found = which("claude")
    if not found:
        raise ClaudeCliError(FailureClass.CLI_NOT_FOUND, "claude not on PATH")
    p = Path(found)
    if p.suffix.lower() == ".exe":
        return [str(p)]
    native = p.parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
    if native.is_file():
        return [str(native)]
    if os.name != "nt":
        return [str(p)]
    raise ClaudeCliError(FailureClass.CLI_NOT_FOUND, f"no native claude.exe next to {p}")


# ---------------------------------------------------------------- auth status

@dataclass
class AuthStatus:
    profile: str
    ok: bool
    failure: Optional[FailureClass]
    detail: str
    logged_in: bool = False
    auth_method: Optional[str] = None
    api_provider: Optional[str] = None
    subscription_type: Optional[str] = None
    config_directory: Optional[str] = None
    account_fingerprint: Optional[str] = None   # never the email itself


def _same_dir(a: str | Path, b: str | Path) -> bool:
    return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))


def check_auth(profile: ClaudeProfile, command: Optional[list[str]] = None,
               runner: Callable[..., Any] = subprocess.run, timeout_s: int = 60) -> AuthStatus:
    def fail(failure: FailureClass, detail: str, **kw: Any) -> AuthStatus:
        return AuthStatus(profile.name, False, failure, detail, **kw)

    if profile.config_dir and not profile.effective_config_dir.is_dir():
        return fail(FailureClass.AUTH_FAILURE, f"profile directory does not exist: {profile.effective_config_dir}")
    try:
        cmd = command or resolve_claude_command()
    except ClaudeCliError as e:
        return fail(e.failure, e.detail)
    try:
        proc = runner(cmd + ["auth", "status", "--json"], capture_output=True, text=True, encoding="utf-8",
                      errors="replace", timeout=timeout_s, env=child_env(profile), stdin=subprocess.DEVNULL,
                      creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        return fail(FailureClass.TIMEOUT, "claude auth status timed out")
    except FileNotFoundError:
        return fail(FailureClass.CLI_NOT_FOUND, "claude executable not found")
    try:
        d = json.loads(proc.stdout)
    except (json.JSONDecodeError, TypeError):
        return fail(FailureClass.INVALID_OUTPUT, f"auth status not JSON (exit {proc.returncode})")

    info = dict(logged_in=bool(d.get("loggedIn")), auth_method=d.get("authMethod"),
                api_provider=d.get("apiProvider"), subscription_type=d.get("subscriptionType"),
                config_directory=d.get("configDirectory"), account_fingerprint=account_fingerprint(d.get("email")))
    if not info["logged_in"]:
        return fail(FailureClass.AUTH_FAILURE, "not logged in", **info)
    if info["auth_method"] != "claude.ai" or info["api_provider"] != "firstParty":
        return fail(FailureClass.POLICY_VIOLATION,
                    f"not subscription auth (authMethod={info['auth_method']}, apiProvider={info['api_provider']})",
                    **info)
    if not info["config_directory"] or not _same_dir(info["config_directory"], profile.effective_config_dir):
        return fail(FailureClass.WRONG_IDENTITY,
                    f"Claude used config directory {info['config_directory']}, expected {profile.effective_config_dir}",
                    **info)
    if profile.expected_account_sha256 and info["account_fingerprint"] != profile.expected_account_sha256:
        return fail(FailureClass.WRONG_IDENTITY, "logged-in account does not match the profile pin", **info)
    return AuthStatus(profile.name, True, None, "ok", **info)


# ---------------------------------------------------------------- run

class RunRequest(BaseModel):
    project_id: str
    role: Literal["writer", "reviewer", "probe"]
    profile: ClaudeProfile
    cwd: Path
    prompt: str
    tools: list[str]                          # exact built-in tool set; [] = no tools
    allowed_tools: list[str] = Field(default_factory=list)     # pre-approved permission rules
    disallowed_tools: list[str] = Field(default_factory=list)
    permission_mode: Optional[PermissionMode] = None
    model: Optional[str] = None
    json_schema: Optional[dict[str, Any]] = None
    append_system_prompt: Optional[str] = None
    timeout_s: int = Field(default=900, ge=5, le=4 * 3600)
    persist_session: bool = True
    resume_session_id: Optional[str] = None   # same-profile continuation; forked under a new Jarvis-assigned id
    restricted: bool = False   # --restricted: no code-running tools, settings files ignored, file tools confined to cwd
    # --setting-sources: e.g. "user" = never load the repository's own settings, hooks or CLAUDE.md (Phase C5)
    setting_sources: Optional[str] = None
    max_event_bytes: int = 2_000_000
    stderr_tail_bytes: int = 8_000


@dataclass
class RunOutcome:
    run_id: str
    session_id: str
    ok: bool
    failure: Optional[FailureClass]
    recoverable: bool
    detail: str
    exit_code: Optional[int]
    result_text: Optional[str]
    structured_output: Any
    num_turns: Optional[int]
    usage: dict[str, Any]
    rate_limit: Optional[dict[str, Any]]
    permission_denials: list[Any]
    init_tools: Optional[list[str]]
    evidence_dir: Path
    duration_s: float
    events_truncated: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


def build_argv(command: list[str], req: RunRequest, session_id: str) -> list[str]:
    argv = command + ["-p", "--output-format", "stream-json", "--verbose",
                      "--session-id", session_id,
                      *(["--resume", req.resume_session_id, "--fork-session"] if req.resume_session_id else []),
                      "--tools", ",".join(req.tools),
                      "--strict-mcp-config",
                      "--permission-prompts", "none"]
    if req.allowed_tools:
        argv += ["--allowed-tools", ",".join(req.allowed_tools)]
    if req.disallowed_tools:
        argv += ["--disallowed-tools", ",".join(req.disallowed_tools)]
    if req.permission_mode:
        argv += ["--permission-mode", req.permission_mode]
    if req.model:
        argv += ["--model", req.model]
    if req.json_schema is not None:
        argv += ["--json-schema", json.dumps(req.json_schema, separators=(",", ":"))]
    if req.append_system_prompt:
        argv += ["--append-system-prompt", req.append_system_prompt]
    if not req.persist_session:
        argv.append("--no-session-persistence")
    if req.restricted:
        argv.append("--restricted")
    if req.setting_sources:
        argv += ["--setting-sources", req.setting_sources]
    return argv


def kill_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=30,
                       creationflags=NO_WINDOW)
    else:  # pragma: no cover - Jarvis targets Windows
        try:
            os.killpg(pid, 9)
        except OSError:
            pass


_USAGE_LIMIT = re.compile(r"(?i)(usage limit|limit reached|weekly limit|5-hour limit|out of (extra )?usage|"
                          r"hit your limit)")
_AUTH = re.compile(r"(?i)(not logged in|/login|invalid api key|oauth (token|session) (has )?expired|"
                   r"failed to authenticate|authentication_error|authentication_failed|"
                   r"unauthori[sz]ed|\b401\b)")
_RATE = re.compile(r"(?i)(rate.?limit|too many requests|\b429\b)")
_PROVIDER = re.compile(r"(?i)(overloaded|internal server error|api_error|\b5(00|02|03|29)\b)")
_NETWORK = re.compile(r"(?i)(ENOTFOUND|ECONNREFUSED|ECONNRESET|ETIMEDOUT|EAI_AGAIN|getaddrinfo|fetch failed|"
                      r"network error|unable to connect)")


def classify(exit_code: Optional[int], result: Optional[dict], rate_limit: Optional[dict],
             stderr_tail: str, timed_out: bool, require_structured: bool) -> tuple[Optional[FailureClass], str]:
    if timed_out:
        return FailureClass.TIMEOUT, "wall-clock timeout; process tree killed"
    if rate_limit and rate_limit.get("status") == "rejected":
        return FailureClass.USAGE_LIMIT, f"rate_limit_event rejected ({rate_limit.get('rateLimitType')})"
    if result and not result.get("is_error") and result.get("subtype") == "success" and exit_code == 0:
        if require_structured and result.get("structured_output") is None:
            return FailureClass.INVALID_OUTPUT, "structured output required but missing"
        return None, "ok"
    if result and result.get("subtype") == "error_max_turns":
        return FailureClass.MAX_TURNS, "maximum turns reached"

    status = (result or {}).get("api_error_status")
    text = " ".join(filter(None, [str((result or {}).get("result") or ""),
                                  " ".join(map(str, (result or {}).get("errors") or [])), stderr_tail]))
    if _USAGE_LIMIT.search(text):
        return FailureClass.USAGE_LIMIT, "usage limit reported"
    if status in (401, 403) or _AUTH.search(text):
        return FailureClass.AUTH_FAILURE, f"authentication failure (api_error_status={status})"
    if status == 429 or _RATE.search(text):
        return FailureClass.RATE_LIMITED, f"rate limited (api_error_status={status})"
    if (isinstance(status, int) and status >= 500) or _PROVIDER.search(text):
        return FailureClass.PROVIDER_ERROR, f"provider error (api_error_status={status})"
    if _NETWORK.search(text):
        return FailureClass.NETWORK, "network failure"
    if result is None:
        if exit_code == 0:
            return FailureClass.INVALID_OUTPUT, "process exited without a result event"
        return FailureClass.CLI_ERROR, f"process exited {exit_code} without a result event"
    return FailureClass.CLI_ERROR, f"result subtype={result.get('subtype')} is_error={result.get('is_error')} exit={exit_code}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_json(path: Path, obj: Any) -> None:
    path.write_text(redact(json.dumps(obj, ensure_ascii=False, indent=2, default=str)), encoding="utf-8")


def _pump(stream, q: "queue.Queue[Optional[str]]") -> None:
    try:
        for line in stream:
            q.put(line)
    finally:
        q.put(None)


def _drain_tail(stream, tail: deque, limit: int) -> None:
    size = 0
    for chunk in iter(lambda: stream.read(1024), ""):
        tail.append(chunk)
        size += len(chunk)
        while size > limit and len(tail) > 1:
            size -= len(tail.popleft())


def run(conn: sqlite3.Connection, req: RunRequest, *, command: Optional[list[str]] = None,
        registered_repos: Optional[list[Path]] = None, runs_dir: Path = RUNS_DIR,
        killer: Callable[[int], None] = kill_tree) -> RunOutcome:
    """Run one bounded `claude -p` turn. Raises GuardViolation before starting anything if the
    working directory is a registered target repository or does not exist."""
    if registered_repos is None:
        from .config import list_project_ids, load_project_config
        registered_repos = [load_project_config(pid).repo_path for pid in list_project_ids()]
    if not req.cwd.is_dir():
        raise GuardViolation(f"working directory does not exist: {req.cwd}")
    assert_outside_registered_repos(req.cwd, registered_repos)
    if req.profile.config_dir and not req.profile.effective_config_dir.is_dir():
        raise GuardViolation(f"Claude profile directory does not exist: {req.profile.effective_config_dir}")
    if req.resume_session_id:
        assert_resumable(conn, req)
    cmd = command or resolve_claude_command()

    run_id = uuid.uuid4().hex
    session_id = str(uuid.uuid4())
    evidence = runs_dir / run_id
    evidence.mkdir(parents=True, exist_ok=False)
    argv = build_argv(cmd, req, session_id)
    prompt_sha = hashlib.sha256(req.prompt.encode("utf-8")).hexdigest()
    (evidence / "prompt.txt").write_text(redact(req.prompt), encoding="utf-8")
    _write_json(evidence / "request.json", {
        "run_id": run_id, "session_id": session_id, "project": req.project_id, "role": req.role,
        "profile": req.profile.name, "config_dir": str(req.profile.effective_config_dir), "cwd": str(req.cwd),
        "argv": argv, "prompt_sha256": prompt_sha, "timeout_s": req.timeout_s, "started_at": _now(),
    })

    with transaction(conn):
        conn.execute(
            "INSERT INTO claude_runs(run_id, project, role, profile, cwd, session_id, prompt_sha256, evidence_dir, "
            "status, started_at, owner_pid) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'STARTING', ?, ?)",
            (run_id, req.project_id, req.role, req.profile.name, str(req.cwd), session_id, prompt_sha,
             str(evidence), _now(), os.getpid()),
        )

    started = time.monotonic()
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | NO_WINDOW if os.name == "nt" else 0
    try:
        proc = subprocess.Popen(argv, cwd=req.cwd, env=run_env(req), stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                errors="replace", creationflags=flags,
                                start_new_session=(os.name != "nt"))
    except FileNotFoundError:
        return _finish(conn, req, run_id, session_id, evidence, started, None, None, None, None, [], False,
                       (FailureClass.CLI_NOT_FOUND, "claude executable not found"), "", False)

    with transaction(conn):
        conn.execute("UPDATE claude_runs SET status = 'RUNNING', pid = ? WHERE run_id = ?", (proc.pid, run_id))

    q: "queue.Queue[Optional[str]]" = queue.Queue()
    tail: deque = deque()
    out_thread = threading.Thread(target=_pump, args=(proc.stdout, q), daemon=True)
    out_thread.start()
    err_thread = threading.Thread(target=_drain_tail, args=(proc.stderr, tail, req.stderr_tail_bytes), daemon=True)
    err_thread.start()
    try:
        proc.stdin.write(req.prompt)
        proc.stdin.close()
    except OSError:
        pass  # process died early; classified from its exit below

    result: Optional[dict] = None
    rate_limit: Optional[dict] = None
    init_tools: Optional[list[str]] = None
    denials: list[Any] = []
    abort: Optional[tuple[FailureClass, str]] = None
    timed_out = truncated = False
    written = 0
    deadline = started + req.timeout_s
    with (evidence / "events.jsonl").open("w", encoding="utf-8") as ev:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                line = q.get(timeout=min(remaining, 1.0))
            except queue.Empty:
                continue
            if line is None:
                break
            safe = redact(line.rstrip("\r\n"))
            if written + len(safe) + 1 <= req.max_event_bytes:
                ev.write(safe + "\n")
                written += len(safe) + 1
            else:
                truncated = True
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(d, dict):
                continue
            t = d.get("type")
            if t == "system" and d.get("subtype") == "init":
                init_tools = list(d.get("tools") or [])
                abort = _check_init(d, req, session_id)
                if abort:
                    break
            elif t == "rate_limit_event":
                rate_limit = d.get("rate_limit_info") or {}
            elif t == "result":
                result = d
                denials = list(d.get("permission_denials") or [])

    if timed_out or abort:
        killer(proc.pid)
    try:
        exit_code = proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        killer(proc.pid)
        exit_code = proc.wait(timeout=30)
    out_thread.join(timeout=5)
    err_thread.join(timeout=5)
    for stream in (proc.stdout, proc.stderr):
        stream.close()
    stderr_tail = redact("".join(tail))

    verdict = abort or classify(exit_code, result, rate_limit, stderr_tail, timed_out, req.json_schema is not None)
    return _finish(conn, req, run_id, session_id, evidence, started, exit_code, result, rate_limit, init_tools,
                   denials, truncated, verdict, stderr_tail, timed_out)


def session_file(profile: ClaudeProfile, cwd: Path, session_id: str) -> Path:
    from .claude_sessions import encode_project_dir
    return profile.effective_config_dir / "projects" / encode_project_dir(cwd) / f"{session_id}.jsonl"


def assert_resumable(conn: sqlite3.Connection, req: RunRequest) -> None:
    """A conversation is only continued under the profile that created it, in the same project and
    working directory, after its run finished, and only if Jarvis started it with persistence on.
    Another profile never inherits a session id: cross-profile continuation goes through a
    continuation package (fresh session), not --resume."""
    sid = req.resume_session_id
    row = conn.execute("SELECT * FROM claude_runs WHERE session_id = ?", (sid,)).fetchone()
    if row is None:
        raise GuardViolation(f"resume rejected: session {sid} was not started by Jarvis")
    if row["profile"] != req.profile.name:
        raise GuardViolation(f"resume rejected: session {sid} belongs to profile '{row['profile']}', "
                             f"not '{req.profile.name}' (cross-profile resume is never allowed)")
    if row["project"] != req.project_id or os.path.normcase(row["cwd"]) != os.path.normcase(str(req.cwd)):
        raise GuardViolation(f"resume rejected: session {sid} belongs to another project or workspace")
    if row["status"] not in ("SUCCEEDED", "FAILED"):
        raise GuardViolation(f"resume rejected: session {sid} run is still {row['status']}")
    request = json.loads((Path(row["evidence_dir"]) / "request.json").read_text(encoding="utf-8"))
    if "--no-session-persistence" in request.get("argv", []):
        raise GuardViolation(f"resume rejected: session {sid} was not persisted")
    if not session_file(req.profile, req.cwd, sid).is_file():
        raise GuardViolation(f"resume rejected: no session file for {sid} under profile '{req.profile.name}'")


def _check_init(d: dict, req: RunRequest, session_id: str) -> Optional[tuple[FailureClass, str]]:
    if d.get("apiKeySource") not in (None, "none"):
        return FailureClass.POLICY_VIOLATION, f"API-key auth in use (apiKeySource={d.get('apiKeySource')})"
    if d.get("permissionMode") in FORBIDDEN_PERMISSION_MODES:
        return FailureClass.POLICY_VIOLATION, f"forbidden permission mode {d.get('permissionMode')}"
    extra = set(d.get("tools") or []) - set(req.tools) - {STRUCTURED_OUTPUT_TOOL}
    if extra:
        return FailureClass.POLICY_VIOLATION, f"unrequested tools exposed: {sorted(extra)[:10]}"
    if d.get("session_id") and d["session_id"] != session_id:
        return FailureClass.POLICY_VIOLATION, "session id differs from the one Jarvis assigned"
    return None


def _record_profile_status(conn: sqlite3.Connection, profile: str, failure: Optional[FailureClass],
                           rate_limit: Optional[dict], run_id: str) -> None:
    """Inside the caller's transaction. Only structured signals: a rejected rate_limit_event (with its
    resetsAt) marks the profile LIMITED; a successful run marks it OK. Nothing is estimated."""
    if failure == FailureClass.USAGE_LIMIT and rate_limit and rate_limit.get("status") == "rejected":
        resets = rate_limit.get("resetsAt")
        state = ("LIMITED", datetime.fromtimestamp(int(resets), timezone.utc).isoformat() if resets else None,
                 rate_limit.get("rateLimitType"))
    elif failure is None:
        state = ("OK", None, None)
    else:
        return
    conn.execute("INSERT INTO profile_status(profile, state, resets_at, limit_type, source_run_id, updated_at) "
                 "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(profile) DO UPDATE SET state = excluded.state, "
                 "resets_at = excluded.resets_at, limit_type = excluded.limit_type, "
                 "source_run_id = excluded.source_run_id, updated_at = excluded.updated_at",
                 (profile, *state, run_id, _now()))


@dataclass
class ProfileAvailability:
    profile: str
    available: bool
    state: str              # OK | LIMITED | UNKNOWN (no structured signal recorded yet)
    resets_at: Optional[str]
    limit_type: Optional[str]
    source_run_id: Optional[str]
    next_check: Optional[str] = None   # LIMITED: when it may be used again (reported reset, or the next probe)


# A limit Claude Code reported WITHOUT a reset time is not guessed: the profile is tried again once per hour while
# work waits for it. A rejected request costs no usage (measured: 0 tokens, ~1 s); success marks the profile OK.
PROBE_AFTER_S = 3600


def profile_availability(conn: sqlite3.Connection, profile: str,
                         now: Optional[datetime] = None) -> ProfileAvailability:
    """From recorded structured signals only. A LIMITED profile whose reset time has passed is
    available again (Claude Code reported the reset time); UNKNOWN means no signal, not a guess.
    A limit without a reported reset time blocks the profile for PROBE_AFTER_S after it was recorded;
    then one run may probe it (a still-rejected run records the limit again)."""
    now = now or datetime.now(timezone.utc)
    row = conn.execute("SELECT * FROM profile_status WHERE profile = ?", (profile,)).fetchone()
    if row is None:
        return ProfileAvailability(profile, True, "UNKNOWN", None, None, None)
    if row["resets_at"]:
        until: Optional[datetime] = datetime.fromisoformat(row["resets_at"])
    else:
        try:
            until = datetime.fromisoformat(row["updated_at"]) + timedelta(seconds=PROBE_AFTER_S)
        except (TypeError, ValueError):
            until = now + timedelta(seconds=PROBE_AFTER_S)
    limited = row["state"] == "LIMITED" and until > now
    return ProfileAvailability(profile, not limited, row["state"] if limited else "OK", row["resets_at"],
                               row["limit_type"], row["source_run_id"], until.isoformat() if limited else None)


def _finish(conn: sqlite3.Connection, req: RunRequest, run_id: str, session_id: str, evidence: Path,
            started: float, exit_code: Optional[int], result: Optional[dict], rate_limit: Optional[dict],
            init_tools: Optional[list[str]], denials: list[Any], truncated: bool,
            verdict: tuple[Optional[FailureClass], str], stderr_tail: str, timed_out: bool) -> RunOutcome:
    failure, detail = verdict
    recoverable = failure in RECOVERABLE
    if failure == FailureClass.USAGE_LIMIT and rate_limit and rate_limit.get("resetsAt"):
        detail += f"; resetsAt={datetime.fromtimestamp(int(rate_limit['resetsAt']), timezone.utc).isoformat()}"
    usage = {k: (result or {}).get(k) for k in ("total_cost_usd", "duration_ms", "num_turns", "terminal_reason")}
    usage.update({k: ((result or {}).get("usage") or {}).get(k)
                  for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")})
    out = RunOutcome(
        run_id=run_id, session_id=session_id, ok=failure is None, failure=failure, recoverable=recoverable,
        detail=detail, exit_code=exit_code, result_text=(result or {}).get("result"),
        structured_output=(result or {}).get("structured_output"), num_turns=(result or {}).get("num_turns"),
        usage=usage, rate_limit=rate_limit, permission_denials=denials, init_tools=init_tools,
        evidence_dir=evidence, duration_s=round(time.monotonic() - started, 3), events_truncated=truncated,
    )
    (evidence / "stderr_tail.txt").write_text(stderr_tail, encoding="utf-8")
    _write_json(evidence / "result.json", {
        "run_id": run_id, "session_id": session_id, "ok": out.ok,
        "failure": failure.value if failure else None, "recoverable": recoverable, "detail": detail,
        "exit_code": exit_code, "timed_out": timed_out, "num_turns": out.num_turns, "usage": usage,
        "rate_limit": rate_limit, "permission_denials": denials, "init_tools": init_tools,
        "structured_output": out.structured_output, "result_text": out.result_text,
        "events_truncated": truncated, "duration_s": out.duration_s, "finished_at": _now(),
    })
    with transaction(conn):
        conn.execute(
            "UPDATE claude_runs SET status = ?, exit_code = ?, failure_class = ?, recoverable = ?, detail = ?, "
            "finished_at = ? WHERE run_id = ?",
            ("SUCCEEDED" if out.ok else "FAILED", exit_code, failure.value if failure else None, int(recoverable),
             redact(detail), _now(), run_id),
        )
        _record_profile_status(conn, req.profile.name, failure, rate_limit, run_id)
        log_event(conn, "claude_run", req.project_id, {
            "run_id": run_id, "role": req.role, "profile": req.profile.name, "session_id": session_id,
            "ok": out.ok, "failure": failure.value if failure else None, "recoverable": recoverable,
            "detail": detail, "exit_code": exit_code, "duration_s": out.duration_s, "evidence_dir": str(evidence),
        })
    return out
