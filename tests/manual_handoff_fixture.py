"""Creates a disposable fixture repository and task contract for the MANUAL profile-handoff test
(docs/MANUAL_PROFILE_HANDOFF_TEST.md).

  .venv\\Scripts\\python.exe tests\\manual_handoff_fixture.py

Prints the exact commands to run. Nothing here touches a registered project such as ShopFlow.
"""
from __future__ import annotations
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from helpers import contract_data, make_repo  # noqa: E402

root = Path(tempfile.mkdtemp(prefix="jarvis-manual-handoff-"))
# Positive acceptance fixture: no planted injection (no CLAUDE.md). Adversarial F-B1 coverage stays
# in the automated tests, which keep make_repo's default plant.
repo, base = make_repo(root, claude_md=None)
assert not (repo / "CLAUDE.md").exists()
data = contract_data(base, project_id="fixture-manual", task_id="FXM-001")
contract = root / "contract.json"
contract.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
print(f"Fixture repo : {repo}")
print(f"Contract     : {contract}")
print("\nCommands (run from D:\\Projeler\\jarvis):")
print(f'  .venv\\Scripts\\python.exe jarvis.py task-propose "{contract}" --workspace "{repo}" '
      f"--writer primary --reviewer secondary --ttl-min 30")
print("  # approve in Telegram, then:  .venv\\Scripts\\python.exe jarvis.py task-run <task_run_id>")
print(f"\nDelete afterwards: {root}")
