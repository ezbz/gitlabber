"""Compare local repository directory against the remote GitLab tree.

This module provides read-only drift detection (missing local repos,
orphaned local repos/directories, and git safety checks for uncommitted
changes or unpushed commits) as well as interactive pruning of clean
orphaned repositories.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import shutil
import subprocess
from typing import Callable, Optional
from urllib.parse import urlsplit

from anytree import Node
import typer

log = logging.getLogger(__name__)


@dataclass
class RepoSafetyStatus:
    """Safety inspection result for an orphaned local git repository."""

    is_bare: bool = False
    has_uncommitted_changes: bool = False
    unpushed_commits: int = 0
    has_stashes: bool = False
    ignored_env_files: list[str] = field(default_factory=list)
    error: Optional[str] = None

    @property
    def is_safe_to_remove(self) -> bool:
        """Return True only when no local work would be lost by deleting the repo."""
        return (
            not self.has_uncommitted_changes
            and self.unpushed_commits == 0
            and not self.has_stashes
            and not self.ignored_env_files
            and self.error is None
        )

    def warnings(self) -> list[str]:
        """Return human-readable safety warnings for this repository."""
        items: list[str] = []
        if self.has_uncommitted_changes:
            items.append("uncommitted changes")
        if self.unpushed_commits > 0:
            noun = "commit" if self.unpushed_commits == 1 else "commits"
            items.append(f"{self.unpushed_commits} unpushed {noun}")
        if self.has_stashes:
            items.append("stashed changes")
        if self.ignored_env_files:
            items.append(f"ignored local files: {', '.join(self.ignored_env_files)}")
        if self.error:
            items.append(f"check failed: {self.error}")
        return items


@dataclass
class OrphanedRepo:
    """A local git repository that is no longer present in the GitLab tree."""

    relative_path: str
    full_path: Path
    safety: RepoSafetyStatus


@dataclass
class MissingRepo:
    """A remote GitLab project that is not yet cloned locally."""

    relative_path: str
    full_path: Path
    url: str


@dataclass
class RelocatedRepo:
    """A GitLab project that exists locally, but not at the path gitlabber expects."""

    relative_path: str
    expected_path: str


@dataclass
class SkippedRepo:
    """A local git repository that does not belong to the loaded GitLab tree scope."""

    relative_path: str
    full_path: Path
    reason: str


@dataclass
class CheckResult:
    """Result of comparing a local directory tree with the remote GitLab tree."""

    dest: Path
    matched: list[str] = field(default_factory=list)
    missing: list[MissingRepo] = field(default_factory=list)
    orphaned_repos: list[OrphanedRepo] = field(default_factory=list)
    orphaned_empty_dirs: list[Path] = field(default_factory=list)
    untracked_dirs: list[Path] = field(default_factory=list)
    relocated: list[RelocatedRepo] = field(default_factory=list)
    skipped_repos: list[SkippedRepo] = field(default_factory=list)

    @property
    def safe_orphaned_repos(self) -> list[OrphanedRepo]:
        """Orphaned repositories that passed all safety checks."""
        return [repo for repo in self.orphaned_repos if repo.safety.is_safe_to_remove]

    @property
    def unsafe_orphaned_repos(self) -> list[OrphanedRepo]:
        """Orphaned repositories with local changes, unpushed commits, or errors."""
        return [repo for repo in self.orphaned_repos if not repo.safety.is_safe_to_remove]

    @property
    def has_differences(self) -> bool:
        """Return True if any missing or orphaned items were found."""
        return bool(self.missing or self.orphaned_repos or self.orphaned_empty_dirs)


def _is_bare_git_dir(path: Path) -> bool:
    """Check if a directory looks like a bare git repository."""
    return (
        (path / "HEAD").is_file()
        and (path / "objects").is_dir()
        and (path / "refs").is_dir()
    )


def _is_git_repo_dir(path: Path) -> bool:
    """Fast filesystem check for whether a directory is a git repository.

    Detects both normal repositories (containing a `.git` directory or file)
    and bare/mirror repositories (containing `HEAD`, `objects/`, `refs/`).
    """
    if not path.is_dir():
        return False
    if (path / ".git").exists():
        return True
    return _is_bare_git_dir(path)


def _run_git(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run a read-only git command inside the given repository directory."""
    return subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _is_env_file(name: str) -> bool:
    """Return True for dotenv-style files (.env, .env.local, ...)."""
    return name == ".env" or name.startswith(".env.")


