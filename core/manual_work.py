"""Manual Claude Code work in a registered project (owner requirement): the owner may start development in a
terminal under either Claude profile, leave the computer, and continue through the Telegram conversation —
"ShopFlow'daki çalışma ne durumda?", "bitirdiyse kontrol et", "yarım kaldıysa devral ve devam et".

Observation (read-only: nothing is started, attached, stopped, resumed or written)
- Sessions: for every configured profile, the Claude Code session files whose working directory is the project's
  repository or a folder inside it (<profile>/projects/<encoded cwd>/<uuid>.jsonl, the cwd confirmed from the
  records), minus every session Jarvis ran itself (claude_runs). Structural fields are read: record type,
  timestamp, cwd, branch, whether the last turn ended / waits on a tool / was interrupted / ended on an API error
  (a fixed marker or flag), and the file paths of Claude's edit tools. Files are parsed incrementally (Digest,
  kept in session_index): each look reads only what was appended, so a long session keeps its first prompts.
- Claude Code's live registry (core/live_sessions.py): which process runs which session in which folder, and
  whether it is busy or idle at its prompt, read before the heuristics below.
- Task evidence (owner requirement 2026-10-23: "check my current Claude Code session" must say which step it is on,
  even when Jarvis's acceptance pointer is behind). Read deterministically and kept only as facts, never as text:
  the roadmap-shaped task ids (TASK_ID) in the owner's own prompts and in Claude's replies, with their time
  (compaction summaries, meta records, command wrappers and tool output are not prompts); test-like shell commands
  Claude ran, as a short program label and whether they failed; whether Claude's last reply claims completion,
  remaining work or failures (fixed word lists). No prompt, reply or tool output is stored, forwarded to Claude or
  shown to the owner, so session text can neither instruct Jarvis nor leak; an id counts only if the project's own
  roadmap defines it (current_work).
- Processes: Claude Code processes on this computer (PIDs only, minus Jarvis's own runs). A process cannot be tied
  to a project without reading another process's command line or memory, which Jarvis does not do.
- Repository (git_ro): HEAD, branch, uncommitted changes and which observed session edited each file, commits
  since the registry's last accepted commit (and whether Jarvis made them), protected and instruction files.
  Instruction-file integrity is the Writer gate's own check (core/instructions.py: working tree, git-ignored files
  included, against the owner's approval), so the conversation and the gate report the same files.
- Jarvis-managed work in the same project: ownership, live Claude runs, workspace lock, latest task run.

Activity (a process exit never means "finished"; silence alone never means "stopped")
- ACTIVE: the session file was written within ACTIVE_WINDOW_S (the window in which task_flow refuses to start a
  Writer), or its last turn is unfinished while a Claude Code process runs that already existed when the session
  last wrote (a long tool call writes nothing until it returns, however long that takes). Jarvis then starts
  nothing that could conflict.
- IDLE: the last turn ended (a terminal may still be open). INTERRUPTED: stopped by the owner, ended on an API
  error (e.g. a usage limit), or unfinished while every Claude Code process now running started AFTER the
  session's last write — none of them can be running that turn (process creation time, not elapsed time).
Whether the work is DONE is never derived from any of this: Jarvis's own evidence (tests, scope, protected files)
and the Reviewer's verdict in an approved handoff decide that.

Safe moment for a pre-approved handoff (wait_reasons): no ACTIVE session, no Jarvis work in the project, and the
owner is not at the keyboard (presence, when sampled). core/remote.py also requires the repository to stay
unchanged for a while before it verifies the work and starts.
"""
from __future__ import annotations
import dataclasses
import fnmatch
import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

from .claude_sessions import encode_project_dir, running_claude_pids
from .evidence import git_ro

