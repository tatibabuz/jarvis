"""Verification and formal acceptance of a roadmap task whose work the owner committed OUTSIDE Jarvis (owner
requirement 2026-10-22: "I completed SHF-044 manually and committed it. Check whether it is complete, tell me what
is missing, and update our progress if I approve acceptance. Do not develop the task again.").

Three states, never merged:
  committed   the owner's commits after the last formally accepted commit (core/remote.py check: read-only)
  verified    a verification run (core/task_flow.py kind "verify") whose Reviewer PASSed exactly base..target
  accepted    the owner pressed Onayla on the `accept_task` approval of that run; recorded here, atomically

Verification run (no approval needed: nothing is written anywhere and no Writer exists in it)
- The contract is the canonical task as core/planning.contract_for builds it for a Writer (same task card, scope
  items, verification, "do not" items, recorded owner decisions and documented constraints: one definition for
  implementing, reviewing and accepting), pinned to the existing range: baseline_commit = the last formally accepted
  commit, verify_target_commit = the owner's HEAD when the check ran. The Reviewer's HEAD rule recognises only that
  exact pinned commit (core/reviewer.apply_policy); ordinary runs keep "no commit after the baseline".
- It runs on an isolated clone of exactly that commit inside Jarvis's sandbox: the owner's working tree, index,
  branch and uncommitted work are never touched, and concurrent manual work cannot leak into the evidence. The
  project's own checks run in that clone; the Reviewer reads a read-only copy of it (core/reviewer.py).
- Canonical scope: a changed file outside the filename heuristic (planning.derive_paths) is neither rejected nor
  exempted. It is named in an acceptance criterion the Reviewer meets only by citing the canonical requirement the
  file serves (task card or the project documents it references). Protected and instruction files are refused
  deterministically before any review (core/remote.py).
- Open owner decisions are never asked just to inspect work and never resolved here: each becomes a criterion the
  Reviewer meets only if the canonical documents defer it and the commits implement no answer to it; otherwise it is
  reported as unresolved and the existing policy refuses the PASS.
- Successive tasks: when the owner committed several roadmap tasks, the range is only the current task's contiguous
  commits (task_commits): it ends before the first commit naming a later task, which is verified after this one is
  accepted. Commits that cannot be separated (one naming two tasks, interleaved tasks) are the owner's to attribute.
- Drift: when the run starts, the live HEAD may be ahead of the target only by later tasks' commits
  (later_commits_problem), and the target must still be in the project's history when the acceptance is recorded.
- Dependencies: a clone holds only tracked files. When the project's approved checks run through a Node package
  manager, Jarvis installs exactly the committed lockfile into the clone (provision_dependencies): the toolchain the
  project pins, frozen resolution, no lifecycle script and no pnpmfile hook, the package store in Jarvis's
  verification cache. The install argv is Jarvis's own, never repository text. Anything it cannot verify or isolate,
  or a failed install, stops the run before any check or review: no Reviewer PASS without the project's checks.

Formal acceptance
- The `accept_task` approval (single-use, owner-only, expiring, same buttons as every approval) exists only for a
  verification run with a Reviewer PASS. Applying it is one transaction: the approval is used, the acceptance row is
  written, the run becomes COMMITTED at the verified commit (planning.accepted_progress and planning.discover follow
  it: the next canonical task becomes current), the audit event is logged. (project, task) is unique and a used
  approval cannot be applied twice, so a repeat or a restart changes nothing. No code commit is made.
"""
from __future__ import annotations
import json
import os
import shutil
import sqlite3
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .audit import log_event
from .config import SANDBOX_DIR, ProjectConfig
from .db import transaction
from .procs import NO_WINDOW
from .task_contract import TaskContract, load_contract

ACCEPT_OPERATION = "accept_task"
VERIFY_NOTE = ("VERIFICATION ONLY. No Writer runs and nothing may be changed. The work under review is the owner's "
               "EXISTING commits {base}..{target}, made outside Jarvis. Judge them against the complete canonical "
               "definition of the task below: the task card and every project document it references (PRD, "
               "architecture, ADRs, test plans) in repo/. Filename heuristics are not the scope; the canonical task "
               "is. Do not add requirements the documents do not state, and do not drop any they do.\n---\n")