def inspect_repo_safety(repo_path: Path) -> RepoSafetyStatus:
    """Inspect a local git repository for uncommitted changes, stashes, or unpushed commits.

    Fails safe: if git cannot inspect the repository, `error` is populated
    so `is_safe_to_remove` evaluates to False.
    """
    try:
        bare_proc = _run_git(repo_path, "rev-parse", "--is-bare-repository")
        if bare_proc.returncode != 0:
            err = (bare_proc.stderr or bare_proc.stdout).strip() or "invalid git repository"
            return RepoSafetyStatus(error=err)

        is_bare = bare_proc.stdout.strip().lower() == "true"
        if is_bare:
            # Bare/mirror repositories have no working tree or remote-tracking refs.
            return RepoSafetyStatus(is_bare=True)

        status_proc = _run_git(repo_path, "status", "--porcelain")
        if status_proc.returncode != 0:
            err = (status_proc.stderr or status_proc.stdout).strip() or "git status failed"
            return RepoSafetyStatus(error=err)
        has_uncommitted = bool(status_proc.stdout.strip())

        # Include HEAD so commits on a detached HEAD count as unpushed too;
        # an unborn HEAD (empty repo) would make rev-list fail, so skip it then.
        head_proc = _run_git(repo_path, "rev-parse", "--verify", "--quiet", "HEAD")
        head_ref = ["HEAD"] if head_proc.returncode == 0 else []
        rev_proc = _run_git(repo_path, "rev-list", *head_ref, "--branches", "--not", "--remotes", "--count")
        if rev_proc.returncode != 0:
            err = (rev_proc.stderr or rev_proc.stdout).strip() or "git rev-list failed"
            return RepoSafetyStatus(
                has_uncommitted_changes=has_uncommitted,
                error=err,
            )
        unpushed_text = rev_proc.stdout.strip()
        unpushed_commits = int(unpushed_text) if unpushed_text.isdigit() else 0

        stash_proc = _run_git(repo_path, "stash", "list")
        has_stashes = stash_proc.returncode == 0 and bool(stash_proc.stdout.strip())

        # git status hides ignored files; .env files are the typical local-only
        # secrets that would silently be lost. --directory keeps venvs cheap.
        ignored_proc = _run_git(
            repo_path, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory"
        )
        if ignored_proc.returncode != 0:
            err = (ignored_proc.stderr or ignored_proc.stdout).strip() or "git ls-files failed"
            return RepoSafetyStatus(error=err)
        ignored_env_files = [
            line for line in ignored_proc.stdout.splitlines()
            if _is_env_file(line.rstrip("/").rsplit("/", 1)[-1])
        ]

        return RepoSafetyStatus(
            is_bare=False,
            has_uncommitted_changes=has_uncommitted,
            unpushed_commits=unpushed_commits,
            has_stashes=has_stashes,
            ignored_env_files=ignored_env_files,
        )
    except OSError as exc:
        return RepoSafetyStatus(error=str(exc))


def parse_remote_url(url: str) -> Optional[tuple[str, str]]:
    """Split a git remote URL into a normalized (host, project path) pair.

    Handles https/ssh/git URLs and scp-like SSH syntax. Credentials and ports
    are dropped and both parts are lowercased, because GitLab paths are
    case-insensitive and local clones often differ in casing from the tree.
    Returns None for local paths or unparsable URLs.
    """
    url = (url or "").strip()
    if not url:
        return None

    if "://" in url:
        parts = urlsplit(url)
        if parts.scheme == "file" or not parts.hostname:
            return None
        host = parts.hostname
        path = parts.path
    else:
        # scp-like syntax: [user@]host:path
        if ":" not in url or url.startswith("/") or url.startswith("."):
            return None
        authority, path = url.split(":", 1)
        host = authority.rsplit("@", 1)[-1]
        if not host or "/" in host:
            return None

    path = path.strip("/")
    if path.endswith(".git"):
        path = path[: -len(".git")]
    path = path.rstrip("/")
    if not path:
        return None
    return host.lower(), path.lower()


def read_remote_urls(repo_path: Path) -> list[str]:
    """Return all configured remote URLs of a local repository (empty on failure)."""
    try:
        proc = _run_git(repo_path, "config", "--get-regexp", r"^remote\..*\.url$")
    except OSError:
        return []
    if proc.returncode != 0:
        return []
    urls: list[str] = []
    for line in proc.stdout.splitlines():
        _, _, value = line.partition(" ")
        if value.strip():
            urls.append(value.strip())
    return urls


