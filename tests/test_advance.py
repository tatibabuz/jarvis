"""Phase C6: verified commit workflow, authorized multi-task advancement, multi-project scheduling (G2)
and profile/usage-limit-aware scheduling. Real git commits in disposable repositories; fake Claude.
"""
from __future__ import annotations
import json
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import advance as adv  # noqa: E402
from core import approvals  # noqa: E402
from core import commit_flow as cf  # noqa: E402
from core import limit_wait as lw  # noqa: E402
from core import task_flow as tf  # noqa: E402
from core.ownership import OwnershipState as O  # noqa: E402
from core.state import ProjectState, set_ownership  # noqa: E402
from core.task_contract import TaskContract  # noqa: E402
from helpers import CALC, SUBTRACT_CALC, SUBTRACT_TEST, contract_data, git, make_repo, verdict  # noqa: E402
from test_task_flow import REPORT, Base as FlowBase  # noqa: E402

MUL_CRITERIA = ["src/calc.py defines multiply(a, b) returning a * b",
                "a unit test in tests/test_calc.py covers multiply"]
MUL_CALC = SUBTRACT_CALC + "\n\ndef multiply(a, b):\n    return a * b\n"
MUL_TEST = SUBTRACT_TEST.replace("from calc import add, subtract", "from calc import add, subtract, multiply").replace(
    "        self.assertEqual(subtract(5, 3), 2)\n",
    "        self.assertEqual(subtract(5, 3), 2)\n\n    def test_multiply(self):\n        self.assertEqual(multiply(3, 4), 12)\n")
T1 = {"writes": {"src/calc.py": SUBTRACT_CALC, "tests/test_calc.py": SUBTRACT_TEST}, "report": REPORT}
T2 = {"writes": {"src/calc.py": MUL_CALC, "tests/test_calc.py": MUL_TEST}, "report": REPORT}


def mul_verdict(**over):
    v = verdict(**over)
    v["acceptance_checks"] = [{"criterion": c, "status": "met", "evidence": ["repo/src/calc.py: multiply"]}
                              for c in MUL_CRITERIA]
    return v


def identity(repo: Path) -> None:  # disposable fixture only: commits need an author
    git(repo, "config", "user.name", "Fixture Owner")
    git(repo, "config", "user.email", "owner@example.invalid")


class Base(FlowBase):
    def setUp(self):
        super().setUp()
        identity(self.repo)
        self.profiles = {"primary": self.writer, "secondary": self.reviewer}
        self.settings.projects_dir = self.tmp / "projects"      # empty registry: disposable workspaces

    def accepted_task(self):
        p = self.propose_and_approve()
        out = self.run_flow(p, [T1], [{"verdict": verdict()}])
        self.assertEqual(out.status, "ACCEPTED", out.detail)
        return p.task_run_id

    def approve_commit(self, tid):
        aid, nonce = cf.propose(self.conn, tid, projects_dir=self.settings.projects_dir)
        self.assertTrue(approvals.answer(self.conn, aid, nonce, "approve", "telegram:42", "telegram")[0])
        return aid, cf.apply_approved(self.conn, projects_dir=self.settings.projects_dir,
                                      session_dirs=self.settings.session_dirs)

    def spec(self, commit=True, tasks=None, writers=("primary",), reviewers=("secondary",), repo=None,
             project="fixture"):
        c2 = contract_data(self.base, project_id=project, task_id="FX-002", title="Add multiplication",
                           canonical_source="docs/PLAN.md#FX-002", scope="Add multiply(a, b) with a unit test.",
                           acceptance_criteria=MUL_CRITERIA)
        c1 = contract_data(self.base, project_id=project)
        return {"project": project, "workspace": str(repo or self.repo), "commit": commit,
                "writers": list(writers), "reviewers": list(reviewers),
                "tasks": tasks if tasks is not None else [c1, c2]}

    def activate(self, spec):
        plan_id, aid, nonce = adv.propose(self.conn, spec, projects_dir=self.settings.projects_dir)
        self.assertEqual(approvals.get(self.conn, aid).risk, "high")
        self.assertTrue(approvals.answer(self.conn, aid, nonce, "approve", "telegram:42", "telegram")[0])
        self.assertIn("etkin", adv.apply_approved(self.conn)[0])
        return plan_id

    def schedule(self, writer_steps, reviewer_steps, passes=8):
        res = []
        with mock.patch.dict(os.environ, self.plan_env(writer_steps, reviewer_steps)):
            for _ in range(passes):
                res += adv.schedule(self.conn, self.profiles, self.settings)
        return res

    def plan(self, plan_id):
        return adv.plan_row(self.conn, plan_id)