class VerificationError(RuntimeError):
    pass


def _git(args: list[str], cwd: Optional[Path] = None, check: bool = True) -> subprocess.CompletedProcess:
    from .claude_cli import scrubbed_env
    return subprocess.run(["git", *args], cwd=cwd, env=scrubbed_env(), stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=600, check=check,
                          creationflags=NO_WINDOW)


def is_ancestor(repo: Path, older: str, newer: str) -> bool:
    return _git(["merge-base", "--is-ancestor", older, newer], cwd=repo, check=False).returncode == 0


def snapshot_root(sandbox_root: Optional[Path] = None) -> Path:
    return (sandbox_root or SANDBOX_DIR) / "verify"


def make_snapshot(repo: Path, sha: str, dest: Path) -> Path:
    """An isolated clone of `repo` checked out at exactly `sha`, outside every repository. The source repository is
    only read; no hook or template of the user or of the repository runs."""
    from .guards import assert_no_git_ancestor
    dest.parent.mkdir(parents=True, exist_ok=True)
    assert_no_git_ancestor(dest.parent)
    remove_snapshot(dest)
    empty = dest.parent / f"{dest.name}.no-hooks"
    empty.mkdir(exist_ok=True)
    try:
        _git(["-c", f"core.hooksPath={empty}", "clone", "--quiet", "--no-checkout", "--no-hardlinks",
              f"--template={empty}", str(repo), str(dest)])
        _git(["-c", f"core.hooksPath={empty}", "-c", "advice.detachedHead=false", "checkout", "--quiet",
              "--detach", sha], cwd=dest)
    finally:
        shutil.rmtree(empty, ignore_errors=True)
    head = _git(["rev-parse", "HEAD"], cwd=dest).stdout.strip()
    if head != sha:
        raise VerificationError(f"the snapshot is at {head[:12]}, not {sha[:12]}")
    return dest


def remove_snapshot(path: Path) -> None:
    """Only ever a directory under the verification sandbox (git object files are read-only on Windows)."""
    path = Path(path)
    if not path.exists() or path.parent.name != "verify":
        return

    def _writable(func, p, _exc):
        os.chmod(p, stat.S_IWRITE)
        func(p)
    shutil.rmtree(path, onerror=_writable)


# ---------------------------------------------------------------- dependencies of the snapshot

NODE_TOOLS = ("pnpm", "npm", "yarn", "npx")
LOCKFILES = {"pnpm-lock.yaml": "pnpm", "package-lock.json": "npm", "npm-shrinkwrap.json": "npm", "yarn.lock": "yarn"}
SUPPORTED_MANAGERS = ("pnpm", "npm")
MAX_INSTALL_OUTPUT_CHARS = 4_000


def cache_root(sandbox_root: Optional[Path] = None) -> Path:
    """The package store of verification installs: content-addressed and integrity-checked by the package manager,
    outside every repository, never inside a project."""
    return (sandbox_root or SANDBOX_DIR) / "verify-cache"


def install_argv(manager: str, store: Path) -> list[str]:
    """Jarvis's fixed install of exactly the committed lockfile (never taken from repository text): frozen
    resolution, no lifecycle script of the project or of any dependency, no pnpmfile hook, the project's declared
    engines enforced by the toolchain itself."""
    if manager == "pnpm":
        return ["install", "--frozen-lockfile", "--ignore-scripts", "--ignore-pnpmfile", "--config.engine-strict=true",
                "--store-dir", str(store)]
    return ["ci", "--ignore-scripts", "--engine-strict", "--no-audit", "--no-fund", "--cache", str(store)]


def _run_tool(argv: list[str], cwd: Path, env: dict[str, str], timeout_s: int) -> tuple[Optional[int], str]:
    """(exit code, None on timeout; output tail). The process tree is killed on timeout."""
    from .claude_cli import kill_tree
    from .redact import redact
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                            creationflags=NO_WINDOW)
    try:
        out, _ = proc.communicate(timeout=timeout_s)
        code: Optional[int] = proc.returncode
    except subprocess.TimeoutExpired:
        kill_tree(proc.pid)
        out, _ = proc.communicate(timeout=30)
        code = None
    return code, redact((out or "")[-MAX_INSTALL_OUTPUT_CHARS:])


