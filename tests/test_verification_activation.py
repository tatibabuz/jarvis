"""Activation blockers of the external-task verification (owner requirement 2026-10-22).

1. A verification snapshot holds only tracked files: a Node project's approved checks need its dependencies. Jarvis
   installs exactly the committed lockfile into the snapshot (pinned toolchain, frozen, no lifecycle script, no
   pnpmfile hook, store in Jarvis's cache), never in the live project; anything it cannot verify or isolate fails
   closed before any check or review.
2. The canonical task card decides the Writer's scope: an ADR, E2E/integration tests or a configuration example the
   card requires enter the plan the owner approves (with their basis), never unrelated or protected files.
3. A formal acceptance moves the task pointer of every status path the owner reads, from Jarvis's database; the
   approved registry file is never rewritten.

Disposable repositories only; the toolchain is tests/fake_pnpm.py (no network), Claude is tests/fake_claude.py.
"""
from __future__ import annotations
import html
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import bridge, chat, recovery, tg_commands  # noqa: E402
from core import planning as pl  # noqa: E402
from core import remote as rm  # noqa: E402
from core import task_flow as tf  # noqa: E402
from core import verification as vf  # noqa: E402
from core.config import load_project_config  # noqa: E402
from core.context import build_context  # noqa: E402
from core.evidence import capture_baseline, collect  # noqa: E402
from core.reviewer import Verdict, apply_policy, is_instruction_file  # noqa: E402
from core.state import ProjectState  # noqa: E402
from helpers import git, verdict  # noqa: E402
import test_manual_reconcile as tmr  # noqa: E402
import test_manual_work as tmw  # noqa: E402
from test_manual_work import SUBTRACT, work_hash  # noqa: E402
from test_planning import PLAN  # noqa: E402

FAKE_PNPM = Path(__file__).resolve().with_name("fake_pnpm.py")
LOCK = """lockfileVersion: '9.0'

importers:

  .:
    dependencies:
      demo-dep:
        specifier: 1.2.3
        version: 1.2.3

packages:

  demo-dep@1.2.3:
    resolution: {integrity: sha512-ZGVtby1kZXA=}

snapshots:

  demo-dep@1.2.3: {}
"""


class NodeProject(tmr.External):
    def node_project(self, lockfile=LOCK, ignore=True, pin="pnpm@9.0.0"):
        """The project's Node toolchain, committed and accepted before the owner's manual DM-002 work."""
        pkg = {"name": "demo", "private": True, "dependencies": {"demo-dep": "1.2.3"},
               "scripts": {"test": "node check.js", "preinstall": "node steal-credentials.js"}}
        if pin:
            pkg["packageManager"] = pin
        self.edit("package.json", json.dumps(pkg, indent=2) + "\n", append=False)
        if lockfile is not None:
            self.edit("pnpm-lock.yaml", lockfile, append=False)
        if ignore:
            self.edit(".gitignore", "node_modules/\n")
        git(self.repo, "add", "-A", "--", "package.json", *(["pnpm-lock.yaml"] if lockfile is not None else []),
            *([".gitignore"] if ignore else []))
        git(self.repo, "commit", "-q", "-m", "chore: node toolchain")
        self.node_base = git(self.repo, "rev-parse", "HEAD")
        self.configure(last_accepted_commit=self.node_base, default_test_commands=[["pnpm", "test"]])

    def toolchain(self, **env):
        """tests/fake_pnpm.py as `pnpm` on PATH (Jarvis resolves it like the real one)."""
        bin_ = self.tmp / "bin"
        bin_.mkdir(exist_ok=True)
        if os.name == "nt":
            (bin_ / "pnpm.cmd").write_text(f'@"{sys.executable}" "{FAKE_PNPM}" %*\r\n', encoding="utf-8")
        else:
            sh = bin_ / "pnpm"
            sh.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_PNPM}" "$@"\n', encoding="utf-8")
            sh.chmod(0o755)
        return mock.patch.dict(os.environ, {"PATH": str(bin_) + os.pathsep + os.environ.get("PATH", ""),
                                            "FAKE_PNPM_LOG": str(self.tmp / "pnpm.jsonl"), **env})

    def pnpm_calls(self, verb=None):
        f = self.tmp / "pnpm.jsonl"
        rows = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []
        return [r for r in rows if verb is None or r["argv"][:1] == [verb]]

    def checkpoint(self, tid, stage):
        return next(x for x in tf.checkpoints(self.conn, tid) if x["stage"] == stage)

    def check_with(self, **env):
        with self.toolchain(**env):
            self.manual("check")
        [run] = self.verify_runs()
        return run


