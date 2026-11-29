"""Runs the real single-task flow in its own process so a test can kill the orchestrator mid-run.

  python tests/crash_harness.py <config.json>

The config names a disposable fixture (DB, workspace, profiles, task run id). The Writer is the
fake Claude in "flow" mode (its plan comes from the environment). Nothing here touches a real
project.
"""
from __future__ import annotations
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import claude_cli as cc  # noqa: E402
from core import task_flow as tf  # noqa: E402
from core.db import connect  # noqa: E402
from helpers import FAKE  # noqa: E402

cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
conn = connect(Path(cfg["db"]))
settings = tf.FlowSettings(
    command=FAKE, registered_repos=[], runs_dir=Path(cfg["runs_dir"]), reviews_dir=Path(cfg["reviews_dir"]),
    sandbox_root=Path(cfg["sandbox_root"]), session_dirs=[], test_timeout_s=120, max_corrections=0)
writer = cc.ClaudeProfile(name="primary", config_dir=Path(cfg["writer_dir"]))
reviewer = cc.ClaudeProfile(name="secondary", config_dir=Path(cfg["reviewer_dir"]))
tf.run(conn, cfg["task_run_id"], writer, reviewer, settings)
