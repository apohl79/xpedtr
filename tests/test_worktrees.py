import subprocess

import pytest

from xpedtr.worktrees import WorktreeError, provision_worktrees


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def repository(path):
    path.mkdir()
    git(path, "init", "-b", "main")
    git(path, "config", "user.name", "Xpedtr test")
    git(path, "config", "user.email", "test@example.invalid")
    (path / "tracked.txt").write_text("original\n")
    git(path, "add", "tracked.txt")
    git(path, "commit", "-m", "initial")
    return path


def test_real_multi_repo_worktrees_are_isolated_and_reused(tmp_path):
    first = repository(tmp_path / "source-a")
    second = repository(tmp_path / "source-b")
    root = tmp_path / "worktrees"
    repos = [
        {"id": "repo_a", "path": str(first), "default_branch": "main"},
        {"id": "repo_b", "path": str(second), "default_branch": "main"},
    ]
    one = provision_worktrees(root, "mem_one", repos)
    two = provision_worktrees(root, "mem_two", repos)
    assert one.cwd == root / "mem_one"
    assert set(one.repositories) == {"repo_a", "repo_b"}
    for repo_id in ("repo_a", "repo_b"):
        assert git(one.repositories[repo_id], "rev-parse", "--show-toplevel") == str(one.repositories[repo_id])
        assert git(one.repositories[repo_id], "rev-parse", "HEAD") == git(two.repositories[repo_id], "rev-parse", "HEAD")
    (one.repositories["repo_a"] / "tracked.txt").write_text("uncommitted change\n")
    (one.repositories["repo_a"] / "untracked.txt").write_text("preserve\n")
    assert (first / "tracked.txt").read_text() == "original\n"
    assert (two.repositories["repo_a"] / "tracked.txt").read_text() == "original\n"
    assert provision_worktrees(root, "mem_one", list(reversed(repos))) == one
    assert (one.repositories["repo_a"] / "untracked.txt").read_text() == "preserve\n"
    with pytest.raises(WorktreeError, match="repositories changed"):
        provision_worktrees(root, "mem_one", repos[:1])
    assert (one.repositories["repo_a"] / "tracked.txt").read_text() == "uncommitted change\n"


def test_single_repo_cwd_and_existing_unregistered_path_fail_closed(tmp_path):
    source = repository(tmp_path / "source")
    root = tmp_path / "worktrees"
    repos = [{"id": "repo_a", "path": str(source), "default_branch": "main"}]
    workspace = provision_worktrees(root, "mem_one", repos)
    assert workspace.cwd == workspace.repositories["repo_a"]
    unrelated = root / "mem_two" / "repo_a"
    unrelated.mkdir(parents=True)
    (unrelated / "keep").write_text("valuable")
    with pytest.raises(WorktreeError, match="not this repository's worktree"):
        provision_worktrees(root, "mem_two", repos)
    assert (unrelated / "keep").read_text() == "valuable"


def test_invalid_inputs_do_not_partially_create_worktrees(tmp_path):
    source = repository(tmp_path / "source")
    root = tmp_path / "worktrees"
    repo = {"id": "repo_a", "path": str(source), "default_branch": "main"}
    with pytest.raises(WorktreeError, match="identifier"):
        provision_worktrees(root, "../escape", [repo])
    with pytest.raises(WorktreeError, match="no repositories"):
        provision_worktrees(root, "mem_one", [])
    with pytest.raises(WorktreeError, match="Git failed"):
        provision_worktrees(root, "mem_one", [repo, {**repo, "id": "repo_b", "default_branch": "missing"}])
    assert not root.exists()
    with pytest.raises(WorktreeError, match="inside a source"):
        provision_worktrees(source / "nested", "mem_one", [repo])