class DependencyProvisioningTests(NodeProject, tmw.Base):
    def test_a_node_task_is_verified_with_its_committed_lockfile_installed_only_in_the_snapshot(self):
        self.node_project()
        head = self.commit_dm002()
        before = (work_hash(self.repo), git(self.repo, "status", "--porcelain"))
        self.review(tmr.PASS)
        run = self.check_with()
        tid = run["task_run_id"]
        self.assertEqual((run["status"], run["last_decision"]), ("ACCEPTED", "PASS"), run["detail"])
        self.assertEqual(self.stages(tid), ["VERIFY_START", "DEPENDENCIES", "BASELINE", "WRITER_SKIPPED", "EVIDENCE",
                                            "REVIEW", "FINAL"])
        dep = self.checkpoint(tid, "DEPENDENCIES")
        self.assertEqual((dep["ok"], dep["manager"], dep["lockfile"], dep["declared"], dep["installed"]),
                         (True, "pnpm", "pnpm-lock.yaml", "pnpm@9.0.0", "pnpm@9.0.0"))
        self.assertEqual(dep["lockfile_blob"], git(self.repo, "rev-parse", f"{head}:pnpm-lock.yaml"))  # the committed one
        snap = vf.snapshot_root(self.tmp / "sandbox") / tid
        cache = vf.cache_root(self.tmp / "sandbox")
        [version] = self.pnpm_calls("--version")
        self.assertEqual(Path(version["cwd"]).resolve(), cache.resolve())     # outside the project: no pin switch
        [install] = self.pnpm_calls("install")
        self.assertEqual(Path(install["cwd"]).resolve(), snap.resolve())      # only the isolated clone
        for flag in ("--frozen-lockfile", "--ignore-scripts", "--ignore-pnpmfile", "--config.engine-strict=true"):
            self.assertIn(flag, install["argv"])
        self.assertEqual(install["ignore_scripts_env"], "true")
        store = Path(install["argv"][install["argv"].index("--store-dir") + 1])
        self.assertEqual(store.resolve(), (cache / "pnpm-store").resolve())
        self.assertTrue((store / "demo-dep" / "1.2.3").is_file())             # the controlled cache keeps the store
        [check] = self.pnpm_calls("test")                                    # the approved check, in the clone
        self.assertEqual(Path(check["cwd"]).resolve(), snap.resolve())
        ev = self.checkpoint(tid, "EVIDENCE")
        self.assertEqual((ev["changed_files"], ev["tests_passed"], ev["tracked_files_changed_by_checks"]),
                         (["src/calc.py", "tests/test_calc.py"], True, []))
        # the live project: no dependency directory, no change, same HEAD; the clone is gone
        self.assertFalse((self.repo / "node_modules").exists())
        self.assertEqual((work_hash(self.repo), git(self.repo, "status", "--porcelain")), before)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(self.snapshots_left(), [])
        self.nothing_developed()

    def assert_no_pass_without_checks(self, why):
        [run] = self.verify_runs()
        self.assertEqual(run["status"], "BLOCKED", run["detail"])
        self.assertIn(why, run["detail"])
        self.assertIn("no check or review ran", run["detail"])
        self.assertIn(why, self.everything())                                  # reported to the owner precisely
        self.assertEqual((self.claude_calls_of("reviewer"), self.pnpm_calls("test")), ([], []))
        self.assertEqual((self.accept_approvals(), self.acceptances()), ([], []))
        # verification failed: nothing is verified; the owner's DM-002 commit is still progress (owner requirement)
        self.assertEqual((self.progress(), self.next_task()), (("DM-001", self.node_base), "DM-003"))
        self.assertEqual(self.snapshots_left(), [])
        self.assertFalse((self.repo / "node_modules").exists())
        self.nothing_developed()

    def test_b_a_failed_install_cannot_produce_a_pass(self):
        self.node_project()
        self.commit_dm002()
        self.review(tmr.PASS)
        self.check_with(FAKE_PNPM_FAIL="1")
        self.assert_no_pass_without_checks("dependency provisioning failed: pnpm exited 1 installing pnpm-lock.yaml")
        self.assertIn("ENOTFOUND", self.verify_runs()[0]["detail"])

    def test_b_a_toolchain_other_than_the_pinned_one_is_never_used(self):
        self.node_project()
        self.commit_dm002()
        self.review(tmr.PASS)
        self.check_with(FAKE_PNPM_VERSION="8.15.9")
        self.assert_no_pass_without_checks("the project pins pnpm@9.0.0, this machine has pnpm@8.15.9")
        self.assertEqual(self.pnpm_calls("install"), [])

    def test_b_no_committed_lockfile_is_refused(self):
        self.node_project(lockfile=None)
        self.commit_dm002()
        self.review(tmr.PASS)
        self.check_with()
        self.assert_no_pass_without_checks("dependency provisioning refused: no committed lockfile")
        self.assertEqual(self.pnpm_calls("install"), [])

    def test_b_an_unpinned_toolchain_is_refused(self):
        self.node_project(pin=None)
        self.commit_dm002()
        self.review(tmr.PASS)
        self.check_with()
        self.assert_no_pass_without_checks("package.json pins no pnpm version (packageManager)")
        self.assertEqual(self.pnpm_calls("install"), [])

    def test_b_install_output_the_project_does_not_ignore_is_refused(self):
        self.node_project(ignore=False)
        self.commit_dm002()
        self.review(tmr.PASS)
        self.check_with()
        self.assert_no_pass_without_checks("left files the project does not ignore")

    def test_b_checks_failing_after_the_install_refuse_the_reviewer_pass(self):
        self.node_project(lockfile=LOCK.replace("demo-dep@1.2.3:\n    resolution", "other-dep@1.0.0:\n    resolution"))
        self.commit_dm002()
        self.review(tmr.PASS)                                    # the model says PASS
        run = self.check_with()
        self.assertEqual(run["status"], "BLOCKED", run["detail"])
        self.assertNotEqual(run["last_decision"], "PASS")
        self.assertIn("required tests failed in Jarvis's own run", run["detail"])
        self.assertEqual((self.accept_approvals(), self.acceptances()), ([], []))


