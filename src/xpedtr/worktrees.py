from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence


class WorktreeError(RuntimeError):
    pass


@dataclass(frozen=True)
class Workspace:
    cwd: Path
    repositories: Mapping[str, Path]


def _git(repo: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise WorktreeError(f"unable to run Git for {repo}") from error
    if result.returncode:
        raise WorktreeError(f"Git failed for {repo}")
    return result.stdout


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", value):
        raise WorktreeError("invalid worktree identifier")
    return value


def resolve_worktree_root(root: str | Path) -> Path:
    root_path = Path(root).expanduser()
    if not root_path.is_absolute():
        raise WorktreeError("worktree root must be absolute")
    return root_path.resolve()


def legacy_worktree_cwd(member_path: Path) -> Path | None:
    manifest = member_path / ".xpedtr-worktrees.json"
    if member_path.is_symlink() or manifest.is_symlink() or not manifest.is_file():
        return None
    try:
        repos = json.loads(manifest.read_text())
        if not isinstance(repos, list) or not repos:
            return None
        paths = [member_path / _identifier(repo["id"]) for repo in repos]
    except (OSError, ValueError, TypeError, KeyError, WorktreeError):
        return None
    if any(path.is_symlink() or not path.is_dir() for path in paths):
        return None
    return (paths[0] if len(paths) == 1 else member_path).resolve()


def provision_worktrees(
    root: str | Path, member_id: str, repositories: Sequence[Mapping[str, str]]
) -> Workspace:
    """Provision isolated worktrees without modifying or removing existing files."""
    member_id = _identifier(member_id)
    root_path = resolve_worktree_root(root)
    member_path = root_path / member_id
    if member_path.is_symlink() or (member_path.exists() and not member_path.is_dir()):
        raise WorktreeError("member worktree directory is unsafe")
    if not repositories:
        raise WorktreeError("factory has no repositories")

    specs = []
    seen = set()
    for repo in repositories:
        repo_id = _identifier(repo.get("id"))
        if repo_id in seen:
            raise WorktreeError("duplicate repository id")
        seen.add(repo_id)
        path = Path(repo["path"]).expanduser()
        if not path.is_absolute() or not path.is_dir():
            raise WorktreeError(f"repository path is not an absolute directory: {path}")
        source = Path(_git(path, "rev-parse", "--show-toplevel").strip()).resolve()
        if root_path == source or root_path.is_relative_to(source):
            raise WorktreeError("worktree root cannot be inside a source repository")
        branch = repo.get("default_branch")
        if not isinstance(branch, str) or not branch:
            raise WorktreeError("repository default branch is required")
        commit = _git(source, "rev-parse", "--verify", "--end-of-options", f"{branch}^{{commit}}").strip()
        target = member_path / repo_id
        if target.is_symlink():
            raise WorktreeError(f"worktree path is a symlink: {target}")
        specs.append({"id": repo_id, "source": str(source), "branch": branch, "commit": commit, "target": str(target)})
    specs.sort(key=lambda item: item["id"])
    manifest_path = member_path / ".xpedtr-worktrees.json"
    identity = [{"id": item["id"], "source": item["source"], "branch": item["branch"]} for item in specs]
    if manifest_path.is_symlink():
        raise WorktreeError("worktree manifest is a symlink")
    if manifest_path.exists():
        if not manifest_path.is_file():
            raise WorktreeError("worktree manifest is not a regular file")
        try:
            manifest = json.loads(manifest_path.read_text())
        except (OSError, ValueError) as error:
            raise WorktreeError("invalid worktree manifest") from error
        if manifest != identity:
            raise WorktreeError("factory repositories changed for an existing member workspace")

    for item in specs:
        target = Path(item["target"])
        if target.exists():
            listing = _git(Path(item["source"]), "worktree", "list", "--porcelain", "-z")
            paths = [entry.removeprefix("worktree ") for entry in listing.split("\0") if entry.startswith("worktree ")]
            if not target.is_dir() or str(target) not in paths:
                raise WorktreeError(f"existing path is not this repository's worktree: {target}")
            actual_root = Path(_git(target, "rev-parse", "--show-toplevel").strip()).resolve()
            source_common = Path(_git(Path(item["source"]), "rev-parse", "--path-format=absolute", "--git-common-dir").strip()).resolve()
            target_common = Path(_git(target, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()).resolve()
            if actual_root != target or source_common != target_common:
                raise WorktreeError(f"existing path is not this repository's worktree: {target}")

    member_path.mkdir(parents=True, exist_ok=True)
    for item in specs:
        target = Path(item["target"])
        if not target.exists():
            _git(Path(item["source"]), "worktree", "add", "--detach", "--", str(target), item["commit"])
    if not manifest_path.exists():
        try:
            with manifest_path.open("x") as stream:
                json.dump(identity, stream)
        except FileExistsError as error:
            raise WorktreeError("member workspace was provisioned concurrently") from error

    paths = {item["id"]: Path(item["target"]) for item in specs}
    cwd = next(iter(paths.values())) if len(paths) == 1 else member_path
    return Workspace(cwd=cwd, repositories=paths)


def commit_metadata_roots(cwd: Path) -> list[str]:
    """A detached commit needs its worktree index/HEAD and objects, not shared refs or hooks."""
    return [
        _git(cwd, "rev-parse", "--absolute-git-dir").strip(),
        _git(cwd, "rev-parse", "--path-format=absolute", "--git-path", "objects").strip(),
    ]