class CommitWorkflowTests(Base):
    def test_accepted_task_is_committed_and_verified_only_with_its_own_approval(self):
        tid = self.accepted_task()
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)          # ACCEPTED never commits
        aid, out = self.approve_commit(tid)
        self.assertIn("doğrulandı", out[0])
        row = tf._row(self.conn, tid)
        sha = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual((row["status"], row["commit_sha"]), ("COMMITTED", sha))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD~1"), self.base)
        self.assertEqual(sorted(git(self.repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").split()),
                         ["src/calc.py", "tests/test_calc.py"])
        msg = git(self.repo, "log", "-1", "--format=%B")
        self.assertIn(f"Jarvis-Task-Run: {tid}", msg)
        self.assertIn("(PASS)", msg)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "?? PROJECT_STATUS.md")  # protected, untouched
        self.assertEqual(ProjectState.load(self.conn, "fixture").last_verified_commit, sha)
        self.assertEqual([c["stage"] for c in tf.checkpoints(self.conn, tid)][-2:], ["COMMIT", "VERIFY_COMMIT"])
        self.assertEqual(approvals.get(self.conn, aid).status, "USED")
        with self.assertRaises(cf.CommitError):                                  # no duplicate commit
            cf.propose(self.conn, tid)
        self.assertEqual(git(self.repo, "remote"), "")                           # nothing to push to, nothing pushed

    def test_only_accepted_pass_tasks_can_be_committed(self):
        p = self.propose_and_approve()
        out = self.run_flow(p, [T1], [{"verdict": verdict("BLOCK")}])
        with self.assertRaises(cf.CommitError):
            cf.propose(self.conn, p.task_run_id)
        with self.assertRaises(cf.CommitError):
            cf.execute(self.conn, p.task_run_id)                                  # no authorization at all

    def test_content_changed_after_review_refuses_the_commit(self):
        tid = self.accepted_task()
        aid, nonce = cf.propose(self.conn, tid)
        (self.repo / "src" / "calc.py").write_text(SUBTRACT_CALC + "# edited after review\n", encoding="utf-8")
        approvals.answer(self.conn, aid, nonce, "approve", "telegram:42", "telegram")
        out = cf.apply_approved(self.conn)
        self.assertIn("yapılmadı", out[0])
        self.assertIn("changed since the review", out[0])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
        self.assertEqual(approvals.get(self.conn, aid).status, "FAILED")

    def test_unrelated_staged_change_is_never_swept_into_the_commit(self):
        tid = self.accepted_task()
        (self.repo / "docs" / "PLAN.md").write_text("owner's own staged edit\n", encoding="utf-8")
        git(self.repo, "add", "docs/PLAN.md")
        with self.assertRaises(cf.CommitError):                                   # out of scope + not reviewed
            cf.propose(self.conn, tid)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)

    def test_rejecting_hook_leaves_no_commit_and_unstages(self):
        tid = self.accepted_task()
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\necho 'policy: no' >&2\nexit 1\n", encoding="utf-8")
        _, out = self.approve_commit(tid)
        self.assertIn("yapılmadı", out[0])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only"), "")
        self.assertEqual(tf._row(self.conn, tid)["status"], "ACCEPTED")

    def test_crash_after_git_commit_is_reconciled_not_repeated(self):
        tid = self.accepted_task()
        plan = cf.prepare(self.conn, tid)
        git(self.repo, "add", "--all", "--", *plan.files)                       # Jarvis died right after this commit
        git(self.repo, "commit", "-q", "-m", plan.message)
        sha = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(cf.execute(self.conn, tid, plan_id="x"), sha)           # found by trailer, verified, recorded
        self.assertEqual(git(self.repo, "rev-list", "--count", f"{self.base}..HEAD"), "1")
        cp = tf.checkpoints(self.conn, tid)[-1]
        self.assertTrue(cp["reconciled"] and cp["verified"])

    def test_unverifiable_commit_is_reported_and_never_undone(self):
        tid = self.accepted_task()
        with mock.patch.object(cf, "verify", lambda *a: ["simulated mismatch"]):
            with self.assertRaises(cf.CommitError):
                cf.execute(self.conn, tid, plan_id="x")
        row = tf._row(self.conn, tid)
        self.assertEqual(row["status"], "COMMIT_UNVERIFIED")
        self.assertNotEqual(git(self.repo, "rev-parse", "HEAD"), self.base)       # left for the owner to inspect


