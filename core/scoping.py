"""Repository scoping for work the owner describes in words (owner requirement, 2026-10-21).

The owner never names files, folders or test commands. When a development request (new work, or a roadmap task
whose card does not ground its paths, checks or criteria) reaches core/remote.py, Jarvis inspects the registered
project's repository itself and proposes the scope for the owner's approval:

  snapshot   a bounded copy of the repository (tracked + untracked-not-ignored files, size-capped, protected files
             withheld, CLAUDE.md/AGENTS.md renamed so they cannot load as instructions; reviewer._copy_workspace)
             in the sandbox, outside every git repository, OS-locked read-only and verified before Claude starts.
  run        one Claude Code run with Read/Grep/Glob only, --restricted, --strict-mcp-config, user settings only,
             no session, JSON-schema output (prompts/scope_review.md): what it understood, the files the change
             needs and why, acceptance criteria, the project's own check commands and the files it inspected; or
             ONE product question when the intended behaviour is genuinely unclear; or the specific blocker.
  validate() deterministic and only ever narrowing: every path must exist in the repository (or be a new file in
             an existing folder), pass remote.path_problems (nothing outside, not the whole repository, .git,
             instruction or protected files), not be generated/vendored, and a glob must cover a small area; test
             commands must be the project's approved commands or its declared test/check scripts
             (planning.check_command); the model's text is scanned for injection (F-B1); a question about files
             or commands is not a product question. What does not survive is reported, never widened.

The result only feeds a TaskContract that still passes the Writer gate, protected paths, ownership and the
single-use start_task approval (core/remote.py, core/task_flow.py). Scoping itself authorizes nothing.
"""
from __future__ import annotations
import fnmatch
import json
import re
import shutil
import sqlite3
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from .accounts import limit_line
from .config import PROMPTS_DIR, SANDBOX_DIR, ProjectConfig
from .evidence import git_ro

MAX_PATHS = 12                      # more than this is not one task: reported, not granted
MAX_AREA_FILES = 40                 # a glob may cover at most this many existing files
MAX_SNAPSHOT_BYTES = 80_000_000
MAX_CLARIFY_ROUNDS = 3
_GENERATED = re.compile(r"(^|/)(node_modules|dist|build|out|coverage|\.git|\.venv|venv|__pycache__|\.next|vendor)(/|$)")
# A question about which files to change or which command to run is the review's own job, never the owner's.
# Product questions that merely mention files ("Hangi dosya türleri yüklenebilsin?") are not matched.
_WHERE = r"(dosya|klas[öo]r|dizin|path|file|folder|director)"
_EDIT = r"(de[ğg]i[şs]|d[üu]zenle|dokun|edit|chang|modif|touch)"
_TECH_QUESTION = re.compile(rf"{_WHERE}\w*\W+(?:\w+\W+){{0,4}}?{_EDIT}|{_EDIT}\w*\W+(?:\w+\W+){{0,3}}?{_WHERE}|"
                            r"(test|komut|command)\w*\W+(?:\w+\W+){0,4}?(çal[ıi][şs]t[ıi]r|run|kullan|use)",
                            re.IGNORECASE)
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["status", "language", "understanding", "paths", "acceptance_criteria", "test_commands", "inspected"],
    "properties": {
        "status": {"type": "string", "enum": ["proposed", "clarify", "blocked"]},
        "language": {"type": "string", "enum": ["tr", "en"]},
        "understanding": {"type": "string"},
        "title": {"type": ["string", "null"]},
        "paths": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["path", "why"],
            "properties": {"path": {"type": "string"}, "why": {"type": "string"}}}},
        "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
        "test_commands": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["command", "source"],
            "properties": {"command": {"type": "string"}, "source": {"type": "string"}}}},
        "inspected": {"type": "array", "items": {"type": "string"}},
        "question": {"type": ["string", "null"]},
        "blocker": {"type": ["string", "null"]},
    },
}