def provision_dependencies(snap: Path, contract: TaskContract, cache: Path, timeout_s: int = 900) -> Optional[dict]:
    """Install the dependencies the approved checks need into the snapshot `snap`; None when they need none (no Node
    package manager among the checks, or no package.json). Returns the record of what was done; `ok` False with
    `blocker` when the install cannot be verified, isolated or completed (the caller then runs no check and no
    review). Only the snapshot and `cache` are written."""
    from .claude_cli import scrubbed_env
    from .guards import assert_no_git_ancestor
    tools = {argv[0].lower() for argv in contract.required_test_commands if argv}
    if not tools & set(NODE_TOOLS) or not (snap / "package.json").is_file():
        return None
    rec: dict = {"ok": False, "blocker": None, "checks": [" ".join(a) for a in contract.required_test_commands]}

    def blocked(why: str) -> dict:
        rec["blocker"] = f"dependency provisioning refused: {why}"
        return rec
    found = sorted(set(_git(["ls-files", "--", *LOCKFILES], cwd=snap).stdout.split()))
    managers = sorted({LOCKFILES[f] for f in found})
    if not found:
        return blocked("no committed lockfile (" + ", ".join(LOCKFILES) + "); an unpinned dependency resolution is "
                       "not the commit under verification")
    if len(managers) > 1:
        return blocked(f"several lockfiles are committed ({', '.join(found)}): the project's toolchain is ambiguous")
    manager, lockfile = managers[0], found[0]
    rec.update(manager=manager, lockfile=lockfile, lockfile_blob=_git(["rev-parse", f"HEAD:{lockfile}"], cwd=snap
                                                                      ).stdout.strip())
    if manager not in SUPPORTED_MANAGERS:
        return blocked(f"{lockfile} ({manager}) has no supported frozen, script-free install in Jarvis")
    try:
        declared = str(json.loads((snap / "package.json").read_text(encoding="utf-8")).get("packageManager") or "")
    except (OSError, ValueError, AttributeError) as e:
        return blocked(f"package.json is unreadable ({type(e).__name__})")
    name, _, version = declared.partition("@")
    version = version.split("+")[0]                  # corepack's "pnpm@9.1.0+sha512..." form
    rec["declared"] = declared or None
    if declared and name != manager:
        return blocked(f"package.json pins {declared} but the committed lockfile is {lockfile}")
    if not version and manager != "npm":             # npm ships with Node; other managers must be pinned
        return blocked(f"package.json pins no {manager} version (packageManager): the toolchain cannot be verified")
    exe = shutil.which(manager)
    if exe is None:
        return blocked(f"{manager} is not installed on this machine")
    cache.mkdir(parents=True, exist_ok=True)
    assert_no_git_ancestor(cache)
    env = {**scrubbed_env(), "CI": "true", "npm_config_ignore_scripts": "true",
           "npm_config_cache": str(cache / "npm-cache"), "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0"}
    code, out = _run_tool([exe, "--version"], cache, env, 120)       # outside the project: its pin cannot switch it
    installed = (out.strip().splitlines() or [""])[-1].strip()
    rec["installed"] = f"{manager}@{installed}"
    if code != 0 or not installed:
        return blocked(f"{manager} --version failed")
    if version and installed != version:
        return blocked(f"the project pins {manager}@{version}, this machine has {manager}@{installed}")
    argv = install_argv(manager, cache / f"{manager}-store")
    rec["command"] = " ".join([manager, *argv])
    code, out = _run_tool([exe, *argv], snap, env, timeout_s)
    rec.update(exit_code=code, output_tail=out[-1500:])
    if code != 0:
        rec["blocker"] = (f"dependency provisioning failed: {manager} " + ("timed out" if code is None else
                          f"exited {code}") + f" installing {lockfile}: " + " ".join(out.split())[-400:])
        return rec
    left = [l for l in _git(["status", "--porcelain", "--untracked-files=normal"], cwd=snap).stdout.splitlines() if l]
    if left:
        return blocked("the install changed the commit under verification or left files the project does not "
                       f"ignore: {left[:5]}")
    rec["ok"] = True
    return rec