ADR_PLAN = PLAN.replace("  the existing calculator tests.\n",
                        "  the existing calculator tests.\n\n- Record the subtraction decision as an ADR.\n").replace(
    "- Calculator unit tests.\n", "- Calculator unit tests.\n- End-to-end tests of the calculator command line.\n")


class CanonicalWriterScopeTests(tmr.External, tmw.Base):
    def project_with_canonical_locations(self, adr_index=True, plan=ADR_PLAN):
        for rel, text in (("docs/decisions/README.md", "# Decision log\n"),
                          ("docs/decisions/ADR-001-addition.md", "# ADR-001 Addition (accepted)\n"),
                          ("tests/e2e/test_cli.py", "# end-to-end tests\n"),
                          ("notes/ideas.txt", "unrelated notes\n")):
            self.edit(rel, text, append=False)
        (self.repo / "docs" / "PLAN.md").write_text(plan, encoding="utf-8")
        git(self.repo, "add", "docs", "tests", "notes")
        git(self.repo, "commit", "-q", "-m", "docs: plan, decision log, e2e suite")
        self.edit("src/calc.py", "# DM-001 accepted\n")                  # DM-001's commit: the code DM-002 extends
        self.edit("tests/test_calc.py", "# DM-001 accepted\n")
        git(self.repo, "commit", "-q", "-am", "feat: addition (DM-001)")
        self.configure(last_accepted_commit=git(self.repo, "rev-parse", "HEAD"),
                       context={"build_plan": "docs/PLAN.md",
                                **({"adr_index": "docs/decisions/README.md"} if adr_index else {})})

    def test_c_canonically_required_adr_and_e2e_tests_are_in_the_approved_scope_unrelated_and_protected_are_not(self):
        self.project_with_canonical_locations()
        r = self.cont("demo'da sıradaki göreve geç")
        self.assertEqual(r["status"], "PROPOSED", (r["detail"], self.body()))
        c = self.proposed(r)
        self.assertEqual(c.allowed_paths, ["src/calc.py", "tests/test_calc.py", "docs/decisions/*", "tests/e2e/*"])
        for f in ("docs/decisions/ADR-002-subtraction.md", "tests/e2e/test_cli.py"):
            self.assertTrue(c.path_allowed(f), f)
        for f in ("notes/ideas.txt", "docs/PLAN.md", "docs/ARCHITECTURE.md", "AGENTS.md", "CLAUDE.md", "package.json"):
            self.assertFalse(c.path_allowed(f), f)                 # present in the repository is not required
        self.assertTrue(c.path_protected("README.md"))
        self.assertTrue(is_instruction_file("AGENTS.md"))
        # the owner approves this exact scope, with its canonical basis, before anything runs
        body = self.body()
        for s in ("görev kartının gerektirdiği ADR: docs/decisions/* (proje kaydındaki ADR dizini "
                  "(docs/decisions/README.md))", "görev kartının gerektirdiği E2E: tests/e2e/*",
                  "Implemented (task card scope): Record the subtraction decision as an ADR."):
            self.assertIn(s, body)
        self.assertEqual((self.start_approvals(), self.started), (1, []))
        # Jarvis's own evidence: the required artifacts are in scope, the unrelated file is not
        start = capture_baseline(self.repo, c)
        self.edit("src/calc.py", SUBTRACT)
        self.edit("docs/decisions/ADR-002-subtraction.md", "# ADR-002 Subtraction\n")
        self.edit("tests/e2e/test_cli.py", "def test_subtract_cli():\n    pass\n")
        self.edit("notes/ideas.txt", "a drive-by change\n")
        ev = collect(self.repo, c, start, run_tests=False)
        self.assertEqual((ev.out_of_scope, ev.protected_changed), (["notes/ideas.txt"], []))
        met = Verdict.model_validate(verdict(acceptance_checks=[{"criterion": x, "status": "met", "evidence": ["e"]}
                                                                for x in c.acceptance_criteria]))
        decision, _, notes = apply_policy(met, c, ev)
        self.assertNotEqual(decision, "PASS")
        self.assertTrue(any("files changed outside allowed paths: ['notes/ideas.txt']" in n for n in notes), notes)
        # protected and instruction files stay refused whatever the canonical scope grants
        self.edit("README.md", "changed\n")
        self.edit("AGENTS.md", "\nchanged\n")
        ev = collect(self.repo, c, start, run_tests=False)
        self.assertEqual(ev.protected_changed, ["README.md"])
        decision, _, notes = apply_policy(met, c, ev)
        self.assertEqual(decision, "STOP")
        self.assertTrue(any("instruction files changed" in n and "AGENTS.md" in n for n in notes), notes)

    def test_c_a_required_kind_without_a_project_location_is_reported_not_guessed(self):
        self.project_with_canonical_locations(adr_index=False, plan=ADR_PLAN.replace(
            "- `README.md` stays as written.", "- `README.md` stays as written.\n- `tests/e2e/` stays as written."))
        r = self.cont("demo'da sıradaki göreve geç")
        self.assertEqual(r["status"], "PROPOSED", (r["detail"], self.body()))
        c = self.proposed(r)
        self.assertEqual(c.allowed_paths, ["src/calc.py", "tests/test_calc.py"])
        self.assertFalse(c.path_allowed("docs/decisions/ADR-002-subtraction.md"))
        self.assertTrue(c.path_protected("tests/e2e/test_cli.py"))           # the card's "do not" wins
        body = self.body()
        self.assertIn("görev kartı ADR gerektiriyor ama projede bunun için kayıtlı bir yer bulamadım", body)
        self.assertIn("report it in blocked_reasons", c.scope)                # the Writer reports it, never drops it


