"""Tests for local-vs-GitLab tree checking, safety inspection, and pruning."""

from __future__ import annotations

from pathlib import Path
import subprocess

from anytree import Node

from gitlabber.check import (
    CheckResult,
    RepoSafetyStatus,
    check_local_tree,
    inspect_repo_safety,
    parse_remote_url,
    print_check_report,
    prune_orphans,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo_with_remote(repo_path: Path, remote_path: Path, gitlab_url: str | None = None) -> None:
    """Create a bare remote and clone it to repo_path with one synced commit.

    If gitlab_url is given, origin is repointed to it afterwards so the repo
    looks like a GitLab clone while keeping its remote-tracking refs.
    """
    remote_path.mkdir(parents=True, exist_ok=True)
    _git(remote_path, "init", "--bare")

    repo_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", str(remote_path), str(repo_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    _git(repo_path, "config", "user.email", "test@example.com")
    _git(repo_path, "config", "user.name", "Test User")
    (repo_path / "README.md").write_text("hello\n")
    _git(repo_path, "add", "README.md")
    _git(repo_path, "commit", "-m", "initial commit")
    _git(repo_path, "push", "-u", "origin", "HEAD")
    if gitlab_url:
        _git(repo_path, "remote", "set-url", "origin", gitlab_url)


def _gl(path: str) -> str:
    return f"git@gitlab.example.com:{path}.git"


def _build_sample_tree() -> Node:
    root = Node("", root_path="", url="https://gitlab.example.com", type="root")
    grp = Node("group-a", parent=root, root_path="/group-a", url="https://gitlab.example.com/group-a", type="group")
    Node(
        "proj-synced",
        parent=grp,
        root_path="/group-a/proj-synced",
        url="git@gitlab.example.com:group-a/proj-synced.git",
        type="project",
    )
    Node(
        "proj-missing",
        parent=grp,
        root_path="/group-a/proj-missing",
        url="git@gitlab.example.com:group-a/proj-missing.git",
        type="project",
    )
    return root


def test_check_nonexistent_dest_marks_all_missing(tmp_path: Path):
    root = _build_sample_tree()
    dest = tmp_path / "does-not-exist"

    result = check_local_tree(root, dest)

    assert result.matched == []
    assert [m.relative_path for m in result.missing] == [
        "group-a/proj-missing",
        "group-a/proj-synced",
    ]
    assert result.orphaned_repos == []
    assert result.has_differences is True


def test_check_detects_matched_missing_orphaned_and_safety(tmp_path: Path):
    root = _build_sample_tree()
    remotes = tmp_path / "remotes"
    dest = tmp_path / "local"

    # 1. Synced project (in tree and locally present)
    _init_repo_with_remote(dest / "group-a" / "proj-synced", remotes / "synced.git")

    # 2. Clean orphaned project (locally present, not in tree)
    _init_repo_with_remote(dest / "group-a" / "proj-old-clean", remotes / "old-clean.git", _gl("group-a/proj-old-clean"))

    # 3. Dirty orphaned project (uncommitted file)
    dirty_repo = dest / "old-group" / "proj-dirty"
    _init_repo_with_remote(dirty_repo, remotes / "dirty.git", _gl("group-a/old/proj-dirty"))
    (dirty_repo / "wip.txt").write_text("uncommitted work\n")

    # 4. Unpushed orphaned project (local commit not pushed)
    unpushed_repo = dest / "old-group" / "proj-unpushed"
    _init_repo_with_remote(unpushed_repo, remotes / "unpushed.git", _gl("group-a/old/proj-unpushed"))
    (unpushed_repo / "feature.txt").write_text("local commit\n")
    _git(unpushed_repo, "add", "feature.txt")
    _git(unpushed_repo, "commit", "-m", "local unpushed commit")

    # 5. Empty leftover group dir & non-git dir with user files
    (dest / "empty-old-group").mkdir(parents=True)
    user_dir = dest / "my-notes"
    user_dir.mkdir(parents=True)
    (user_dir / "todo.txt").write_text("keep me\n")

    result = check_local_tree(root, dest)

    assert result.matched == ["group-a/proj-synced"]
    assert [m.relative_path for m in result.missing] == ["group-a/proj-missing"]

    orphans_by_path = {o.relative_path: o for o in result.orphaned_repos}
    assert set(orphans_by_path.keys()) == {
        "group-a/proj-old-clean",
        "old-group/proj-dirty",
        "old-group/proj-unpushed",
    }

    assert orphans_by_path["group-a/proj-old-clean"].safety.is_safe_to_remove is True

    dirty_safety = orphans_by_path["old-group/proj-dirty"].safety
    assert dirty_safety.is_safe_to_remove is False
    assert dirty_safety.has_uncommitted_changes is True
    assert dirty_safety.unpushed_commits == 0

    unpushed_safety = orphans_by_path["old-group/proj-unpushed"].safety
    assert unpushed_safety.is_safe_to_remove is False
    assert unpushed_safety.has_uncommitted_changes is False
    assert unpushed_safety.unpushed_commits == 1

    assert result.orphaned_empty_dirs == [dest / "empty-old-group"]
    assert result.untracked_dirs == [user_dir]


def test_inspect_repo_safety_detects_stash_and_bare_repo(tmp_path: Path):
    remotes = tmp_path / "remotes"
    stashed_repo = tmp_path / "stashed"
    _init_repo_with_remote(stashed_repo, remotes / "stashed.git")
    (stashed_repo / "README.md").write_text("modified for stash\n")
    _git(stashed_repo, "stash", "push", "-m", "wip stash")

    stash_safety = inspect_repo_safety(stashed_repo)
    assert stash_safety.has_stashes is True
    assert stash_safety.is_safe_to_remove is False

    bare_safety = inspect_repo_safety(remotes / "stashed.git")
    assert bare_safety.is_bare is True
    assert bare_safety.is_safe_to_remove is True


def test_prune_orphans_deletes_only_safe_items_and_cleans_empty_parents(tmp_path: Path):
    root = _build_sample_tree()
    remotes = tmp_path / "remotes"
    dest = tmp_path / "local"

    _init_repo_with_remote(dest / "group-a" / "proj-synced", remotes / "synced.git")
    clean_orphan = dest / "removed-group" / "nested" / "proj-clean"
    _init_repo_with_remote(clean_orphan, remotes / "clean.git", _gl("group-a/removed/proj-clean"))

    dirty_orphan = dest / "group-a" / "proj-dirty"
    _init_repo_with_remote(dirty_orphan, remotes / "dirty.git", _gl("group-a/proj-dirty"))
    (dirty_orphan / "local.txt").write_text("do not delete\n")

    empty_dir = dest / "stale-empty"
    empty_dir.mkdir(parents=True)

    user_dir = dest / "custom-files"
    user_dir.mkdir(parents=True)
    (user_dir / "keep.txt").write_text("important\n")

    result = check_local_tree(root, dest)

    # First test aborting confirmation -> nothing deleted
    deleted_abort = prune_orphans(result, confirm_fn=lambda _: False)
    assert deleted_abort == []
    assert clean_orphan.exists()
    assert empty_dir.exists()

    # Now confirm deletion -> only clean orphan & empty dir deleted; parent chain cleaned up
    deleted = prune_orphans(result, confirm_fn=lambda _: True)
    assert clean_orphan in deleted
    assert empty_dir in deleted
    assert not clean_orphan.exists()
    assert not (dest / "removed-group").exists()  # cleaned up empty parents
    assert not empty_dir.exists()
    assert dest.exists()  # dest itself is never removed

    # Unsafe repo and non-git user dir must remain untouched
    assert dirty_orphan.exists()
    assert user_dir.exists()
    assert (dest / "group-a" / "proj-synced").exists()


def test_print_check_report_outputs_sections(tmp_path: Path, capsys):
    result = CheckResult(
        dest=tmp_path,
        matched=["group-a/ok"],
        missing=[],
        orphaned_repos=[],
    )
    print_check_report(result)
    captured = capsys.readouterr()
    assert "matches GitLab tree" in captured.out
    assert "1 repository in sync" in captured.out


def test_repo_safety_status_warnings():
    status = RepoSafetyStatus(
        has_uncommitted_changes=True,
        unpushed_commits=2,
        has_stashes=True,
    )
    assert status.is_safe_to_remove is False
    warnings = status.warnings()
    assert "uncommitted changes" in warnings
    assert "2 unpushed commits" in warnings
    assert "stashed changes" in warnings


def test_parse_remote_url_variants():
    assert parse_remote_url("git@ssh.gitlab.example.com:Team/Apps/Proj.git") == (
        "ssh.gitlab.example.com",
        "team/apps/proj",
    )
    assert parse_remote_url("https://gitlab-token:secret@gitlab.example.com/team/proj.git") == (
        "gitlab.example.com",
        "team/proj",
    )
    assert parse_remote_url("ssh://git@gitlab.example.com:2222/team/proj") == (
        "gitlab.example.com",
        "team/proj",
    )
    assert parse_remote_url("/srv/git/proj.git") is None
    assert parse_remote_url("file:///srv/git/proj.git") is None
    assert parse_remote_url("") is None


def _build_named_tree() -> Node:
    """Tree as built with name-based folder naming (display names differ from paths)."""
    root = Node("", root_path="", url="https://gitlab.example.com", type="root")
    team = Node("Team", parent=root, root_path="/Team", url="", type="group")
    apps = Node("Apps", parent=team, root_path="/Team/Apps", url="", type="group")
    Node(
        "Proj One",
        parent=apps,
        root_path="/Team/Apps/Proj One",
        url=_gl("team/apps/proj-one"),
        type="project",
    )
    Node(
        "Proj Two",
        parent=apps,
        root_path="/Team/Apps/Proj Two",
        url=_gl("team/apps/proj-two"),
        type="project",
    )
    return root


def test_check_matches_by_remote_url_regardless_of_local_layout(tmp_path: Path):
    root = _build_named_tree()
    remotes = tmp_path / "remotes"
    dest = tmp_path / "local"

    # Cloned with path naming and different casing -> must count as in sync
    _init_repo_with_remote(dest / "apps" / "Proj-One", remotes / "one.git", _gl("Team/Apps/proj-one"))
    # Same GitLab namespace, project gone -> orphan
    _init_repo_with_remote(dest / "apps" / "gone", remotes / "gone.git", _gl("team/apps/gone"))
    # Same host, other namespace -> outside tree scope, never pruned
    _init_repo_with_remote(dest / "other" / "x", remotes / "x.git", _gl("other-team/x"))
    # Different host -> foreign, never pruned
    _init_repo_with_remote(dest / "gh" / "y", remotes / "y.git", "git@github.com:someone/y.git")

    result = check_local_tree(root, dest)

    assert result.matched == ["apps/Proj-One"]
    assert [(r.relative_path, r.expected_path) for r in result.relocated] == [
        ("apps/Proj-One", "Team/Apps/Proj One")
    ]
    assert [m.relative_path for m in result.missing] == ["Team/Apps/Proj Two"]
    assert [o.relative_path for o in result.orphaned_repos] == ["apps/gone"]
    skipped = {s.relative_path: s.reason for s in result.skipped_repos}
    assert skipped == {"other/x": "outside team/apps/", "gh/y": "other git host"}

    deleted = prune_orphans(result, confirm_fn=lambda _: True)
    assert deleted == [dest / "apps" / "gone"]
    assert (dest / "other" / "x").exists()
    assert (dest / "gh" / "y").exists()


def test_check_ignores_hidden_directories(tmp_path: Path):
    root = _build_named_tree()
    dest = tmp_path / "local"
    (dest / ".cache" / "empty").mkdir(parents=True)

    result = check_local_tree(root, dest)

    assert result.orphaned_empty_dirs == []
    assert result.untracked_dirs == []


def test_inspect_repo_safety_detects_detached_head_commit(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo_with_remote(repo, tmp_path / "remote.git")
    _git(repo, "checkout", "--detach")
    _git(repo, "commit", "--allow-empty", "-m", "detached work")

    safety = inspect_repo_safety(repo)

    assert safety.unpushed_commits == 1
    assert safety.is_safe_to_remove is False


def test_inspect_repo_safety_handles_empty_repo(tmp_path: Path):
    repo = tmp_path / "empty"
    repo.mkdir()
    _git(repo, "init")

    safety = inspect_repo_safety(repo)

    assert safety.error is None
    assert safety.is_safe_to_remove is True


def test_inspect_repo_safety_detects_ignored_env_files(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo_with_remote(repo, tmp_path / "remote.git")
    (repo / ".gitignore").write_text(".env*\nvenv/\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "ignore")
    _git(repo, "push")
    (repo / "venv").mkdir()
    (repo / "venv" / "lib.py").write_text("x\n")

    assert inspect_repo_safety(repo).is_safe_to_remove is True  # ignored venv is fine

    (repo / ".env.local").write_text("SECRET=1\n")
    safety = inspect_repo_safety(repo)

    assert safety.ignored_env_files == [".env.local"]
    assert safety.is_safe_to_remove is False
    assert "ignored local files: .env.local" in safety.warnings()