"""A stand-in for the pnpm toolchain in disposable fixtures: no network, no registry, no real package.

`--version` prints FAKE_PNPM_VERSION (default 9.0.0). `install` refuses anything but Jarvis's frozen, script-free form,
then materializes every `name@version` listed under `packages:` of the committed pnpm-lock.yaml into node_modules (and
its store directory), as a real frozen install would; FAKE_PNPM_FAIL=1 makes it fail like an unreachable registry,
FAKE_PNPM_LITTER=1 makes it leave a file the project does not ignore. `test` passes only when the dependency the
project's check needs is installed in the working directory. Every call is appended to FAKE_PNPM_LOG (JSON lines).
"""
from __future__ import annotations
import json
import os
import re
import sys
from pathlib import Path


def log(entry: dict) -> None:
    if os.environ.get("FAKE_PNPM_LOG"):
        with open(os.environ["FAKE_PNPM_LOG"], "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")


def main(argv: list[str]) -> int:
    cwd = Path.cwd()
    log({"argv": argv, "cwd": str(cwd), "ignore_scripts_env": os.environ.get("npm_config_ignore_scripts")})
    if argv == ["--version"]:
        print(os.environ.get("FAKE_PNPM_VERSION", "9.0.0"))
        return 0
    if argv[:1] == ["install"]:
        for flag in ("--frozen-lockfile", "--ignore-scripts", "--ignore-pnpmfile", "--config.engine-strict=true"):
            if flag not in argv:
                print(f"fake pnpm: refusing an install without {flag}")
                return 2
        if os.environ.get("FAKE_PNPM_FAIL") == "1":
            print("ERR_PNPM_META_FETCH_FAIL  GET https://registry.npmjs.org/demo-dep: request failed, reason: "
                  "getaddrinfo ENOTFOUND registry.npmjs.org")
            return 1
        lock = cwd / "pnpm-lock.yaml"
        if not lock.is_file():
            print("ERR_PNPM_NO_LOCKFILE  Cannot install with \"frozen-lockfile\" because pnpm-lock.yaml is absent")
            return 1
        store = Path(argv[argv.index("--store-dir") + 1])
        for name, version in re.findall(r"^  '?([\w@/.-]+)@([\w.-]+)'?:\s*$", lock.read_text(encoding="utf-8"), re.M):
            (store / name).mkdir(parents=True, exist_ok=True)
            (store / name / version).write_text("cached\n", encoding="utf-8")
            pkg = cwd / "node_modules" / name
            pkg.mkdir(parents=True, exist_ok=True)
            (pkg / "index.js").write_text(f"module.exports = '{version}'\n", encoding="utf-8")
        if os.environ.get("FAKE_PNPM_LITTER") == "1":
            (cwd / "install-report.txt").write_text("written by the install\n", encoding="utf-8")
        print("Lockfile is up to date, resolution step is skipped\nDone")
        return 0
    if argv[:1] == ["test"] or argv[:2] == ["run", "test"]:
        if (cwd / "node_modules" / "demo-dep" / "index.js").is_file():
            print("1 test passed")
            return 0
        print("Error: Cannot find module 'demo-dep'")
        return 1
    print(f"fake pnpm: unsupported {argv}")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