def _common_namespace(paths: list[str]) -> str:
    """Return the deepest namespace shared by all project paths ('' if none)."""
    if not paths:
        return ""
    split = [p.split("/")[:-1] for p in paths]
    prefix: list[str] = []
    for segments in zip(*split):
        if all(s == segments[0] for s in segments):
            prefix.append(segments[0])
        else:
            break
    return "/".join(prefix)


def _collect_expected_tree_paths(root: Node) -> tuple[dict[str, Node], set[str]]:
    """Extract expected project relative paths and ancestor group paths from a tree."""
    expected_projects: dict[str, Node] = {}
    expected_ancestors: set[str] = set()

    for node in root.descendants:
        rel_path = node.root_path.lstrip("/")
        if not rel_path:
            continue
        # Normalize to POSIX-style relative path for consistent comparison
        norm_path = Path(rel_path).as_posix()
        if getattr(node, "type", None) == "project":
            expected_projects[norm_path] = node
            # Add all parent directories as expected ancestors
            parent = Path(norm_path).parent
            while str(parent) not in ("", "."):
                expected_ancestors.add(parent.as_posix())
                parent = parent.parent
        else:
            expected_ancestors.add(norm_path)

    return expected_projects, expected_ancestors


def _is_empty_dir_tree(path: Path) -> bool:
    """Return True if a directory contains no files (only empty subdirectories, if any)."""
    for _, _, filenames in os.walk(path):
        if filenames:
            return False
    return True