def verification_contract(plan, cfg: ProjectConfig, base: str, target: str, changed: list[str]) -> TaskContract:
    """The canonical task contract (planning.contract_for) pinned to base..target for review. Raises ValueError when
    the canonical task cannot be verified (e.g. no documented check command)."""
    from .planning import contract_for
    from .reviewer import is_instruction_file
    c = contract_for(plan, cfg, base, list(plan.allowed_paths), plan.tests)
    beyond = [f for f in changed if not c.path_allowed(f) and not c.path_protected(f) and not is_instruction_file(f)]
    crit = list(c.acceptance_criteria)
    if beyond:
        crit.append(f"Canonical scope: each of these changed files is required by {c.task_id}'s canonical definition "
                    f"(its task card or the project documents the card references): {', '.join(beyond)}. Cite for each "
                    "file the requirement it serves; a file without one, or a change beyond what the task requires, "
                    "makes this criterion not met.")
    crit += [f"Open owner decision in Jarvis's records (not decided): \"{d['question']}\". Met only if the canonical "
             f"documents show that accepting {c.task_id} does not depend on deciding it (cite where it is deferred) and "
             "the commits implement no answer to it; otherwise not met, and list it in unresolved_human_decisions."
             for d in plan.decisions]
    data = c.model_dump()
    data.update(scope=VERIFY_NOTE.format(base=base[:12], target=target[:12]) + c.scope, acceptance_criteria=crit,
                allowed_paths=list(dict.fromkeys([*c.allowed_paths, *beyond])), blocked_pending_human=[],
                verify_target_commit=target)
    return TaskContract.model_validate(data)


def task_commits(commits: list[dict], task: str, ids: list[str]) -> tuple[list[dict], list[dict], Optional[str]]:
    """Split the owner's external commits (oldest first, each {sha, subject, tasks}: the roadmap task ids its message
    names) into `task`'s contiguous range and the later tasks' commits, so successive tasks committed outside Jarvis
    are verified one by one and never mixed. The range ends before the first commit naming a task later in the
    roadmap; commits naming no task stay in it (a message is no evidence: the Reviewer judges the content). Returns
    (range, later, problem): a commit naming this task and a later one, or this task named again after a later one,
    cannot be separated without mixing tasks, so the owner must say which work belongs where."""
    order = {t: i for i, t in enumerate(ids)}
    mine_at = order.get(task, len(ids))
    later = lambda e: [t for t in e["tasks"] if order.get(t, -1) > mine_at]  # noqa: E731
    k = next((i for i, e in enumerate(commits) if later(e)), len(commits))
    mine, rest = commits[:k], commits[k:]
    problem = None
    if rest and task in rest[0]["tasks"]:
        problem = (f"{rest[0]['sha'][:7]} commit'i hem {task} hem {', '.join(later(rest[0]))} görevini anıyor; bu "
                   "commit'i görevlere ayıramam")
    elif any(task in e["tasks"] for e in rest):
        e = next(e for e in rest if task in e["tasks"])
        problem = (f"{task}'i anan {e['sha'][:7]} commit'i, {', '.join(later(rest[0]))} görevinin commit'inden "
                   f"({rest[0]['sha'][:7]}) sonra geliyor; görevlerin commit'leri iç içe")
    return mine, rest, problem


def later_commits_problem(repo: Path, target: str, head: str, task: str, ids: list[str]) -> Optional[str]:
    """Drift before a verification run starts. The live HEAD may be ahead of the commit under verification only by
    commits of LATER roadmap tasks (verified separately, in order); a new commit that may still belong to this task,
    or a target no longer in the history, means the pinned range is no longer this task's complete work."""
    import re
    from .planning import TASK_ID
    if head == target:
        return None
    if not is_ancestor(repo, target, head):
        return (f"repository drift: HEAD is {head[:12]} and the commit under verification {target[:12]} is not in its "
                "history")
    out = _git(["log", "--reverse", "--format=%H%x1f%s%x1f%b%x1e", f"{target}..{head}"], cwd=repo).stdout
    commits = []
    for entry in (e.strip() for e in out.split("\x1e") if e.strip()):
        sha, subject, body = (entry.split("\x1f") + ["", ""])[:3]
        commits.append({"sha": sha, "subject": subject, "tasks": [t for t in dict.fromkeys(
            re.findall(TASK_ID, f"{subject}\n{body}")) if t in ids]})
    mine, _, problem = task_commits(commits, task, ids)
    if mine or problem:
        return (f"repository drift: HEAD is {head[:12]}; {len(mine) or 'some'} newer commit(s) after {target[:12]} may "
                f"still belong to {task}, so the pinned range would not be its complete work")
    return None