class TaskRangeTests(Base):
    def test_range_advances_task_by_task_through_verified_commits(self):
        plan_id = self.activate(self.spec(commit=True))
        self.assertEqual(ProjectState.load(self.conn, "fixture").ownership, O.HANDOFF_OFFERED)
        self.schedule([T1, T2], [{"verdict": verdict()}, {"verdict": mul_verdict()}])
        p = self.plan(plan_id)
        self.assertEqual((p["status"], p["next_index"]), ("COMPLETED", 2))
        runs = self.conn.execute("SELECT * FROM task_runs WHERE plan_id = ? ORDER BY plan_index", (plan_id,)).fetchall()
        self.assertEqual([(r["task_id"], r["status"]) for r in runs], [("FX-001", "COMMITTED"), ("FX-002", "COMMITTED")])
        c1, c2 = runs[0]["commit_sha"], runs[1]["commit_sha"]
        self.assertEqual(tf.load_contract(self.conn, runs[1]["contract_sha256"]).baseline_commit, c1)  # chained
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), c2)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD~1"), c1)
        self.assertEqual(p["chain_head"], c2)
        self.assertEqual(ProjectState.load(self.conn, "fixture").ownership, O.HANDOFF_READY)
        self.assertEqual(len([c for c in self.call_log() if c["role"] == "writer"]), 2)

    def test_without_commit_permission_the_range_waits_for_the_owners_commit(self):
        plan_id = self.activate(self.spec(commit=False))
        steps = ([T1, T2], [{"verdict": verdict()}, {"verdict": mul_verdict()}])
        self.schedule(*steps, passes=3)
        p = self.plan(plan_id)
        self.assertEqual(p["status"], "WAITING_COMMIT")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
        tid = adv.current_run(self.conn, plan_id, 0)["task_run_id"]
        self.approve_commit(tid)
        self.schedule(*steps, passes=4)
        self.assertEqual(self.plan(plan_id)["status"], "WAITING_COMMIT")          # task 2 accepted, waits again
        self.assertEqual(self.plan(plan_id)["next_index"], 1)

    def test_any_non_accepted_outcome_halts_the_range(self):
        plan_id = self.activate(self.spec())
        self.schedule([T1, T2], [{"verdict": verdict("BLOCK")}])
        p = self.plan(plan_id)
        self.assertEqual(p["status"], "HALTED")
        self.assertIn("BLOCKED", p["detail"])
        self.assertEqual(len([c for c in self.call_log() if c["role"] == "writer"]), 1)  # task 2 never ran
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)

    def test_owner_taking_control_between_tasks_halts_it_and_nothing_resumes(self):
        plan_id = self.activate(self.spec(commit=False))
        self.schedule([T1, T2], [{"verdict": verdict()}], passes=2)
        set_ownership(self.conn, "fixture", O.HUMAN_ACTIVE, "owner handback-ack")
        self.approve_commit(adv.current_run(self.conn, plan_id, 0)["task_run_id"])  # the owner's own commit is fine
        self.schedule([T1, T2], [{"verdict": verdict()}], passes=3)
        self.assertEqual(self.plan(plan_id)["status"], "HALTED")
        self.assertEqual(len([c for c in self.call_log() if c["role"] == "writer"]), 1)

    def test_human_return_halts_ranges(self):
        from core.presence import handle_return
        plan_id = self.activate(self.spec())
        handle_return(self.conn)
        self.assertEqual(self.plan(plan_id)["status"], "HALTED")
        self.assertEqual(self.schedule([T1], [{"verdict": verdict()}], passes=2), [])

    def test_range_is_bounded_to_its_approved_contracts(self):
        plan_id = self.activate(self.spec())
        data = json.loads(self.plan(plan_id)["data"])
        data["tasks"][0]["scope"] = "Also rewrite everything."                     # tampered after approval
        self.conn.execute("UPDATE task_plans SET data = ? WHERE plan_id = ?", (json.dumps(data), plan_id))
        self.schedule([T1], [{"verdict": verdict()}], passes=2)
        self.assertEqual(self.plan(plan_id)["status"], "HALTED")
        self.assertIn("does not match", self.plan(plan_id)["detail"])
        self.assertEqual(self.call_log(), [])

    def test_task_needing_a_human_decision_halts(self):
        blocked = contract_data(self.base, task_id="FX-009", blocked_pending_human=["pricing decision"])
        plan_id = self.activate(self.spec(tasks=[blocked]))
        self.schedule([T1], [{"verdict": verdict()}], passes=2)
        self.assertIn("human decision", self.plan(plan_id)["detail"])
        self.assertEqual(self.call_log(), [])

    def test_invalid_ranges_are_refused(self):
        with self.assertRaises(adv.PlanError):
            adv.propose(self.conn, self.spec(tasks=[contract_data(self.base, project_id="other")]))
        with self.assertRaises(adv.PlanError):
            c = contract_data(self.base)
            adv.propose(self.conn, self.spec(tasks=[c, c]))
        self.activate(self.spec())
        with self.assertRaises(adv.PlanError):                                    # one open range per project
            adv.propose(self.conn, self.spec())

    def test_limit_wait_inside_a_range_then_retry_continues_the_range(self):
        reset = int(time.time()) + 10   # headroom: the reset must still lie ahead when the wait is planned
        plan_id = self.activate(self.spec(tasks=[contract_data(self.base)]))
        limited = {"writes": {"src/calc.py": SUBTRACT_CALC}, "fail": "usage_limit", "resets_at": reset}
        env = self.plan_env([limited, {"writes": {"tests/test_calc.py": SUBTRACT_TEST}, "report": REPORT}],
                            [{"verdict": verdict()}])
        with mock.patch.dict(os.environ, env):
            adv.schedule(self.conn, self.profiles, self.settings)
            first = adv.current_run(self.conn, plan_id, 0)
            self.assertEqual(first["status"], "PAUSED_LIMIT")
            self.assertIsNotNone(first["resume_at"])
            adv.schedule(self.conn, self.profiles, self.settings)
            self.assertEqual(self.plan(plan_id)["status"], "ACTIVE")              # the wait owns it; not halted
            time.sleep(max(0.0, reset - time.time()) + 0.5)                      # until the reported reset
            later = datetime.fromisoformat(first["resume_at"]) + timedelta(seconds=1)
            rid = lw.prepare_retry(self.conn, first["task_run_id"], lw.WaitPolicy(packages_dir=self.tmp / "pk"),
                                   now=later)
            self.assertEqual(tf._row(self.conn, rid)["plan_id"], plan_id)
            out = tf.run(self.conn, rid, self.writer, self.reviewer, self.settings)
            self.assertEqual(out.status, "ACCEPTED", out.detail)
            for _ in range(3):
                adv.schedule(self.conn, self.profiles, self.settings)
        self.assertEqual(self.plan(plan_id)["status"], "COMPLETED")
        self.assertEqual(tf._row(self.conn, rid)["status"], "COMMITTED")