ACTIVE_WINDOW_S = 900            # = FlowSettings.interactive_window_s
PROC_SLACK_S = 2                 # clock slack between a process's creation time and a file's mtime
LOOKBACK_S = 14 * 24 * 3600
MAX_SESSIONS = 8
TAIL_BYTES = 8 * 1024 * 1024
EDIT_TOOLS = {"Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
INTERRUPT_MARK = "[Request interrupted by user"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
TURN_TR = {"finished": "son turu bitmiş", "tool_running": "bir araç çalışırken", "processing": "yanıt üretirken",
           "interrupted": "kullanıcı tarafından durdurulmuş", "api_error": "bir API hatasıyla (ör. kullanım limiti) bitmiş",
           "unknown": "durumu okunamadı"}
STATE_TR = {"ACTIVE": "ÇALIŞIYOR", "IDLE": "boşta", "INTERRUPTED": "yarım kalmış", "UNKNOWN": "belirsiz"}


@dataclass
class ManualSession:
    profile: str
    session_id: str
    cwd: str
    started_at: Optional[str]
    last_at: str                  # last record timestamp (file time if none)
    age_s: int                    # since the file was last written
    records: int
    last_turn: str                # finished | tool_running | processing | interrupted | api_error | unknown
    edited: list[str]             # repo-relative files edited through Claude's edit tools
    branch: Optional[str] = None
    partial: bool = False         # only the tail of a large file was read
    state: str = "UNKNOWN"        # ACTIVE | IDLE | INTERRUPTED | UNKNOWN
    mtime: float = 0.0            # when the file was last written (epoch)
    # task evidence (facts only; see the module docstring): (timestamp, task-id candidates)
    prompts: list = field(default_factory=list)       # the owner's own prompts, oldest first
    reports: list = field(default_factory=list)       # Claude's replies (text items) naming task ids
    summaries: list = field(default_factory=list)     # Claude Code compaction summaries naming task ids
    tests: list = field(default_factory=list)         # (timestamp, program label, failed) of test-like commands
    claim: Optional[str] = None   # Claude's last reply: "done" | "remaining" | "failing" | None (a claim, not proof)
    last_conv_at: Optional[str] = None   # the last user/assistant record (metadata writes excluded)
    choice_at: Optional[str] = None      # the owner picked one of the alternatives Claude laid out (core/design.py)
    live: Optional[str] = None    # Claude Code's live registry: "busy" | "idle" | "dead" | None (no usable record)
    name: str = ""                # its name in Claude Code ("shopflow-87"), from the live registry

    @property
    def open_turn(self) -> bool:
        return self.last_turn in ("tool_running", "processing")

    @property
    def label(self) -> str:
        return f"{self.profile}:{self.session_id[:8]}"

    @property
    def owner_name(self) -> str:
        """How the owner knows it: its Claude Code name, never the technical id."""
        return f"Claude oturumun ({self.name})" if self.name else "Claude oturumun"


@dataclass
class Observation:
    project: str
    repo: str
    head: str = ""
    branch: str = ""
    sessions: list[ManualSession] = field(default_factory=list)
    live_unlisted: list[str] = field(default_factory=list)   # busy live-registry sessions with no session file yet
    claude_processes: Optional[int] = None        # not Jarvis's; None = not checked (not needed)
    process_starts: list[float] = field(default_factory=list)   # their creation times (epoch)
    changed: list[str] = field(default_factory=list)          # uncommitted, tracked + untracked
    untracked: list[str] = field(default_factory=list)
    origin: dict[str, list[str]] = field(default_factory=dict)   # file -> sessions that edited it
    preexisting: list[str] = field(default_factory=list)     # untracked, older than the sessions, not edited by them
    protected_changed: list[str] = field(default_factory=list)
    instruction_changed: list[str] = field(default_factory=list)
    instruction_review: list[str] = field(default_factory=list)   # the Writer gate's view, git-ignored files included
    commits_since_accepted: list[str] = field(default_factory=list)
    accepted_commit: Optional[str] = None          # the last formally accepted commit they are counted from
    jarvis_commits: list[str] = field(default_factory=list)
    ownership: str = ""
    owner_decides: bool = False          # WAITING_APPROVAL with no approval pending: the owner's request decides
    jarvis_live_runs: list[str] = field(default_factory=list)
    jarvis_lock: Optional[str] = None
    last_task_run: Optional[dict] = None
    error: Optional[str] = None

    @property
    def active(self) -> list[ManualSession]:
        return [s for s in self.sessions if s.state == "ACTIVE"]

    @property
    def jarvis_busy(self) -> bool:
        return self.jarvis_working(offered_ok=False)

    def jarvis_working(self, offered_ok: bool) -> bool:
        """Jarvis's own work in the project. `offered_ok`: HANDOFF_OFFERED is the handoff being waited for."""
        idle = ("HUMAN_ACTIVE", "HANDOFF_READY") + (("HANDOFF_OFFERED",) if offered_ok else ()) + \
            (("WAITING_APPROVAL",) if self.owner_decides else ())
        return bool(self.jarvis_live_runs or self.jarvis_lock) or self.ownership not in idle

    @property
    def work(self) -> list[str]:
        """The uncommitted changes that make up the manual work (pre-existing untracked files excluded)."""
        return [f for f in self.changed if f not in self.preexisting]

    @property
    def unknown_origin(self) -> list[str]:
        return [f for f in self.work if not self.origin.get(f)]

    def busy(self) -> list[str]:
        """Work in progress (a manual session, or Jarvis's own): wait, never interfere."""
        out = []
        for s in self.active:
            out.append(f"manuel Claude oturumu çalışıyor: {s.label} ({_ago(s.age_s)} önce yazdı, "
                       f"{TURN_TR[s.last_turn]})")
        out += [f"manuel Claude oturumu çalışıyor: {label} (yeni açılmış)" for label in self.live_unlisted]
        if self.jarvis_busy:
            out.append(f"Jarvis bu projede bir görev yürütüyor ya da sahipliği bekliyor (sahiplik {self.ownership}"
                       + (f", çalışan: {', '.join(self.jarvis_live_runs)}" if self.jarvis_live_runs else "")
                       + (f", kilit: {self.jarvis_lock}" if self.jarvis_lock else "") + ")")
        if self.active and self.jarvis_busy:
            out.append("hem manuel bir oturum hem Jarvis aynı projede görünüyor: sahiplik belirsiz, ikisine de "
                       "dokunmuyorum — hangisinin sürmesini istediğine sen karar vermelisin")
        return out

    def safety(self) -> list[str]:
        """Changes the owner must look at first; Jarvis takes none of them over."""
        out = []
        if self.protected_changed:
            out.append(f"korunan dosyalar değişmiş: {', '.join(self.protected_changed)} — önce senin bakman gerekir")
        if self.instruction_changed:
            out.append(f"talimat dosyaları değişmiş: {', '.join(self.instruction_changed)} — önce senin bakman gerekir")
        review = [f for f in self.instruction_review if f not in self.instruction_changed]
        if review:
            out.append(f"talimat/yapılandırma dosyaları sahip onayıyla eşleşmiyor: {', '.join(review)} — önce senin "
                       "bakman gerekir")
        if self.error:
            out.append(f"depo okunamadı: {self.error}")
        return out

    def blockers(self) -> list[str]:
        """Why Jarvis must not prepare a handoff now (empty = it may, with the owner's approval)."""
        return self.busy() + self.safety()

    def wait_reasons(self) -> list[tuple[str, str]]:
        """Why a pre-approved handoff may not start yet, as (stable key, Turkish text). Empty = the manual work
        has demonstrably stopped. The owner's keyboard is not a reason (owner requirement 2026-10-23: they hand a
        project over and keep working on something else); only work in THIS project is."""
        out = []
        for s in self.active:
            if s.live == "busy":
                out.append((f"{s.label}:busy", f"{s.label} şu an çalışıyor (Claude Code: meşgul, "
                                               f"{TURN_TR[s.last_turn]}); turu bitince başlarım"))
            elif s.live == "idle":
                out.append((f"{s.label}:prompt", f"{s.label}'in turu bitmemiş ve {_ago(s.age_s)} önce yazdı (Claude "
                                                 "senden bir yanıt ya da izin bekliyor olabilir); yanıtlarsan ya da "
                                                 f"{ACTIVE_WINDOW_S // 60} dk geçerse başlarım"))
            elif s.age_s <= ACTIVE_WINDOW_S:
                out.append((f"{s.label}:recent", f"{s.label} {_ago(s.age_s)} önce yazdı ({TURN_TR[s.last_turn]}); "
                                                  f"son yazmadan {ACTIVE_WINDOW_S // 60} dk geçmeli"))
            else:
                out.append((f"{s.label}:open", f"{s.label}'in turu bitmemiş ({TURN_TR[s.last_turn]}, son yazma "
                                                f"{_ago(s.age_s)} önce) ve o sırada zaten çalışan bir Claude Code süreci "
                                                "hâlâ açık: durduğu kanıtlanamıyor, sessizlik tek başına kanıt değil"))
        out += [(f"{label}:busy", f"{label} şu an çalışıyor (yeni açılmış bir oturum)") for label in self.live_unlisted]
        if self.jarvis_working(offered_ok=True):
            out.append(("jarvis", f"Jarvis bu projede başka bir iş yürütüyor (sahiplik {self.ownership})"))
        return out

    def summary(self) -> dict:
        """For the conversation records (core/chat.py): facts, and what is NOT known."""
        return {
            "repository": {"head": self.head[:12], "branch": self.branch,
                           "uncommitted_count": len(self.work), "unknown_origin_count": len(self.unknown_origin),
                           "uncommitted_changes_first_40": [{"file": f, "edited_by_sessions": self.origin.get(f) or [],
                                                    "origin": "observed session" if self.origin.get(f) else
                                                    "unknown (not edited through Claude's edit tools in an observed "
                                                    "session: by hand, a shell command or another tool)"}
                                                   for f in self.work[:40]],
                           "preexisting_untracked_not_counted": self.preexisting[:20],
                           "commits_since_last_accepted": len(self.commits_since_accepted),
                           "of_which_made_by_jarvis": len(self.jarvis_commits),
                           "protected_files_changed": self.protected_changed,
                           "instruction_files_changed": self.instruction_changed,
                           "instruction_files_needing_owner_review": self.instruction_review},
            "manual_claude_sessions": [{"profile": s.profile, "session": s.session_id[:8], "state": s.state,
                                        "last_activity_utc": s.last_at[:16], "minutes_since_last_write": s.age_s // 60,
                                        "last_turn": s.last_turn, "files_edited": len(s.edited),
                                        "working_dir": s.cwd} for s in self.sessions],
            "claude_processes_on_this_computer": self.claude_processes,
            "jarvis_managed": {"ownership": self.ownership, "live_runs": self.jarvis_live_runs,
                               "workspace_lock": self.jarvis_lock, "last_task_run": self.last_task_run},
            "handoff_possible_now": not self.blockers() and bool(self.work),
            "why_not": self.blockers(),
            "not_known": UNKNOWN_EN,
        }


UNKNOWN_EN = ["whether the manual work is complete: only Jarvis's tests and a Reviewer verdict can establish that",
              "which task the manual session works on beyond `current_work` (roadmap task ids in the owner's prompts "
              "and Claude's replies; nothing else of the text is used)",
              "which Claude Code process belongs to which project (process command lines and memory are not read)",
              "what the session discussed or planned beyond task ids, test outcomes and Claude's completion claim",
              "changes made by hand, shell commands or other editors (only Claude's edit tools are attributed)"]


def _ago(seconds: int) -> str:
    return f"{seconds // 60} dk" if seconds < 2 * 3600 else f"{seconds // 3600} sa"


def _parse_ts(value) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _items(rec: dict) -> list[dict]:
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [i for i in content if isinstance(i, dict)] if isinstance(content, list) else []


def last_turn(recs: list[dict]) -> str:
    """How the session's main conversation stands, from structure only (see the module docstring)."""
    compacted = False
    for rec in reversed(recs):
        if rec.get("type") not in ("user", "assistant") or rec.get("isSidechain") or rec.get("isMeta"):
            continue
        if rec.get("isCompactSummary"):
            # Claude Code's own context summary after a compaction (auto or /compact), not an owner prompt: the
            # turn stands as it did before the compaction (unfinished if it compacted mid-turn)
            compacted = True
            continue
        items = _items(rec)
        if rec["type"] == "assistant":
            if rec.get("isApiErrorMessage"):
                return "api_error"
            return "tool_running" if any(i.get("type") == "tool_use" for i in items) else "finished"
        if any(i.get("type") == "tool_result" for i in items):
            return "processing"
        if any(str(i.get("text", "")).startswith(INTERRUPT_MARK) for i in items):
            return "interrupted"
        return "processing"                                # the owner's prompt, not answered yet
    return "processing" if compacted else "unknown"        # the pre-compaction turn is not in the part read


_TASK_ID = re.compile(r"\b[A-Z][A-Z0-9]*-\d+\b")            # = planning.TASK_ID; validated against the roadmap
_WRAPPER = re.compile(r"^\s*(<command-|<local-command|<bash-|<system-reminder|Caveat:)", re.IGNORECASE)
# a test run is a test runner or a project's test/check script, at the start of a command (after an optional cd):
# "grep -rn test", "git commit -m '... tests ...'" or "cat tests/x" are not test runs
_TESTISH = re.compile(r"^\s*(?:cd\s+\S+\s*(?:&&|;)\s*)*(?:(?:pnpm|npm|yarn|bun|npx)\s+(?:(?:run|exec|-r|--recursive|"
                      r"--filter\s+\S+|-w)\s+)*[\w:@/.-]*(?:test|typecheck|lint|check|verify|vitest|jest|tsc)\b|"
                      r"(?:pytest|vitest|jest|tsc|eslint)\b|\S*python[\w.]*\s+-m\s+(?:pytest|unittest)\b|"
                      r"go\s+test\b|cargo\s+test\b)", re.IGNORECASE)
_FAIL_OUT = re.compile(r"\bFAILED\b|\b[1-9]\d* (failed|failing)\b|\bERR!", re.IGNORECASE)
_CLAIM = (("remaining", re.compile(r"\b(kalan|kald[ıi]|eksik|yap[ıi]lacak|remaining|todo|not yet|still need\w*|"
                                   r"blocked|engel\w*)\b", re.IGNORECASE)),
          ("failing", re.compile(r"\b(ba[şs]ar[ıi]s[ıi]z|hata\w*|failing|failed|errors?)\b", re.IGNORECASE)),
          ("done", re.compile(r"\b(tamamland[ıi]|tamamlad[ıi]m|bitti|bitirdim|completed?|done|finished|implemented|"
                              r"all tests pass\w*)\b", re.IGNORECASE)))


_OPTION_LINE = re.compile(r"^\s*(?:[#>*\-•]+\s*)*(?:\*\*)?(?:(?:seçenek|secenek|option|alternatif|yol)\s*([A-D1-4])\b|"
                          r"([A-D])\s*[)\.:—–-]\s)", re.IGNORECASE | re.MULTILINE)
_PICK = re.compile(r"^\W*(?:(?:seçenek|secenek|option|yol)\s*)?([A-Da-d1-4])\b|\b(?:seçenek|secenek|option|yol)\s*"
                   r"([A-Da-d1-4])\b|\b(birinci|ikinci|üçüncü|ilk|son)\w*\b.*\b(seç|git|olsun|yap|uygula|devam)",
                   re.IGNORECASE)


def _lays_out_options(text: str) -> bool:
    """Claude's reply presents at least two labelled alternatives (structure only; the text is not kept)."""
    labels = {(a or b).upper() for a, b in _OPTION_LINE.findall(text)}
    return len(labels) >= 2


def _picks(text: str) -> bool:
    """A short owner prompt that picks one of the alternatives ("B", "2. seçenekle git", "ikincisi olsun")."""
    return len(text.split()) <= 30 and bool(_PICK.search(text.strip()))


def _text(items: list[dict]) -> str:
    return "\n".join(str(i.get("text", "")) for i in items if i.get("type") == "text")


def _label(command: str) -> str:
    """A test command as a short program label ("pnpm test"): at most three plain tokens, no values or paths."""
    out = []
    command = re.sub(r"^\s*(?:cd\s+\S+\s*(?:&&|;)\s*)+", "", command)       # "cd repo && pnpm test" -> "pnpm test"
    toks = command.strip().split()
    while toks and len(out) < 3:
        tok = toks.pop(0)
        if tok in ("--filter", "-F", "--dir", "-C"):                  # an option with a value: neither is the label
            toks = toks[1:]
            continue
        if tok in ("-r", "--recursive", "-w", "--workspace-root"):        # pnpm -r typecheck -> pnpm typecheck
            continue
        if "=" in tok or not re.fullmatch(r"[\w.:-]+", tok):
            break
        out.append(tok)
    return " ".join(out) or "test komutu"


def task_evidence(recs: list[dict]) -> dict:
    """Facts about what the session was asked to do and what it reported, read deterministically (module
    docstring). Nothing of the text itself is returned."""
    return Digest().feed(recs).evidence()


def _inside(path: Path, repo: Path) -> bool:
    try:
        path.relative_to(repo)
        return True
    except ValueError:
        return False


def _norm(p: str | Path) -> Path:
    return Path(os.path.normcase(os.path.abspath(str(p))))


def _rel(p: str | Path, repo: Path) -> str:
    """Repository-relative posix path in the file's own spelling (git's), for a path known to be inside."""
    return Path(os.path.relpath(os.path.abspath(str(p)), os.path.abspath(str(repo)))).as_posix()


HISTORY = 300            # task-id mentions kept per session (with their time: commits are bound by time)
DIGEST_VERSION = 2       # bump when what a Digest extracts changes: stored digests are then rebuilt
MAIN_TAIL = 8            # last main-chain records kept, in structural form, for last_turn()


@dataclass
class Digest:
    """Structural facts of one session file, built incrementally: each pass parses only the bytes written since
    the previous one (core/watch.py keeps it in session_index), so a long session is never cut to its tail and
    its first prompts are not lost. Holds no text: task ids with their time, edited paths, test labels and
    outcomes, Claude's last claim, and the structure of the last main-chain records."""
    version: int = 0
    offset: int = 0
    size: int = 0
    records: int = 0
    partial: bool = False
    cwd: Optional[str] = None
    branch: Optional[str] = None
    first_ts: Optional[str] = None
    last_ts: Optional[str] = None
    last_conv: Optional[str] = None
    edited: list = field(default_factory=list)          # absolute paths, resolved against the cwd of the time
    prompts: list = field(default_factory=list)
    reports: list = field(default_factory=list)
    summaries: list = field(default_factory=list)
    tests: list = field(default_factory=list)
    pending: dict = field(default_factory=dict)         # test-like Bash tool_use id -> [ts, label]
    claim: Optional[str] = None
    tail: list = field(default_factory=list)            # structural main-chain records (see _shape)
    options_at: Optional[str] = None    # Claude's last reply that laid out alternatives (A/B, Seçenek 1/2, ...)
    choice_at: Optional[str] = None     # the owner's short prompt picking one of them, after that reply

    @staticmethod
    def _shape(rec: dict) -> dict:
        """What last_turn() needs of a record, and nothing else."""
        items = [{"type": i.get("type"),
                  **({"text": INTERRUPT_MARK} if str(i.get("text", "")).startswith(INTERRUPT_MARK) else {})}
                 for i in _items(rec)]
        return {"type": rec["type"], "isCompactSummary": bool(rec.get("isCompactSummary")),
                "isApiErrorMessage": bool(rec.get("isApiErrorMessage")), "message": {"content": items}}

    def feed(self, recs: list[dict]) -> "Digest":
        for rec in recs:
            self.records += 1
            ts = rec.get("timestamp") if _parse_ts(rec.get("timestamp")) else None
            if ts:
                self.first_ts = self.first_ts or ts
                self.last_ts = ts
            if isinstance(rec.get("cwd"), str):
                self.cwd = rec["cwd"]
            if rec.get("gitBranch"):
                self.branch = rec["gitBranch"]
            kind = rec.get("type")
            if kind not in ("user", "assistant") or rec.get("isSidechain"):
                continue
            items = _items(rec)
            if not rec.get("isMeta"):
                self.tail = (self.tail + [self._shape(rec)])[-MAIN_TAIL:]
            if kind == "user":
                for i in items:
                    if i.get("type") == "tool_result" and i.get("tool_use_id") in self.pending:
                        out = i.get("content")
                        out = out if isinstance(out, str) else json.dumps(out)[:20000]
                        t, label = self.pending.pop(i["tool_use_id"])
                        self.tests = (self.tests + [[t, label, bool(i.get("is_error"))
                                                     or bool(_FAIL_OUT.search(out or ""))]])[-20:]
            if rec.get("isCompactSummary"):                   # Claude Code's own summary: never an owner prompt
                ids = list(dict.fromkeys(_TASK_ID.findall(_text(items))))
                if ids:
                    self.summaries = (self.summaries + [[ts, ids]])[-20:]
                continue
            if rec.get("isMeta") or rec.get("isVisibleInTranscriptOnly"):
                continue
            self.last_conv = ts or self.last_conv
            text = _text(items)
            if kind == "user":
                if any(i.get("type") == "tool_result" for i in items) or not text.strip() or \
                        text.startswith(INTERRUPT_MARK) or _WRAPPER.match(text):
                    continue
                self.prompts = (self.prompts + [[ts, list(dict.fromkeys(_TASK_ID.findall(text)))]])[-HISTORY:]
                if self.options_at and (not self.choice_at or self.choice_at < self.options_at) and _picks(text):
                    self.choice_at = ts
                continue
            if text.strip() and not rec.get("isApiErrorMessage"):
                ids = list(dict.fromkeys(_TASK_ID.findall(text)))
                if ids:
                    self.reports = (self.reports + [[ts, ids]])[-HISTORY:]
                self.claim = next((k for k, rx in _CLAIM if rx.search(text)), None)
                if _lays_out_options(text):
                    self.options_at = ts
            for i in items:
                if i.get("type") != "tool_use":
                    continue
                key = EDIT_TOOLS.get(i.get("name"))
                target = (i.get("input") or {}).get(key) if key else None
                if isinstance(target, str):
                    p = target if os.path.isabs(target) or not self.cwd else os.path.join(self.cwd, target)
                    if p not in self.edited and len(self.edited) < 5000:
                        self.edited.append(p)
                cmd = (i.get("input") or {}).get("command") if i.get("name") == "Bash" else None
                if isinstance(cmd, str) and _TESTISH.search(cmd) and i.get("id"):
                    self.pending[i["id"]] = [ts, _label(cmd)]
                    if len(self.pending) > 200:
                        self.pending.pop(next(iter(self.pending)))
        return self

    def evidence(self) -> dict:
        return {"prompts": [tuple(x) for x in self.prompts], "reports": [tuple(x) for x in self.reports],
                "summaries": [tuple(x) for x in self.summaries[-5:]], "tests": [tuple(x) for x in self.tests[-10:]],
                "claim": self.claim, "last_conv_at": self.last_conv}

    def to_json(self) -> str:
        return json.dumps(dataclasses.asdict(self), ensure_ascii=False)

    @classmethod
    def from_json(cls, data: str) -> "Digest":
        try:
            raw = json.loads(data)
            return cls(**{k: v for k, v in raw.items() if k in cls.__dataclass_fields__})
        except (TypeError, ValueError):
            return cls()


def _parse(chunk: bytes) -> tuple[list[dict], int]:
    """Complete lines of a chunk as records, and how many bytes they span (a line still being written waits)."""
    end = chunk.rfind(b"\n") + 1
    out = []
    for line in chunk[:end].splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out, end


class SessionIndex:
    """session_index rows: the Digest of each session file, so each look parses only what was appended."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def get(self, path: Path) -> Optional[Digest]:
        row = self.conn.execute("SELECT data FROM session_index WHERE path = ?", (str(path),)).fetchone()
        return Digest.from_json(row[0]) if row else None

    def put(self, path: Path, profile: str, d: Digest) -> None:
        from .db import transaction
        with transaction(self.conn):
            self.conn.execute("INSERT INTO session_index(path, profile, session_id, size, data, updated_at) "
                              "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(path) DO UPDATE SET size = excluded.size, "
                              "data = excluded.data, updated_at = excluded.updated_at",
                              (str(path), profile, path.stem, d.size, d.to_json(),
                               datetime.now(timezone.utc).isoformat()))


def digest(path: Path, index: Optional[SessionIndex] = None, profile: str = "") -> Digest:
    """The file's Digest, brought up to date. Without an index only the last TAIL_BYTES are read (partial)."""
    size = path.stat().st_size
    d = index.get(path) if index is not None else None
    if d is None or d.size > size or d.offset > size or d.version != DIGEST_VERSION:   # new, rewritten, or old rules
        d = Digest(version=DIGEST_VERSION)
    if d.offset == size:
        return d
    with open(path, "rb") as f:
        start = d.offset
        if index is None and size - start > TAIL_BYTES:
            d.partial = True
            f.seek(size - TAIL_BYTES)
            f.readline()                                   # a cut line
            start = f.tell()
        f.seek(start)
        recs, used = _parse(f.read(size - start))
    d.feed(recs)
    d.offset, d.size = start + used, size
    if index is not None and used:
        index.put(path, profile, d)
    return d


def read_session(path: Path, profile: str, repo: Path, now: Optional[float] = None,
                 index: Optional[SessionIndex] = None) -> Optional[ManualSession]:
    """One session file, if its recorded working directory is the repository or inside it."""
    now = now or time.time()
    d = digest(path, index, profile)
    rrepo = _norm(repo)
    if d.cwd and not _inside(_norm(d.cwd), rrepo):
        return None                                        # a sibling folder that merely shares the prefix
    mtime = path.stat().st_mtime
    paths = [p if os.path.isabs(p) else str(Path(repo) / p) for p in d.edited]
    edited = [_rel(p, repo) for p in paths if _inside(_norm(p), rrepo)]
    last = _parse_ts(d.last_ts)
    return ManualSession(
        profile=profile, session_id=path.stem, cwd=_rel(d.cwd, repo) if d.cwd else ".",
        started_at=None if d.partial or not d.first_ts else _parse_ts(d.first_ts).isoformat(),
        last_at=(last or datetime.fromtimestamp(mtime, timezone.utc)).isoformat(),
        age_s=max(0, int(now - mtime)), records=d.records, last_turn=last_turn(d.tail),
        edited=sorted(set(edited)), branch=d.branch, partial=d.partial, mtime=mtime, choice_at=d.choice_at,
        **d.evidence())


def find_sessions(repo: Path, session_dirs: Iterable[tuple[str, Path]], exclude: set[str],
                  now: Optional[float] = None, index: Optional[SessionIndex] = None) -> list[ManualSession]:
    """Recent manual sessions of `repo` (or a folder inside it) on every profile, newest first."""
    now = now or time.time()
    enc = encode_project_dir(repo).lower()
    files = []
    for profile, projects in session_dirs:
        if not Path(projects).is_dir():
            continue
        for d in Path(projects).iterdir():
            name = d.name.lower()
            if not d.is_dir() or not (name == enc or name.startswith(enc + "-")):
                continue
            for f in d.glob("*.jsonl"):
                if _UUID.match(f.stem) and f.stem not in exclude and now - f.stat().st_mtime <= LOOKBACK_S:
                    files.append((f.stat().st_mtime, profile, f))
    out = []
    for _, profile, f in sorted(files, key=lambda x: x[0], reverse=True)[:MAX_SESSIONS]:
        try:
            s = read_session(f, profile, repo, now, index)
        except OSError:
            continue
        if s is not None:
            out.append(s)
    return out


def classify(s: ManualSession, process_starts: Optional[list[float]]) -> str:
    """`process_starts`: creation times of the Claude Code processes now running (not Jarvis's); None = unknown.
    Claude Code's own live registry (s.live), when it has a usable record, decides first: it names the process
    that runs this very session and whether it is working right now."""
    if s.live == "busy":
        return "ACTIVE"
    if s.live == "idle":
        # waiting at the prompt; an unfinished turn there is a question or a permission prompt to the owner
        if s.open_turn:
            return "ACTIVE" if s.age_s <= ACTIVE_WINDOW_S else "INTERRUPTED"
        return "INTERRUPTED" if s.last_turn in ("interrupted", "api_error") else "IDLE"
    if s.live == "dead":                                   # its process is gone: nothing can run its turn
        if s.open_turn or s.last_turn in ("interrupted", "api_error"):
            return "INTERRUPTED"
        return "IDLE" if s.last_turn == "finished" else "UNKNOWN"
    if s.age_s <= ACTIVE_WINDOW_S:
        return "ACTIVE"
    if s.open_turn:
        # only a process that already existed when the session last wrote can still be running that turn
        if process_starts is None or any(t <= s.mtime + PROC_SLACK_S for t in process_starts):
            return "ACTIVE"
        return "INTERRUPTED"
    if s.last_turn in ("interrupted", "api_error"):
        return "INTERRUPTED"
    return "IDLE" if s.last_turn == "finished" else "UNKNOWN"


def jarvis_session_ids(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT session_id FROM claude_runs")}


def running_claude_processes() -> list[tuple[int, float]]:
    """(pid, creation time) of the Claude Code processes on this computer; a vanished pid is left out."""
    from .procs import process_info
    out = []
    for pid in running_claude_pids():
        info = process_info(pid)
        if info is not None:
            out.append((pid, info.created_at.timestamp()))
    return out


def manual_claude_processes(conn: sqlite3.Connection, procs: Optional[Callable[[], list]] = None
                            ) -> list[tuple[int, float]]:
    """Claude Code processes on this computer that are not Jarvis's own runs, with their creation times. A lister
    that gives bare pids (no creation time) is treated as 'running since before anything' — the cautious reading."""
    mine = {r[0] for r in conn.execute("SELECT pid FROM claude_runs WHERE status IN ('STARTING', 'RUNNING') "
                                       "AND pid IS NOT NULL")}
    out = []
    for p in (procs or running_claude_processes)():
        pid, created = p if isinstance(p, tuple) else (p, 0.0)
        if pid not in mine:
            out.append((pid, created))
    return out


def live_starter(procs: Optional[Callable[[], list]] = None) -> Callable[[int], Optional[float]]:
    """Process start lookup for the live registry: the injected process lister (tests, or the caller's own list;
    a bare pid counts as running with an unknown start) or the OS."""
    from .live_sessions import process_start
    if procs is None:
        return process_start
    return lambda pid: {p if isinstance(p, int) else p[0]: (0.0 if isinstance(p, int) else p[1])
                        for p in procs()}.get(pid)


def apply_live(obs: "Observation", conn: sqlite3.Connection, repo: Path, session_dirs: list,
               procs: Optional[Callable[[], list]] = None, now: Optional[float] = None) -> list:
    """Mark each observed session with Claude Code's live-registry state; busy registry sessions with no session
    file yet go to obs.live_unlisted. A profile whose registry folder exists but holds no record for a session
    means that session's process is not running (after a short registration grace). Returns the repository's
    live records (not Jarvis's)."""
    from . import live_sessions as ls
    now = now or time.time()
    mine_pids = {r[0] for r in conn.execute("SELECT pid FROM claude_runs WHERE pid IS NOT NULL")}
    records = ls.in_repo(ls.scan(session_dirs, live_starter(procs)), repo, mine_pids, jarvis_session_ids(conn))
    by_sid = {(r.profile, r.session_id): r for r in records}
    supported = {p for p, d in session_dirs if ls.registry_dir(d).is_dir()}
    for s in obs.sessions:
        r = by_sid.get((s.profile, s.session_id))
        if r is not None:
            s.name = r.name or s.name
        if r is not None and r.alive:
            s.live = r.status if r.status in ("busy", "idle") else None
        elif r is not None or (s.profile in supported and s.age_s > ls.REGISTER_GRACE_S):
            s.live = "dead"
    listed = {(s.profile, s.session_id) for s in obs.sessions}
    obs.live_unlisted = [f"{r.profile}:{r.session_id[:8]}" for r in records
                         if r.busy and (r.profile, r.session_id) not in listed]
    return records


def observe(conn: sqlite3.Connection, cfg, session_dirs: Iterable[tuple[str, Path]],
            procs: Optional[Callable[[], list[int]]] = None, now: Optional[float] = None) -> Observation:
    """Everything Jarvis can establish about work in the project's repository, without changing anything."""
    from . import instructions as ins
    from . import workspace_lock as wl
    from .continuation import live_runs_in
    from .reviewer import is_instruction_file
    from .state import ProjectState
    now = now or time.time()
    repo = Path(cfg.repo_path)
    obs = Observation(project=cfg.id, repo=str(repo))
    obs.ownership = ProjectState.load(conn, cfg.id).ownership.value
    obs.jarvis_live_runs = live_runs_in(conn, repo)
    # A stopped run left the project "waiting for the owner", but nothing waits on a button: the owner's own
    # request is that decision (live 2026-10-24: a takeover was held forever behind such a run)
    obs.owner_decides = obs.ownership == "WAITING_APPROVAL" and not conn.execute(
        "SELECT 1 FROM approvals WHERE project = ? AND status = 'PENDING'", (cfg.id,)).fetchone()
    lock = wl.current(conn, repo)
    obs.jarvis_lock = f"{lock.holder} ({lock.task_key})" if lock else None
    last = conn.execute("SELECT * FROM task_runs WHERE project = ? ORDER BY created_at DESC LIMIT 1",
                        (cfg.id,)).fetchone()
    if last:
        obs.last_task_run = {"task_run_id": last["task_run_id"], "task": last["task_id"], "status": last["status"],
                             "stage": last["stage"], "updated_utc": last["updated_at"][:16]}
    session_dirs = list(session_dirs)
    mine = jarvis_session_ids(conn)
    obs.sessions = find_sessions(repo, session_dirs, mine, now, SessionIndex(conn))
    apply_live(obs, conn, repo, session_dirs, procs, now)
    if any(s.live is None and s.age_s > ACTIVE_WINDOW_S and s.open_turn for s in obs.sessions):
        found = manual_claude_processes(conn, procs)
        obs.claude_processes, obs.process_starts = len(found), [t for _, t in found]
    for s in obs.sessions:
        s.state = classify(s, obs.process_starts if obs.claude_processes is not None else None)
    try:
        obs.head = git_ro(repo, "rev-parse", "HEAD").strip()
        obs.branch = git_ro(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
        tracked = [l for l in git_ro(repo, "diff", "--name-only", "HEAD", "--").splitlines() if l]
        obs.untracked = [l for l in git_ro(repo, "ls-files", "--others", "--exclude-standard").splitlines() if l]
        from .planning import accepted_progress
        accepted = accepted_progress(conn, cfg)[1]      # the registry's record, advanced by later acceptances
        obs.accepted_commit = accepted
        if accepted:
            rng = f"{accepted}..HEAD"
            obs.commits_since_accepted = git_ro(repo, "rev-list", rng, check=False).split()
            obs.jarvis_commits = git_ro(repo, "log", "--format=%H", "--grep=Jarvis-Task-Run: ", rng,
                                        check=False).split()
    except (RuntimeError, OSError) as e:
        obs.error = str(e)[:300]
        return obs
    obs.changed = sorted(set(tracked) | set(obs.untracked))
    for s in obs.sessions:
        for f in s.edited:
            if f in obs.changed:
                obs.origin.setdefault(f, []).append(s.label)
    starts = [_parse_ts(s.started_at) for s in obs.sessions if s.started_at]
    first = min(starts).timestamp() if starts else None
    for f in obs.untracked:
        p = repo / f
        if not obs.origin.get(f) and first is not None and p.is_file() and p.stat().st_mtime < first:
            obs.preexisting.append(f)        # existed before the observed sessions began: not their work
    obs.protected_changed = [f for f in obs.work if any(fnmatch.fnmatchcase(f, g) for g in cfg.protected_files)]
    obs.instruction_changed = [f for f in obs.work if is_instruction_file(f)]
    # integrity comes from the working tree against the owner's approval, never from git status (which hides
    # ignored files such as .claude/settings.local.json)
    try:
        obs.instruction_review = ins.evaluate(conn, cfg.id, repo).needs_review
    except OSError as e:
        obs.error = f"talimat dosyaları okunamadı: {e}"[:300]
    return obs


def status_lines(obs: Observation) -> list[str]:
    """Plain Turkish summary (Telegram, deterministic): what is known, never a completion claim."""
    lines = []
    if not obs.sessions:
        lines.append("Bu projede son 14 günde Jarvis dışında bir Claude oturumu görünmüyor.")
    shown = [s for s in obs.sessions if s.state == "ACTIVE"] + [s for s in obs.sessions if s.state != "ACTIVE"]
    for s in shown[:4]:
        lines.append(f"• Manuel oturum {s.label}: {STATE_TR[s.state]} — son yazma {_ago(s.age_s)} önce, "
                     f"{TURN_TR[s.last_turn]}; {len(s.edited)} dosyayı düzenledi"
                     + (f" (klasör {s.cwd})" if s.cwd != "." else ""))
    if len(shown) > 4:
        lines.append(f"• ve son 14 günde {len(shown) - 4} eski oturum daha")
    if obs.claude_processes is not None:
        lines.append(f"Bilgisayarda Jarvis dışı {obs.claude_processes} Claude Code süreci var (hangi projeye ait "
                     "olduğu okunamaz).")
    if obs.error:
        lines.append(f"Depo okunamadı: {obs.error}")
        return lines
    lines.append(f"Depo: {obs.branch} @ {obs.head[:7]} · commit edilmemiş değişiklik: {len(obs.work)} dosya"
                 + (f" (kaynağı belirsiz: {', '.join(obs.unknown_origin[:5])})" if obs.unknown_origin else ""))
    if obs.commits_since_accepted:
        manual = len(obs.commits_since_accepted) - len(obs.jarvis_commits)
        lines.append(f"Son kabul edilen commit'ten sonra {len(obs.commits_since_accepted)} commit var"
                     + (f"; {manual} tanesi Jarvis'in değil" if manual else ""))
    if obs.jarvis_busy:
        lines.append(f"Jarvis tarafı: sahiplik {obs.ownership}" + (f", çalışan {obs.jarvis_live_runs}"
                                                                     if obs.jarvis_live_runs else ""))
    lines.append("İşin tamamlanıp tamamlanmadığını bunlardan çıkarmıyorum; testler ve Reviewer kararı belirler.")
    return lines


# ---------------------------------------------------------------- the current development step (owner requirement)
# "Check my current Claude Code session" / "where are we in this project?" are answered from evidence, never from
# Jarvis's formal-acceptance pointer alone: (A) the last formally accepted task, (B) roadmap tasks named by commits
# made outside Jarvis since then (not verified, not accepted), (C) the task the manual session works on, (D) the
# uncommitted changes and how they relate to it. Read-only: no test, verification, Reviewer, Writer or request.

RUNTIME_FILES = (".claude/scheduled_tasks.lock",)          # Claude Code's own runtime lock, not development work


@dataclass
class CurrentWork:
    project: str
    name: str
    session: Optional[ManualSession] = None        # the session the question is about (active first, else newest)
    parallel: list = field(default_factory=list)   # other ACTIVE sessions: (label, task or None)
    task: Optional[str] = None
    title: str = ""
    basis: Optional[str] = None                    # prompt | report | summary | commits
    certain: bool = False                          # named, alone, by the owner's own prompt
    candidates: list = field(default_factory=list)
    accepted_task: Optional[str] = None
    committed: list = field(default_factory=list)  # roadmap tasks named by commits after the acceptance, in order
    unnamed_commits: int = 0
    task_commits: int = 0                          # of those commits, the ones naming the identified task
    task_accepted: bool = False
    work: list = field(default_factory=list)       # uncommitted changes (runtime files excluded)
    session_work: list = field(default_factory=list)
    card_paths: list = field(default_factory=list)
    touched: list = field(default_factory=list)
    criteria: int = 0
    test: Optional[tuple] = None                   # (program label, failed) of the session's last test-like command
    claim: Optional[str] = None
    gaps: list = field(default_factory=list)
    last_done: Optional[str] = None                # core/progress.py: the last done task (the owner's commits count)
    last_done_basis: Optional[str] = None
    last_done_commit: Optional[str] = None

    def facts(self) -> dict:
        """For the conversation records: evidence and its strength; no session text."""
        s = self.session
        return {"session": {"profile": s.profile, "session": s.session_id[:8], "state": s.state,
                            "last_turn": s.last_turn, "last_conversation_utc": (s.last_conv_at or s.last_at)[:16]}
                if s else None,
                "session_task": self.task, "session_task_title": self.title, "task_evidence": self.basis,
                "task_certain": self.certain, "task_candidates": self.candidates,
                "last_done_task": self.last_done, "last_done_by": self.last_done_basis,
                "formally_accepted_task_in_jarvis": self.accepted_task,
                "roadmap_tasks_committed_outside_jarvis_unverified": self.committed,
                "commits_naming_no_task": self.unnamed_commits, "uncommitted_files": len(self.work),
                "uncommitted_files_from_this_session": self.session_work[:20],
                "task_card_paths_touched": self.touched,
                "last_test_in_session": {"command": self.test[0], "failed": self.test[1]} if self.test else None,
                "claude_last_reply_claims": self.claim, "parallel_active_sessions": self.parallel,
                "uncertain": self.gaps}


def _session_task(s: ManualSession, order: dict) -> tuple[list[str], Optional[str]]:
    """(roadmap task ids, evidence kind) of a session: the owner's latest prompt naming a roadmap task, else
    Claude's latest reply naming one, else Claude Code's compaction summary. Ids outside the roadmap never count."""
    for kind, seq in (("prompt", s.prompts), ("report", s.reports), ("summary", s.summaries)):
        for _, cand in reversed(seq):
            ids = [t for t in cand if t in order]
            if ids:
                return ids, kind
    return [], None


def current_work(conn: sqlite3.Connection, cfg, obs: Observation) -> CurrentWork:
    """Reconcile A-D (see above) for the project from core/progress.py: the owner's commits are progress, the
    session's own words name today's step. Never a completion claim for uncommitted work."""
    from .planning import accepted_progress, card_of
    from .progress import state
    from .remote import paths_in_text
    repo = Path(cfg.repo_path)
    ps = state(conn, cfg, obs)
    ids = ps.ids
    order = {t: i for i, t in enumerate(ids)}
    cw = CurrentWork(cfg.id, cfg.display_name)
    cw.accepted_task = accepted_progress(conn, cfg, ids)[0]
    cw.last_done, cw.last_done_basis, cw.last_done_commit = ps.last_done, ps.last_done_basis, ps.last_done_commit
    verified_i = order.get(cw.accepted_task, -1)
    cw.committed = [t for t in ids if t in ps.done and ps.done[t]["basis"] == "owner" and order[t] > verified_i]
    cw.unnamed_commits = len(ps.unbound)
    cw.work = [f for f in obs.work if f not in RUNTIME_FILES]
    active = obs.active
    cw.session = (active or obs.sessions or [None])[0]
    if cw.session is None:
        cw.gaps.append("bu projede Jarvis dışında bir Claude Code oturumu görünmüyor")
    else:
        s = cw.session
        if ps.current_basis == "session":
            cw.task, cw.basis = ps.current, ps.current_evidence
            named = next((x for _, c in reversed(s.prompts) if (x := [t for t in c if t in order])), [])
            cw.certain = cw.basis == "prompt" and len(named) == 1    # the owner's prompt names this task alone
        for other in active[1:]:
            from .progress import session_task
            cw.parallel.append((other.label, session_task(other, ids, ps.done)[0]))
        cw.session_work = [f for f in cw.work if s.label in obs.origin.get(f, [])]
        cw.test = tuple(s.tests[-1][1:]) if s.tests else None
        cw.claim = s.claim
        if s.partial:
            cw.gaps.append("oturum dosyası çok büyük; yalnız son kısmı okundu")
    if cw.task is None:
        if cw.session is not None:
            cw.gaps.append("oturumun son adımdan sonraki talimatlarında ve Claude'un yanıtlarında yol haritasındaki "
                           "açık bir görev kimliği geçmiyor")
        if ps.current and cw.committed:          # only the owner's commits make the next step an inference
            cw.task, cw.basis = ps.current, "commits"
    if cw.task:
        card = card_of(cfg, cw.task)
        if card is not None:
            cw.title, cw.criteria = card.title, len(card.criteria)
            cw.card_paths = paths_in_text(" ".join([card.goal, *card.paths, *card.scope]).replace("`", " "), repo)
            cw.touched = [p for p in cw.card_paths if any(fnmatch.fnmatchcase(f, p) or f == p for f in cw.work)]
        cw.task_commits = conn.execute("SELECT COUNT(*) FROM owner_commits WHERE project = ? AND task_id = ? AND "
                                       "state = 'LIVE'", (cfg.id, cw.task)).fetchone()[0]
        cw.task_accepted = ps.verified(cw.task)
    return cw


_TURN_NOW = {"tool_running": "Claude şu an çalışıyor: bir araç ya da komut yürütülüyor (son kaydı {ago}).",
             "processing": "Claude şu an çalışıyor: yanıt üretiyor (son kaydı {ago}).",
             "finished": "Claude son turunu bitirmiş; senden yeni bir talimat bekliyor (son yanıtı {ago}).",
             "interrupted": "Oturum yarım kalmış: son tur durdurulmuş ({ago}).",
             "api_error": "Son tur bir API hatasıyla (ör. kullanım limiti) bitmiş ({ago})."}


def report_lines(cw: CurrentWork, obs: Observation, question: str = "session",
                 timeline: Optional[list[str]] = None, session_note: Optional[str] = None) -> list[str]:
    """The owner's answer in plain Turkish: the question first, verified facts apart from inferences, nothing
    started. `question`: "session" (the current Claude Code session) or "progress" (where the project stands)."""
    s = cw.session
    lines = [f"Patron, {cw.name} üzerindeki Claude Code oturumunu kontrol ettim." if question == "session" else
             f"Patron, {cw.name} projesinin durumunu kontrol ettim."]
    progress = []
    by = {"owner": "senin commit'inle", "jarvis": "Jarvis'in commit'iyle", "accepted": "doğrulanıp resmen kabul "
          "edilerek", "registry": "proje kaydına göre"}
    if cw.last_done:
        progress.append(f"Son biten adım: {cw.last_done} ({by.get(cw.last_done_basis or '', '')}).")
    if cw.committed:
        progress.append(f"Senin commit'lerinle biten adımlar: {', '.join(cw.committed)}. Bunları ilerleme sayıyorum; "
                        "Jarvis henüz doğrulamadı (doğrulama isteğe bağlı)."
                        + (f" Jarvis'in doğruladığı son görev {cw.accepted_task}." if cw.accepted_task else ""))
    if cw.unnamed_commits:
        progress.append(f"Ayrıca hangi göreve ait olduğunu çıkaramadığım {cw.unnamed_commits} commit var.")
    if question == "progress":
        lines += progress
    task = f"{cw.task} — {cw.title}" if cw.title else cw.task
    if s is None:
        lines.append("Bu projede son 14 günde Jarvis dışında açılmış bir Claude Code oturumu görünmüyor.")
        if cw.task and cw.basis == "commits":
            lines.append(f"Commit geçmişine göre sıradaki adım {task} olabilir; bu yalnız bir çıkarım.")
    else:
        if cw.task and cw.basis == "prompt":
            lines.append(f"Oturumda {task} üzerinde çalışılıyor; bu görev senin oturumdaki talimatında geçiyor."
                         if cw.certain else
                         f"Oturumda büyük olasılıkla {task} üzerinde çalışılıyor: talimatın birden fazla görevi anıyor, "
                         "diğerleri zaten commit edilmiş.")
        elif cw.task and cw.basis in ("report", "summary"):
            lines.append(f"Oturumda {task} üzerinde çalışılıyor gibi görünüyor: talimatında görev kimliği yok ama "
                         + ("Claude'un yanıtları" if cw.basis == "report" else "Claude Code'un bağlam özeti")
                         + " bu görevi anıyor. Bu bir çıkarım.")
        elif cw.candidates:
            lines.append(f"Oturumdaki talimat birden fazla görevi anıyor ({', '.join(cw.candidates)}); hangisi üzerinde "
                         "çalışıldığını kesin söyleyemiyorum.")
        else:
            lines.append("Oturumun hangi görev üzerinde çalıştığını kayıtlardan belirleyemedim: talimatlarında ve "
                         "Claude'un yanıtlarında yol haritasındaki bir görev kimliği geçmiyor."
                         + (f" Commit geçmişine göre sıradaki adım {task} olabilir; bu yalnız bir çıkarım."
                            if cw.task else ""))
        at = _parse_ts(s.last_conv_at)
        secs = int(max(0.0, time.time() - (at.timestamp() if at else s.mtime)))
        ago = "az önce" if secs < 60 else f"{_ago(secs)} önce"
        if s.open_turn and s.state == "INTERRUPTED":
            lines.append(f"Son tur bitmeden kesilmiş görünüyor: o turu yürütebilecek bir Claude Code süreci kalmamış "
                         f"(son kaydı {ago}).")
        else:
            lines.append(_TURN_NOW.get(s.last_turn, "Oturumun şu anki durumunu kayıtlardan okuyamadım (belirsiz).")
                         .format(ago=ago))
        for _, t in cw.parallel:
            lines.append("Bu projede aynı anda çalışan başka bir Claude oturumu da var"
                         + (f" ({t} üzerinde)." if t else " (hangi adımda olduğu belirsiz)."))
    if cw.work:
        other = len(cw.work) - len(cw.session_work)
        lines.append(f"Commit edilmemiş {len(cw.work)} dosyada değişiklik var"
                     + ("; hepsini bu Claude oturumu değiştirdi" if cw.session_work and not other else
                        f"; {len(cw.session_work)} tanesini oturum Claude'un düzenleme araçlarıyla değiştirdi"
                        if cw.session_work else "")
                     + (f", kalan {other} tanesinin nasıl değiştiğini kesin bilemiyorum (büyük olasılıkla aynı oturum "
                        "komutla ya da alt ajanla değiştirdi)" if cw.session_work and other else "")
                     + (f"; görev kartının andığı {', '.join(cw.touched)} bunların arasında" if cw.touched else "")
                     + ".")
    if cw.test:
        lines.append(f"Oturumda son çalışan test komutu ({cw.test[0]}) " + ("başarısız oldu." if cw.test[1] else
                                                                           "geçti."))
    if cw.claim:
        lines.append({"done": "Claude son yanıtında işin bittiğini söylüyor; bu onun beyanı, doğrulama değil.",
                      "remaining": "Claude son yanıtında yapılacak iş kaldığını söylüyor.",
                      "failing": "Claude son yanıtında hata ya da başarısız bir adımdan söz ediyor."}[cw.claim])
    if cw.task and cw.title:
        if cw.task_accepted:
            lines.append(f"Not: {cw.task} Jarvis'te zaten resmî olarak kabul edilmiş bir görev.")
        elif cw.task_commits:
            lines.append(f"{cw.task}'i anan {cw.task_commits} commit de var; görevin bir kısmı commit edilmiş olabilir.")
        if cw.criteria and cw.basis != "commits":
            lines.append(f"Görev kartında {cw.criteria} kabul kriteri var; hangilerinin karşılandığını henüz ne Jarvis'in "
                         "kontrolleri ne de bir Reviewer inceledi.")
    if question == "session":
        lines += progress
    lines += [f"Dikkat: {x}." for x in obs.safety()]
    if obs.jarvis_busy:
        lines.append(f"Jarvis'in kendi işi de bu projede sürüyor (sahiplik {obs.ownership}).")
    if timeline:
        lines += ["Son olaylar:", *[f"• {t}" for t in timeline]]
    if session_note:
        lines.append(session_note)
    lines.append("Şu anda herhangi bir müdahalede bulunmuyorum: test, doğrulama ya da geliştirme başlatmadım.")
    return lines
