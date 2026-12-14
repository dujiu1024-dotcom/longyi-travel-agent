#!/usr/bin/env python3
"""Run Longyi's test suite in an isolated copy of the working tree."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def git_files(repo: Path) -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    files = []
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        rel = os.fsdecode(raw)
        parts = Path(rel).parts
        if ".DS_Store" in parts or rel.endswith(".pyc"):
            continue
        files.append(rel)
    return files


def copy_tree(repo: Path, dest: Path, files: list[str]) -> None:
    for rel in files:
        src = repo / rel
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if src.is_symlink():
            target.symlink_to(os.readlink(src))
        elif src.is_file():
            shutil.copy2(src, target)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path, help="path to the Longyi checkout")
    parser.add_argument(
        "--keep", action="store_true", help="keep the successful temporary snapshot"
    )
    args = parser.parse_args()

    repo = args.repo.resolve()
    if not (repo / ".git").exists():
        parser.error(f"not a Git checkout: {repo}")
    if not (repo / "tests").is_dir():
        parser.error(f"tests directory missing: {repo / 'tests'}")

    # Enumerate before creating the snapshot so a temp dir inside the repo is
    # never copied into itself. The snapshot is a full copy, not a hard-link
    # farm, because tests rewrite tracked JSON/XML files.
    files = git_files(repo)
    dest = Path(tempfile.mkdtemp(prefix=".longyi-verify-", dir=repo))
    print(f"snapshot: {dest}", flush=True)
    keep = args.keep
    try:
        copy_tree(repo, dest, files)
        # Every deploy shell script, matching the CI gate, not a fixed shortlist.
        scripts = sorted(str(p.relative_to(dest)) for p in (dest / "deploy").glob("*.sh"))
        if (dest / "deploy" / "worker-loop").is_file():
            scripts.append("deploy/worker-loop")
        for rel in scripts:
            subprocess.run(["bash", "-n", rel], cwd=dest, check=True)

        env = os.environ.copy()
        env.update(
            {
                "PYTHONDONTWRITEBYTECODE": "1",
                "VERIFICATION_KEY_PATH": str(dest / "test-key.pem"),
                "PUBLIC_BASE_URL": "https://agent.test",
            }
        )
        result = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
            cwd=dest,
            env=env,
        )
        if result.returncode:
            keep = True
            print(f"failed snapshot retained at {dest}", file=sys.stderr)
            return result.returncode
        print("clean-snapshot tests passed", flush=True)
        return 0
    finally:
        if not keep:
            shutil.rmtree(dest, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