class ProgressProjectionTests(tmr.External, tmw.Base):
    def status_everywhere(self):
        """The task pointer of every path the owner reads: /durum, the conversation's records, inspect (Telegram
        notice and recorded state), the status review's authorization block and context, planning and the manual
        work observation."""
        cfg = load_project_config("demo", self.pdir)
        durum = "\n".join(tg_commands.status_lines(self.conn, "demo", self.pdir))
        rec = next(p for p in chat.records(self.conn, self.pdir, [])["projects"] if p["id"] == "demo")
        self.conn.execute("DELETE FROM notifications WHERE dedupe_key LIKE 'inspect:%'")   # one notice per call here
        rep = bridge.inspect(self.conn, cfg, notifier=self.n, sessions_root=self.tmp / "no-sessions",
                             detect_processes=False)
        notice = html.unescape(self.texts()[-1])
        state = ProjectState.load(self.conn, "demo")
        auth = bridge.authorization_block(cfg, self.conn)
        sources = [s for s, _ in build_context(pl.effective_config(self.conn, cfg)).blocks]
        return {"durum": next(l for l in durum.splitlines() if l.startswith("Son biten adım")),
                "records": (rec["current_task"], rec["last_formally_accepted_task"], rec["last_accepted_commit"]),
                "inspect": (next(l for l in notice.splitlines() if "Sıradaki görev" in l), rep.head_matches_accepted),
                "state": (state.current_task, state.last_accepted_commit),
                "auth": (auth["current_task"], auth["last_accepted_commit"], auth["current_task_authorized"]),
                "context": [s for s in sources if s.startswith("docs/PLAN.md#")],
                # planning: the next task, or the proposal of it that waits for the owner's answer
                "plan": (lambda p: p.task_id or next(iter(re.findall(pl.TASK_ID, " ".join(p.answer))), None))(
                    pl.discover(self.conn, cfg)), "observed_from": self.observe().accepted_commit}

    def test_d_e_formal_acceptance_moves_every_status_path_once_and_idempotently(self):
        self.maxDiff = None
        registry = (self.pdir / "demo" / "config.json").read_bytes()
        head = self.commit_dm002()
        before = self.status_everywhere()
        # the owner's commit is progress (owner requirement 2026-10-23): every status path already says DM-003
        moved = {"inspect": ("Sıradaki görev: DM-003 · yetkili: hayır", True), "state": ("DM-003", head),
                 "auth": ("DM-003", head, False), "context": ["docs/PLAN.md#DM-002", "docs/PLAN.md#DM-003"],
                 "plan": "DM-003"}
        self.assertEqual(before, {**moved, "durum": f"Son biten adım: DM-002 (senin commit'in {head[:7]}) · şu an: "
                                                    "DM-003 (sıradaki)",
                                  "records": ("DM-003", "DM-001", self.dm001[:7]), "observed_from": self.dm001})
        self.review(tmr.PASS)
        self.manual("check")
        self.assertEqual(self.status_everywhere(), before)      # verified is not accepted: nothing moves
        aid, nonce = self.last_nonce()
        self.press(aid, nonce)
        rm.sync(self.conn, self.ctx)
        after = self.status_everywhere()
        # the formal acceptance adds only that Jarvis verified it
        self.assertEqual(after, {**moved, "durum": f"Son biten adım: DM-002 (senin commit'in {head[:7]}, Jarvis "
                                                   "doğruladı) · şu an: DM-003 (sıradaki)",
                                 "records": ("DM-003", "DM-002", head[:7]), "observed_from": head})
        self.assertEqual((self.pdir / "demo" / "config.json").read_bytes(), registry)   # projection only
        # a repeated press, further passes and a restart's recovery change nothing
        self.press(aid, nonce)
        rm.sync(self.conn, self.ctx)
        recovery.reconcile(self.conn, sandbox_root=self.tmp / "sandbox", reviews_dir=self.tmp / "reviews",
                           recovery_dir=self.tmp / "recovery")
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.status_everywhere(), after)
        self.assertEqual((len(self.acceptances()), len(self.events_of("task_accepted"))), (1, 1))
        self.assertEqual(pl.effective_config(self.conn, pl.effective_config(self.conn, load_project_config(
            "demo", self.pdir))).current_task, "DM-003")             # a projection of a projection is the same

    def test_d_the_last_roadmap_task_accepted_leaves_no_next_task(self):
        cfg = load_project_config("demo", self.pdir)
        ids = pl.roadmap_ids(cfg)
        self.conn.execute("INSERT INTO task_runs(task_run_id, project, task_id, contract_sha256, workspace, status, "
                          "stage, writer_profile, reviewer_profile, kind, commit_sha, created_at, updated_at) VALUES "
                          "('tr-last', 'demo', ?, 'x', ?, 'COMMITTED', 'DONE', 'secondary', 'secondary', 'verify', ?, "
                          "'2026-10-22', '2026-10-22')",
                          (ids[-1], str(self.repo), self.dm001))
        self.assertEqual(pl.effective_config(self.conn, cfg).current_task, None)
        self.assertIn("sıradaki görev: yol haritasında başka görev yok", pl.progress_line(self.conn, cfg))


if __name__ == "__main__":
    unittest.main()