class SchedulingTests(Base):
    def second_project(self):
        import tempfile
        root = Path(tempfile.mkdtemp(prefix="jarvis-g2-"))
        repo, base = make_repo(root, claude_md=None)
        identity(repo)
        c = contract_data(base, project_id="other", task_id="OT-001")
        return repo, {"project": "other", "workspace": str(repo), "commit": True, "writers": ["primary"],
                      "reviewers": ["secondary"], "tasks": [c]}

    def test_one_claude_task_per_pass_across_projects_fairly(self):
        repo2, spec2 = self.second_project()
        p1 = self.activate(self.spec(tasks=[contract_data(self.base)]))
        p2 = self.activate(spec2)
        with mock.patch.dict(os.environ, self.plan_env([T1, T1], [{"verdict": verdict()}])):
            r1 = adv.schedule(self.conn, self.profiles, self.settings)
            r2 = adv.schedule(self.conn, self.profiles, self.settings)
            for _ in range(3):
                adv.schedule(self.conn, self.profiles, self.settings)
        self.assertEqual((len(r1), len(r2)), (1, 1))                               # never two at once
        self.assertEqual({r1[0]["project"], r2[0]["project"]}, {"fixture", "other"})
        self.assertEqual((self.plan(p1)["status"], self.plan(p2)["status"]), ("COMPLETED", "COMPLETED"))
        self.assertNotEqual(git(repo2, "rev-parse", "HEAD"), spec2["tasks"][0]["baseline_commit"])

    def test_busy_project_is_skipped_and_another_runs(self):
        from core import workspace_lock as wl
        repo2, spec2 = self.second_project()
        self.activate(self.spec(tasks=[contract_data(self.base)]))
        self.activate(spec2)
        wl.acquire(self.conn, self.repo, "someone", "fixture:X", lease_s=3600)
        with mock.patch.dict(os.environ, self.plan_env([T1], [{"verdict": verdict()}])):
            r = adv.schedule(self.conn, self.profiles, self.settings)
        self.assertEqual(r[0]["project"], "other")

    def test_limited_writer_profile_is_skipped_for_the_next_allowed_one(self):
        future = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
        self.conn.execute("INSERT INTO profile_status(profile, state, resets_at, limit_type, source_run_id, updated_at) "
                          "VALUES ('primary', 'LIMITED', ?, 'seven_day', 'r', 'now')", (future,))
        plan_id = self.activate(self.spec(tasks=[contract_data(self.base)], writers=("primary", "secondary")))
        r = self.schedule([T1], [{"verdict": verdict()}], passes=3)
        self.assertEqual(r[0]["writer"], "secondary")
        w = [c for c in self.call_log() if c["role"] == "writer"][0]
        self.assertEqual(Path(w["config_dir"]), self.pb_dir)
        self.assertEqual(self.plan(plan_id)["status"], "COMPLETED")

    def test_all_allowed_profiles_limited_waits_on_reported_reset_without_guessing(self):
        future = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
        self.conn.execute("INSERT INTO profile_status(profile, state, resets_at, limit_type, source_run_id, updated_at) "
                          "VALUES ('primary', 'LIMITED', ?, 'seven_day', 'r', 'now')", (future,))
        plan_id = self.activate(self.spec(tasks=[contract_data(self.base)], writers=("primary",)))
        self.assertEqual(self.schedule([T1], [{"verdict": verdict()}], passes=2), [])
        p = self.plan(plan_id)
        self.assertEqual(p["status"], "ACTIVE")
        self.assertIn(f"until {future}", p["detail"])                              # Claude's reported time, verbatim
        self.assertEqual(self.call_log(), [])


if __name__ == "__main__":
    unittest.main()