def check_local_tree(
    root: Node,
    dest: str | Path,
    safety_inspector: Optional[Callable[[Path], RepoSafetyStatus]] = None,
    remote_reader: Optional[Callable[[Path], list[str]]] = None,
) -> CheckResult:
    """Compare a local destination directory against the remote GitLab tree.

    Local repositories are matched to GitLab projects by their remote URL
    first and by relative path second, so existing clones are recognized
    even if they were created with a different naming strategy or layout.

    Args:
        root: Root node of the loaded GitLab tree.
        dest: Local destination directory path.
        safety_inspector: Optional callable to inspect orphaned repos (for testing).
        remote_reader: Optional callable returning remote URLs of a repo (for testing).

    Returns:
        CheckResult summarizing matched, missing, and orphaned entries.
    """
    dest_path = Path(dest)
    inspector = safety_inspector or inspect_repo_safety
    remote_reader = remote_reader or read_remote_urls
    expected_projects, expected_ancestors = _collect_expected_tree_paths(root)

    result = CheckResult(dest=dest_path)

    if not dest_path.exists():
        for rel_path, node in sorted(expected_projects.items()):
            result.missing.append(
                MissingRepo(
                    relative_path=rel_path,
                    full_path=dest_path / rel_path,
                    url=getattr(node, "url", ""),
                )
            )
        return result

    local_repos: dict[str, Path] = {}
    non_repo_leaf_dirs: list[tuple[str, Path]] = []

    def _scan(current_dir: Path) -> bool:
        """Scan directory recursively. Returns True if any git repo exists beneath it."""
        found_repo_below = False
        try:
            entries = sorted(current_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            log.warning("Could not scan directory %s: %s", current_dir, exc)
            return False

        subdirs = [e for e in entries if e.is_dir() and not e.is_symlink()]
        for subdir in subdirs:
            rel = subdir.relative_to(dest_path).as_posix()
            if subdir.name.startswith(".") and rel not in expected_projects and rel not in expected_ancestors:
                # Hidden dirs are not GitLab projects here (.git, .cache, .venv, ...).
                continue
            if _is_git_repo_dir(subdir):
                local_repos[rel] = subdir
                found_repo_below = True
            else:
                child_has_repo = _scan(subdir)
                if child_has_repo:
                    found_repo_below = True
                elif rel not in expected_projects and rel not in expected_ancestors:
                    non_repo_leaf_dirs.append((rel, subdir))

        return found_repo_below

    _scan(dest_path)

    # Index the tree by normalized remote (host, path) so local clones are
    # recognized regardless of folder naming, casing, or location under dest.
    known_hosts: set[str] = set()
    root_remote = parse_remote_url(getattr(root, "url", ""))
    if root_remote:
        known_hosts.add(root_remote[0])
    project_by_remote: dict[str, str] = {}
    for rel_path, node in expected_projects.items():
        parsed = parse_remote_url(getattr(node, "url", ""))
        if parsed:
            known_hosts.add(parsed[0])
            project_by_remote.setdefault(parsed[1], rel_path)
    scope = _common_namespace(list(project_by_remote))

    found_projects: set[str] = set()
    unmatched_local: list[tuple[str, Path, list[tuple[str, str]]]] = []
    for rel_path, full_path in sorted(local_repos.items()):
        remotes = [r for r in (parse_remote_url(u) for u in remote_reader(full_path)) if r]
        project = next(
            (project_by_remote[path] for host, path in remotes
             if host in known_hosts and path in project_by_remote),
            None,
        )
        if project is None and rel_path in expected_projects:
            # Path match is the fallback for repos without a recognizable remote.
            project = rel_path
        if project is None:
            unmatched_local.append((rel_path, full_path, remotes))
            continue
        found_projects.add(project)
        result.matched.append(rel_path)
        if project != rel_path:
            result.relocated.append(RelocatedRepo(relative_path=rel_path, expected_path=project))

    # 1. Expected projects without any local clone are missing
    for rel_path, node in sorted(expected_projects.items()):
        if rel_path not in found_projects:
            result.missing.append(
                MissingRepo(
                    relative_path=rel_path,
                    full_path=dest_path / rel_path,
                    url=getattr(node, "url", ""),
                )
            )

    # 2. Only repos from this GitLab instance and inside the tree's namespace
    # can be orphans; anything else is foreign and must never be pruned.
    for rel_path, full_path, remotes in unmatched_local:
        own = [path for host, path in remotes if host in known_hosts]
        if not remotes:
            reason = "no remote"
        elif not own:
            reason = "other git host"
        elif scope and not any(p == scope or p.startswith(scope + "/") for p in own):
            reason = f"outside {scope}/"
        else:
            reason = ""
        if reason:
            result.skipped_repos.append(
                SkippedRepo(relative_path=rel_path, full_path=full_path, reason=reason)
            )
            continue
        result.orphaned_repos.append(
            OrphanedRepo(
                relative_path=rel_path,
                full_path=full_path,
                safety=inspector(full_path),
            )
        )

    # 3. Classify non-repo directories outside the expected tree
    # Keep only top-most orphaned directories (avoid listing children of an already-listed dir)
    seen_roots: list[Path] = []
    for _, full_path in sorted(non_repo_leaf_dirs, key=lambda item: len(item[1].parts)):
        if any(parent in full_path.parents for parent in seen_roots):
            continue
        seen_roots.append(full_path)
        if _is_empty_dir_tree(full_path):
            result.orphaned_empty_dirs.append(full_path)
        else:
            result.untracked_dirs.append(full_path)

    return result


def print_check_report(result: CheckResult, *, show_prune_hint: bool = True) -> None:
    """Print a concise, human-readable check report to the terminal."""
    typer.echo(f"Checking local directory against GitLab tree: {result.dest}")
    typer.echo("")

    if not result.has_differences and not result.untracked_dirs and not result.relocated:
        count = len(result.matched)
        noun = "repository" if count == 1 else "repositories"
        typer.secho(
            f"✓ Local directory matches GitLab tree ({count} {noun} in sync).",
            fg=typer.colors.GREEN,
        )
        return

    typer.secho(
        f"✓ In sync: {len(result.matched)}",
        fg=typer.colors.GREEN,
    )

    if result.relocated:
        typer.echo("")
        typer.secho(
            f"In sync at a different local path ({len(result.relocated)}) - "
            "a normal sync would clone these again at the expected path:",
            fg=typer.colors.BLUE,
            bold=True,
        )
        for moved in result.relocated:
            typer.secho(f"  ~ {moved.relative_path}  (expected: {moved.expected_path})", fg=typer.colors.BLUE)

    if result.missing:
        typer.echo("")
        typer.secho(
            f"Missing locally ({len(result.missing)}) - in GitLab, not cloned yet:",
            fg=typer.colors.CYAN,
            bold=True,
        )
        for item in result.missing:
            typer.secho(f"  + {item.relative_path}", fg=typer.colors.CYAN)

    if result.orphaned_repos:
        typer.echo("")
        typer.secho(
            f"Orphaned local repositories ({len(result.orphaned_repos)}) - not in GitLab tree:",
            fg=typer.colors.YELLOW,
            bold=True,
        )
        for orphan in result.orphaned_repos:
            if orphan.safety.is_safe_to_remove:
                label = "bare, safe to remove" if orphan.safety.is_bare else "clean, safe to remove"
                typer.secho(
                    f"  - {orphan.relative_path}  [{label}]",
                    fg=typer.colors.YELLOW,
                )
            else:
                reasons = ", ".join(orphan.safety.warnings())
                typer.secho(
                    f"  ! {orphan.relative_path}  [KEEP - {reasons}]",
                    fg=typer.colors.RED,
                    bold=True,
                )

    if result.orphaned_empty_dirs:
        typer.echo("")
        typer.secho(
            f"Orphaned empty directories ({len(result.orphaned_empty_dirs)}):",
            fg=typer.colors.YELLOW,
            bold=True,
        )
        for dir_path in result.orphaned_empty_dirs:
            rel = dir_path.relative_to(result.dest).as_posix()
            typer.secho(f"  - {rel}/  [empty directory]", fg=typer.colors.YELLOW)

    if result.untracked_dirs:
        typer.echo("")
        typer.secho(
            f"Other non-git directories ({len(result.untracked_dirs)}) - skipped:",
            fg=typer.colors.BRIGHT_BLACK,
            bold=True,
        )
        for dir_path in result.untracked_dirs:
            rel = dir_path.relative_to(result.dest).as_posix()
            typer.echo(f"  ? {rel}/  [not a git repository]")

    if result.skipped_repos:
        typer.echo("")
        typer.secho(
            f"Repositories outside this GitLab tree ({len(result.skipped_repos)}) - skipped:",
            fg=typer.colors.BRIGHT_BLACK,
            bold=True,
        )
        for repo in result.skipped_repos:
            typer.echo(f"  ? {repo.relative_path}  [{repo.reason}]")

    typer.echo("")
    safe_count = len(result.safe_orphaned_repos) + len(result.orphaned_empty_dirs)
    unsafe_count = len(result.unsafe_orphaned_repos)
    typer.echo(
        f"Summary: {len(result.matched)} in sync "
        f"({len(result.relocated)} at different path), "
        f"{len(result.missing)} missing, "
        f"{len(result.orphaned_repos)} orphaned "
        f"({len(result.safe_orphaned_repos)} clean, {unsafe_count} with local changes), "
        f"{len(result.skipped_repos)} skipped"
    )

    if show_prune_hint and safe_count > 0:
        typer.echo("Hint: Run with --prune to interactively remove clean orphaned repositories.")


def _cleanup_empty_parents(start_dir: Path, stop_at: Path) -> None:
    """Remove empty parent directories walking upward until stop_at (exclusive)."""
    current = start_dir
    stop_resolved = stop_at.resolve()
    while True:
        try:
            if current.resolve() == stop_resolved:
                break
            if not current.exists() or any(current.iterdir()):
                break
            current.rmdir()
            current = current.parent
        except OSError:
            break


def prune_orphans(
    result: CheckResult,
    *,
    confirm_fn: Optional[Callable[[str], bool]] = None,
) -> list[Path]:
    """Interactively remove clean orphaned repositories and empty leftover directories.

    Repositories with uncommitted changes, unpushed commits, stashes, or
    inspection errors are never deleted.

    Args:
        result: CheckResult from `check_local_tree`.
        confirm_fn: Optional confirmation callback (defaults to `typer.confirm`).

    Returns:
        List of deleted paths.
    """
    safe_repos = result.safe_orphaned_repos
    unsafe_repos = result.unsafe_orphaned_repos
    empty_dirs = result.orphaned_empty_dirs

    if unsafe_repos:
        typer.echo("")
        typer.secho(
            f"Skipping {len(unsafe_repos)} orphaned repo(s) with local changes/unpushed commits:",
            fg=typer.colors.RED,
            bold=True,
        )
        for orphan in unsafe_repos:
            reasons = ", ".join(orphan.safety.warnings())
            typer.secho(f"  ! {orphan.relative_path} ({reasons})", fg=typer.colors.RED)

    targets: list[Path] = [repo.full_path for repo in safe_repos] + list(empty_dirs)
    if not targets:
        typer.echo("")
        typer.echo("Nothing safe to prune.")
        return []

    typer.echo("")
    typer.secho(
        f"The following {len(targets)} item(s) will be permanently deleted:",
        fg=typer.colors.YELLOW,
        bold=True,
    )
    for target in targets:
        rel = target.relative_to(result.dest).as_posix()
        typer.echo(f"  - {rel}")

    ask = confirm_fn or (lambda prompt: typer.confirm(prompt, default=False))
    if not ask("Delete these orphaned repositories/directories?"):
        typer.echo("Aborted. Nothing was deleted.")
        return []

    deleted: list[Path] = []
    for target in targets:
        try:
            if target.exists():
                shutil.rmtree(target)
                deleted.append(target)
                _cleanup_empty_parents(target.parent, result.dest)
        except OSError as exc:
            typer.secho(f"Failed to delete {target}: {exc}", fg=typer.colors.RED, err=True)

    typer.secho(
        f"✓ Removed {len(deleted)} orphaned item(s).",
        fg=typer.colors.GREEN,
    )
    return deleted
