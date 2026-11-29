"""Independent acceptance evidence, collected by Jarvis (never taken from the Writer's word).

- Git facts are read with read-only commands (`--no-optional-locks`, so even `git status`
  does not refresh the index of the target repository).
- Required tests are executed by Jarvis itself from the task contract, with a scrubbed
  environment and a wall-clock timeout that kills the process tree.
- Scope is checked deterministically: files changed outside `allowed_paths`, protected files
  whose hash changed, and commits added on top of the baseline.
"""
from __future__ import annotations
import contextvars
import hashlib
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

from .procs import NO_WINDOW
from .redact import redact
from .task_contract import TaskContract

# (step, total, argv) -> None while a caller reports what it is doing (core/activity.during); None otherwise
TEST_PROGRESS: contextvars.ContextVar = contextvars.ContextVar("jarvis_test_progress", default=None)

MAX_DIFF_CHARS = 400_000
MAX_TEST_OUTPUT_CHARS = 20_000
MAX_NEW_FILE_CHARS = 40_000


def git_ro(repo: Path, *args: str, timeout: int = 60, check: bool = True) -> str:
    r = subprocess.run(["git", "--no-optional-locks", "-c", "core.quotepath=off", *args], cwd=repo,
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                       creationflags=NO_WINDOW)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()[:500]}")
    return r.stdout


def file_sha256(path: Path) -> Optional[str]:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def protected_hashes(repo: Path, contract: TaskContract) -> dict[str, Optional[str]]:
    """Hashes of every file matching protected_paths (tracked or not). Taken at task start."""
    out: dict[str, Optional[str]] = {}
    for g in contract.protected_paths:
        matches = [p for p in repo.glob(g) if p.is_file() and ".git" not in p.relative_to(repo).parts]
        if not matches and not any(c in g for c in "*?["):
            out[g] = None  # a named protected file that does not exist yet must stay absent
        for p in matches:
            out[p.relative_to(repo).as_posix()] = file_sha256(p)
    return out