@dataclass
class Scope:
    status: str                                   # proposed | clarify | blocked | unavailable
    language: str = "tr"
    understanding: str = ""
    title: str = ""
    paths: list[str] = field(default_factory=list)          # validated allowed_paths
    why: dict[str, str] = field(default_factory=dict)
    new_files: list[str] = field(default_factory=list)
    criteria: list[str] = field(default_factory=list)
    tests: list[list[str]] = field(default_factory=list)
    test_basis: Optional[str] = None
    inspected: list[str] = field(default_factory=list)
    question: Optional[str] = None
    blocker: Optional[str] = None
    dropped: list[str] = field(default_factory=list)        # "path: reason" / "command: reason"
    retry: bool = False                                     # unavailable: a run failed (not a reported limit)
    run_id: Optional[str] = None
    profile: Optional[str] = None
    raw: Optional[dict] = None                              # the model's output, re-validated on every use

    def to_json(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------- deterministic validation

class _Protected:
    def __init__(self, globs: list[str]):
        self.globs = globs

    def path_protected(self, rel: str) -> bool:
        rel = rel.replace("\\", "/")
        return any(fnmatch.fnmatchcase(rel, g) for g in self.globs)


def repo_files(repo: Path) -> list[str]:
    out = git_ro(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    return sorted({f for f in out.split("\0") if f})


def _norm(p: str) -> str:
    p = p.strip().strip("`'\"").replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.rstrip("/") if not p.endswith("/*") else p


def check_path(p: str, repo: Path, files: list[str], protected: list[str]) -> tuple[Optional[str], Optional[str], bool]:
    """(allowed path, refusal reason, new file). Never wider than what the model named."""
    from .remote import path_problems
    n = _norm(p)
    if not n:
        return None, "boş yol", False
    problems = path_problems([n], protected)
    if problems:
        return None, problems[0].split(": ", 1)[-1], False
    if _GENERATED.search(n):
        return None, "üretilmiş/dış bağımlılık klasörü", False
    if "*" in n or "?" in n or "[" in n:
        fixed = re.split(r"[*?\[]", n)[0].rsplit("/", 1)[0]
        if not fixed or not (repo / fixed).is_dir():
            return None, "geniş veya var olmayan bir klasör deseni", False
        hits = [f for f in files if fnmatch.fnmatchcase(f, n)]
        if not hits:
            return None, "depoda eşleşen dosya yok", False
        if len(hits) > MAX_AREA_FILES:
            return None, f"çok geniş alan ({len(hits)} dosya)", False
        return n, None, False
    target = repo / n
    if target.is_file():
        return n, None, False
    if target.is_dir():
        hits = [f for f in files if f.startswith(n + "/")]
        if len(hits) > MAX_AREA_FILES:
            return None, f"çok geniş klasör ({len(hits)} dosya)", False
        return (n + "/*", None, False) if hits else (None, "boş klasör", False)
    parent = target.parent
    if not re.search(r"\.[A-Za-z0-9]{1,8}$", n):
        return None, "depoda yok", False
    if parent != repo and not parent.is_dir():
        return None, "depoda yok ve klasörü de yok", False
    return n, None, True


def _source_ok(source: str, repo: Path) -> bool:
    """The command was found in a file that exists in the repository (instruction files are renamed in the
    snapshot)."""
    s = _norm(source.split("#")[0].split()[0]) if source.strip() else ""
    if not s or ".." in s.split("/"):
        return False
    return (repo / s.removesuffix(".snapshot.txt")).is_file()


def validate(raw: dict, cfg: ProjectConfig, need: list[str], may_ask: bool, extra_protected: list[str] = ()) -> Scope:
    from .injection import scan_json
    from .planning import _scripts, check_command
    repo = Path(cfg.repo_path)
    s = Scope(status=raw.get("status") if raw.get("status") in ("proposed", "clarify", "blocked") else "blocked",
              language="en" if raw.get("language") == "en" else "tr",
              understanding=str(raw.get("understanding") or "")[:600], title=str(raw.get("title") or "")[:80],
              inspected=[str(x)[:200] for x in (raw.get("inspected") or [])][:40],
              question=(raw.get("question") or None), blocker=(raw.get("blocker") or None), raw=raw)
    en = s.language == "en"
    if scan_json("scope_review", raw).suspected:
        return Scope("blocked", s.language, blocker=(
            "the repository review's output contains instruction-like text (possible prompt injection); it needs a "
            "local review" if en else "depo incelemesinin çıktısında talimat enjeksiyonu şüphesi var; yerel inceleme "
            "gerekir"), raw=raw)
    if s.status == "clarify":
        q = (s.question or "").strip()
        if q and may_ask and not _TECH_QUESTION.search(q):
            s.question = q[:500]
            return s
        s.status, s.question = "blocked", None
        s.blocker = s.blocker or ("I could not settle the scope from the repository." if en else
                                  "Depodan kapsamı netleştiremedim.")
    if s.status == "blocked":
        s.blocker = str(s.blocker or ("no reason given" if en else "neden belirtilmedi"))[:600]
        return s
    protected = list(cfg.protected_files) + list(extra_protected)
    files = repo_files(repo)
    if "paths" in need:
        for item in raw.get("paths") or []:
            path, why = str(item.get("path") or ""), str(item.get("why") or "")[:200]
            ok, reason, new = check_path(path, repo, files, protected)
            if ok is None:
                s.dropped.append(f"{path[:120]}: {reason}")
            elif ok not in s.paths:
                s.paths.append(ok)
                s.why[ok] = why
                if new:
                    s.new_files.append(ok)
        if len(s.paths) > MAX_PATHS:
            return Scope("blocked", s.language, s.understanding, dropped=s.dropped, raw=raw, blocker=(
                f"the work touches {len(s.paths)} files/areas; that is more than one reviewable task. Tell me which "
                "part to start with" if en else f"İş {len(s.paths)} dosya/alana yayılıyor; bu tek bir incelenebilir "
                "görevden büyük. Hangi kısmından başlayalım?"))
        if not s.paths:
            return Scope("blocked", s.language, s.understanding, dropped=s.dropped, raw=raw, blocker=(
                "none of the places the repository review found can be changed safely" if en else
                "depo incelemesinin bulduğu yerlerin hiçbiri güvenle değiştirilebilir değil") +
                (f" ({'; '.join(s.dropped[:5])})" if s.dropped else ""))
    if "tests" in need:
        if cfg.default_test_commands:
            s.tests = [list(c) for c in cfg.default_test_commands]
            s.test_basis = "proje kaydındaki onaylı test komutları"
        else:
            scripts, srcs = _scripts(repo), []
            for item in raw.get("test_commands") or []:
                cmd, src = str(item.get("command") or ""), str(item.get("source") or "")
                argv = check_command(cmd, scripts) if _source_ok(src, repo) else None
                if argv is None:
                    s.dropped.append(f"{cmd[:120]}: projenin belgelenmiş bir test/kontrol komutu değil")
                elif argv not in s.tests:
                    s.tests.append(argv)
                    srcs.append(src.split("#")[0][:80])
            s.test_basis = f"projenin kendi kontrol komutları ({', '.join(dict.fromkeys(srcs))})" if s.tests else None
        if not s.tests:
            return Scope("blocked", s.language, s.understanding, paths=s.paths, why=s.why, dropped=s.dropped, raw=raw,
                         blocker=("the project documents no test or check command Jarvis may run (no approved command "
                                  "in its registry, no test/check script in package.json, no documented unittest/"
                                  "pytest run), so a change could not be verified" if en else
                                  "projede Jarvis'in çalıştırabileceği belgelenmiş bir test/kontrol komutu yok "
                                  "(proje kaydında onaylı komut, package.json'da test/check betiği ya da belgelenmiş "
                                  "unittest/pytest çalıştırması bulunmuyor); değişiklik doğrulanamaz"))
    if "criteria" in need:
        s.criteria = [str(c).strip()[:300] for c in raw.get("acceptance_criteria") or [] if str(c).strip()][:10]
    return s


# ---------------------------------------------------------------- the read-only Claude run

def claude_scoper(profiles: Callable[[], dict], order: tuple[str, ...] = ("primary", "secondary"),
                  model: Optional[str] = "sonnet", timeout_s: int = 420, command: Optional[list[str]] = None,
                  registered_repos: Optional[list[Path]] = None, runs_dir: Optional[Path] = None,
                  work_root: Optional[Path] = None) -> Callable[[sqlite3.Connection, ProjectConfig, dict], Scope]:
    """scope(conn, cfg, brief) -> Scope. `brief`: {mode: new|roadmap, request, task_card, need, may_ask,
    clarifications, owner_named_paths, extra_protected}. One run on the first available profile."""
    def scope(conn: sqlite3.Connection, cfg: ProjectConfig, brief: dict) -> Scope:
        from . import claude_cli as cc
        from . import sandbox
        from .guards import assert_no_git_ancestor
        from .planning import _instruction_commands, _scripts
        from .reviewer import REVIEWER_DENY, REVIEWER_TOOLS, _copy_workspace
        profs, waits = profiles(), []
        usable = []
        for name in order:
            if name not in profs:
                continue
            a = cc.profile_availability(conn, name)
            if a.available:
                usable.append(name)
            else:
                waits.append(limit_line(a, profs))
        if not usable:
            return Scope("unavailable", blocker="; ".join(waits) or "yapılandırılmış Claude profili yok")
        repo = Path(cfg.repo_path)
        need = list(brief.get("need") or ["paths", "tests", "criteria"])
        cmds, cmd_src = _instruction_commands(repo)
        facts = {"project": {"id": cfg.id, "name": cfg.display_name},
                 "mode": brief.get("mode", "new"), "request": brief.get("request", ""),
                 "task_card": brief.get("task_card"), "need": need, "may_ask": bool(brief.get("may_ask", True)),
                 "clarifications": brief.get("clarifications") or [],
                 "owner_named_paths": brief.get("owner_named_paths") or [],
                 "approved_test_commands": [" ".join(c) for c in cfg.default_test_commands],
                 "declared_package_scripts": sorted(_scripts(repo)),
                 "documented_check_commands": {"source": cmd_src, "commands": cmds[:20]} if cmds else None,
                 "withheld_protected_files": list(cfg.protected_files) + list(brief.get("extra_protected") or [])}
        failures = []
        for name in usable:
            root = (work_root or SANDBOX_DIR / "scope") / uuid.uuid4().hex
            snap = root / "repo"
            snap.mkdir(parents=True)
            try:
                assert_no_git_ancestor(snap)
                notes = _copy_workspace(repo, snap, _Protected(facts["withheld_protected_files"]),
                                        max_total=MAX_SNAPSHOT_BYTES)
                facts["snapshot_notes"] = [n for n in notes if not n.startswith("protected")][:30]
                sandbox.lock_readonly(snap)
                leaks = sandbox.verify_readonly(snap)
                if leaks:
                    return Scope("blocked", blocker=f"salt okunur kilit doğrulanamadı: {leaks[:3]}")
                kw: dict[str, Any] = {} if runs_dir is None else {"runs_dir": runs_dir}
                out = cc.run(conn, cc.RunRequest(
                    project_id=cfg.id, role="reviewer", profile=profs[name], cwd=snap,
                    prompt=json.dumps(facts, ensure_ascii=False), tools=REVIEWER_TOOLS, disallowed_tools=REVIEWER_DENY,
                    restricted=True, persist_session=False, json_schema=SCHEMA, model=model, timeout_s=timeout_s,
                    append_system_prompt=(PROMPTS_DIR / "scope_review.md").read_text(encoding="utf-8"),
                    setting_sources="user"), command=command, registered_repos=registered_repos, **kw)
            finally:
                if snap.exists():
                    sandbox.unlock(snap)
                shutil.rmtree(root, ignore_errors=True)
            if out.ok and isinstance(out.structured_output, dict):
                s = validate(out.structured_output, cfg, need, facts["may_ask"], brief.get("extra_protected") or [])
                s.run_id, s.profile = out.run_id, name
                return s
            failures.append(f"{name}: {out.failure.value if out.failure else '?'}")
        return Scope("unavailable", blocker="; ".join(failures), retry=True)
    return scope


def revalidate(saved: dict, cfg: ProjectConfig) -> Optional[Scope]:
    """A cached run's output checked again against the repository as it is now (it may have changed)."""
    if not saved or not isinstance(saved.get("raw"), dict):
        return None
    s = validate(saved["raw"], cfg, saved.get("need") or ["paths", "tests", "criteria"], saved.get("may_ask", True),
                 saved.get("extra_protected") or [])
    s.run_id, s.profile = saved.get("run_id"), saved.get("profile")
    return s