def find_verification(conn: sqlite3.Connection, project: str, task_id: str, target: str) -> Optional[sqlite3.Row]:
    """The newest verification run of this task pinned to exactly `target`."""
    for r in conn.execute("SELECT * FROM task_runs WHERE project = ? AND task_id = ? AND kind = 'verify' "
                          "ORDER BY created_at DESC", (project, task_id)).fetchall():
        c = load_contract(conn, r["contract_sha256"])
        if c is not None and c.verify_target_commit == target:
            return r
    return None


def acceptance_scope(task_run_id: str, target: str) -> str:
    return f"{task_run_id}:{target}"


def accept(conn: sqlite3.Connection, task_run_id: str, approval_id: str) -> dict:
    """Record the formal acceptance the owner approved. One transaction; raises VerificationError (nothing changed)
    when anything no longer holds."""
    run = conn.execute("SELECT * FROM task_runs WHERE task_run_id = ?", (task_run_id,)).fetchone()
    if run is None or run["kind"] != "verify":
        raise VerificationError("not a verification run")
    c = load_contract(conn, run["contract_sha256"])
    target, project = c.verify_target_commit, run["project"]
    if not is_ancestor(Path(run["workspace"]), target, "HEAD"):
        raise VerificationError(f"the verified commit {target[:12]} is no longer in the project's history")
    now = datetime.now(timezone.utc).isoformat()
    with transaction(conn):
        a = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        if a is None or a["operation"] != ACCEPT_OPERATION or a["scope"] != acceptance_scope(task_run_id, target) \
                or a["project"] != project:
            raise VerificationError("the approval does not cover this acceptance")
        if a["status"] != "APPROVED" or a["expires_at"] <= now:
            raise VerificationError(f"the approval is {a['status']}" + (" (expired)" if a["expires_at"] <= now else ""))
        if run["status"] != "ACCEPTED" or run["last_decision"] != "PASS":
            raise VerificationError(f"the verification run is {run['status']} ({run['last_decision']}), not a PASS")
        done = conn.execute("SELECT * FROM task_acceptances WHERE project = ? AND task_id = ?",
                            (project, run["task_id"])).fetchone()
        if done is not None:
            raise VerificationError(f"{run['task_id']} is already formally accepted ({done['commit_sha'][:12]})")
        conn.execute("UPDATE approvals SET status = 'USED', used_at = ? WHERE approval_id = ?", (now, approval_id))
        conn.execute("INSERT INTO task_acceptances(project, task_id, commit_sha, base_commit, task_run_id, review_id, "
                     "approval_id, actor, accepted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (project, run["task_id"], target, c.baseline_commit, task_run_id, run["last_review_id"],
                      approval_id, a["answered_by"] or "owner", now))
        conn.execute("UPDATE task_runs SET status = 'COMMITTED', commit_sha = ?, detail = ?, updated_at = ? WHERE "
                     "task_run_id = ? AND status = 'ACCEPTED'",
                     (target, "formally accepted by the owner: external commit verified by the Reviewer", now,
                      task_run_id))
        details = {"task_id": run["task_id"], "commit_sha": target, "base_commit": c.baseline_commit,
                   "task_run_id": task_run_id, "review_id": run["last_review_id"], "approval_id": approval_id,
                   "actor": a["answered_by"]}
        log_event(conn, "approval_used", project, {"approval_id": approval_id, "operation": ACCEPT_OPERATION})
        log_event(conn, "task_accepted", project, details)
    return details