@dataclass
class TestResult:
    command: list[str]
    exit_code: Optional[int]
    timed_out: bool
    duration_s: float
    output_tail: str
    retried: bool = False           # failed once and was run again (a test that fails now and then)

    @property
    def passed(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


@dataclass
class Evidence:
    repo: str
    baseline_commit: str
    head: str
    branch: str
    status_porcelain: str
    commits_since_baseline: list[str]
    changed_files: list[str]          # tracked changes vs baseline + untracked (not ignored)
    untracked_files: list[str]
    diff: str
    diff_truncated: bool
    out_of_scope: list[str]
    protected_changed: list[str]
    tests: list[TestResult] = field(default_factory=list)
    tests_run: bool = False
    tests_reused: bool = False      # the results of the tests run for the continuation package just before
    test_outputs_removed: list[str] = field(default_factory=list)   # files the test run itself left behind
    tests_quick: bool = False       # only the contract's quick tests ran (the full set runs before acceptance)

    @property
    def tests_passed(self) -> bool:
        return self.tests_run and bool(self.tests) and all(t.passed for t in self.tests)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["tests_passed"] = self.tests_passed
        return d


def run_required_tests(repo: Path, contract: TaskContract, timeout_s: int = 900,
                       removed: Optional[list[str]] = None, quick: bool = False) -> list[TestResult]:
    """Runs the contract's test commands in order. Files the run itself created (untracked, not ignored, absent
    before it and written during it: result reports, screenshots) are removed afterwards and listed in `removed`
    (owner decision 2026-10-24: a test's leftovers are not part of the work, and they made the workspace look
    changed right after its check)."""
    from .claude_cli import kill_tree, scrubbed_env
    try:
        before: Optional[set[str]] = set(_untracked(repo))
    except Exception:  # noqa: BLE001 - not a git workspace: nothing to tell apart, nothing is removed
        before = None
    t0 = time.time()
    try:
        return _run_tests(repo, test_commands(contract, quick), timeout_s, kill_tree, scrubbed_env)
    finally:
        out = _remove_test_outputs(repo, before, t0, contract) if before is not None else []
        if removed is not None:
            removed.extend(out)


def _remove_test_outputs(repo: Path, before: set[str], t0: float, contract: TaskContract) -> list[str]:
    gone = []
    try:
        new = [rel for rel in _untracked(repo) if rel not in before and not contract.path_protected(rel)]
    except Exception:  # noqa: BLE001 - an unreadable status: nothing is removed
        return gone
    for rel in new:
        p = repo / rel
        try:
            if p.is_file() and p.stat().st_mtime >= t0 - 2:          # written during this run, never earlier
                p.unlink()
                gone.append(rel)
                for d in p.parents:                                  # folders the run created, if left empty
                    if d == repo or not d.is_relative_to(repo):
                        break
                    d.rmdir()                                        # only succeeds on an empty folder
        except OSError:
            continue
    return gone


def test_commands(contract: TaskContract, quick: bool = False) -> list[list[str]]:
    """The quick set when asked for and the contract has one; the full required set otherwise."""
    return [list(c) for c in (contract.quick_test_commands if quick and contract.quick_test_commands
                              else contract.required_test_commands)]


def _run_tests(repo: Path, commands: list[list[str]], timeout_s: int, kill_tree, scrubbed_env) -> list[TestResult]:
    results = []
    report = TEST_PROGRESS.get()
    for i, argv in enumerate(commands, 1):
        if report is not None:
            try:
                report(i, len(commands), argv)
            except Exception:  # noqa: BLE001 - progress reporting never stops a test run
                pass
        first = _run_one(repo, argv, timeout_s, kill_tree, scrubbed_env)
        if first.passed or first.timed_out:
            results.append(first)
            continue
        # a failure is run once more: a test that fails now and then must not stop the work by itself (live
        # 2026-10-25: an unrelated browser test saw a stray favicon request once); both outputs are kept
        again = _run_one(repo, argv, timeout_s, kill_tree, scrubbed_env)
        again.retried = True
        if not again.passed:
            again.output_tail = (first.output_tail[-MAX_TEST_OUTPUT_CHARS // 2:] + "\n--- run again ---\n"
                                 + again.output_tail[-MAX_TEST_OUTPUT_CHARS // 2:])
        results.append(again)
    return results


def _run_one(repo: Path, argv: list[str], timeout_s: int, kill_tree, scrubbed_env) -> TestResult:
    exe = shutil.which(argv[0]) or argv[0]
    started = time.monotonic()
    proc = subprocess.Popen([exe, *argv[1:]], cwd=repo, env=scrubbed_env(), stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                            errors="replace", creationflags=NO_WINDOW)
    timed_out = False
    try:
        out, _ = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_tree(proc.pid)
        out, _ = proc.communicate(timeout=30)
    return TestResult(argv, None if timed_out else proc.returncode, timed_out, round(time.monotonic() - started, 3),
                      redact((out or "")[-MAX_TEST_OUTPUT_CHARS:]))


@dataclass
class WorkspaceBaseline:
    """Captured when the task starts: HEAD, protected-file hashes and the untracked files that
    already existed (so pre-existing owner files are not mistaken for Writer changes)."""
    head: str
    protected: dict[str, Optional[str]]
    untracked: dict[str, Optional[str]]

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "WorkspaceBaseline":
        """From a BASELINE checkpoint, which may carry extra keys (e.g. continuation_package_id)."""
        return cls(head=d["head"], protected=d["protected"], untracked=d["untracked"])


def _untracked(repo: Path) -> list[str]:
    return [l for l in git_ro(repo, "ls-files", "--others", "--exclude-standard").splitlines() if l]


def capture_baseline(repo: Path, contract: TaskContract) -> WorkspaceBaseline:
    return WorkspaceBaseline(head=git_ro(repo, "rev-parse", "HEAD").strip(),
                             protected=protected_hashes(repo, contract),
                             untracked={rel: file_sha256(repo / rel) for rel in _untracked(repo)})


def collect(repo: Path, contract: TaskContract, start: WorkspaceBaseline,
            run_tests: bool = True, test_timeout_s: int = 900, quick: bool = False) -> Evidence:
    """`quick`: the contract's quick tests (after a Writer turn, for a continuation); the full set otherwise."""
    base = contract.baseline_commit
    excludes = [f":(exclude,glob){g}" for g in contract.protected_paths]
    head = git_ro(repo, "rev-parse", "HEAD").strip()
    branch = git_ro(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    status = git_ro(repo, "status", "--porcelain", "--untracked-files=all")
    commits = [c for c in git_ro(repo, "rev-list", f"{base}..HEAD").split() if c]
    tracked = [l for l in git_ro(repo, "diff", "--name-only", base, "--").splitlines() if l]
    now_untracked = {rel: file_sha256(repo / rel) for rel in _untracked(repo)}
    untracked = sorted(rel for rel, h in now_untracked.items() if start.untracked.get(rel) != h)
    removed_untracked = sorted(rel for rel in start.untracked if rel not in now_untracked)

    diff = git_ro(repo, "diff", base, "--", ".", *excludes)
    for rel in untracked:
        if contract.path_protected(rel):
            continue  # protected contents never leave the workspace; the hash check flags them
        p = repo / rel
        try:
            body = p.read_text(encoding="utf-8")[:MAX_NEW_FILE_CHARS]
            diff += f"\n--- /dev/null\n+++ b/{rel}  (untracked new/changed file)\n" + \
                    "".join(f"+{l}\n" for l in body.splitlines())
        except (UnicodeDecodeError, OSError):
            diff += f"\n+++ b/{rel}  (untracked binary/unreadable file)\n"
    for rel in removed_untracked:
        diff += f"\n--- a/{rel}  (pre-existing untracked file deleted)\n"
    truncated = len(diff) > MAX_DIFF_CHARS
    diff = redact(diff[:MAX_DIFF_CHARS])

    changed = sorted(set(tracked) | set(untracked) | set(removed_untracked))
    protected_now = protected_hashes(repo, contract)
    protected_changed = sorted(k for k in set(start.protected) | set(protected_now)
                               if start.protected.get(k) != protected_now.get(k))
    out_of_scope = sorted(f for f in changed if not contract.path_allowed(f) and not contract.path_protected(f))

    ev = Evidence(str(repo), base, head, branch, status, commits, changed, untracked, diff, truncated,
                  out_of_scope, protected_changed)
    if run_tests:
        ev.tests = run_required_tests(repo, contract, test_timeout_s, removed=ev.test_outputs_removed,
                                      quick=quick)
        ev.tests_quick = quick and bool(contract.quick_test_commands)
        ev.tests_run = True
    return ev
