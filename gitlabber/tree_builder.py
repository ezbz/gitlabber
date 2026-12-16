"""Helpers for building and filtering the GitLab tree."""

from __future__ import annotations

from pathlib import Path
import concurrent.futures
import logging
import threading
from typing import Any, Callable, List, Optional

import globre
import yaml
from anytree import Node
from anytree.importer import DictImporter
from gitlab.exceptions import GitlabGetError, GitlabListError

from .exceptions import GitlabberTreeError
from .method import CloneMethod
from .naming import FolderNaming
from .progress import ProgressBar
from .url_builder import build_project_url


# Functional predicate builders
def create_pattern_matcher(patterns: List[str]) -> Callable[[str], bool]:
    """Create a pure function that matches a path against glob patterns.
    
    Args:
        patterns: List of glob patterns to match against
        
    Returns:
        A function that takes a path and returns True if it matches any pattern
    """
    if not patterns:
        return lambda _: False
    
    compiled_patterns = patterns
    
    def matches(path: str) -> bool:
        return any(globre.match(pattern, path) for pattern in compiled_patterns)
    
    return matches


def create_include_predicate(includes: Optional[List[str]]) -> Callable[[Node], bool]:
    """Create a predicate function that checks if a node should be included.
    
    Args:
        includes: List of include patterns (None or empty means include all)
        
    Returns:
        A function that takes a Node and returns True if it should be included
    """
    if not includes:
        return lambda _: True
    
    matcher = create_pattern_matcher(includes)
    return lambda node: matcher(node.root_path)


def create_exclude_predicate(excludes: Optional[List[str]]) -> Callable[[Node], bool]:
    """Create a predicate function that checks if a node should be excluded.
    
    Args:
        excludes: List of exclude patterns
        
    Returns:
        A function that takes a Node and returns True if it should be excluded
    """
    if not excludes:
        return lambda _: False
    
    matcher = create_pattern_matcher(excludes)
    return lambda node: matcher(node.root_path)


def compose_predicates(
    include_pred: Callable[[Node], bool],
    exclude_pred: Callable[[Node], bool]
) -> Callable[[Node], bool]:
    """Compose include and exclude predicates into a single filter predicate.
    
    Args:
        include_pred: Predicate for inclusion check
        exclude_pred: Predicate for exclusion check
        
    Returns:
        A function that returns True if node should be kept (included and not excluded)
    """
    def should_keep(node: Node) -> bool:
        if exclude_pred(node):
            return False
        return include_pred(node)
    
    return should_keep


def filter_tree_functional(
    root: Node,
    include_pred: Callable[[Node], bool],
    exclude_pred: Callable[[Node], bool],
) -> None:
    """Filter a tree in-place using include/exclude predicates.

    Patterns apply to projects and groups alike:

    * a node (project or group) matching an exclude predicate is removed
      together with its whole subtree;
    * a group matching an include predicate keeps its whole subtree
      (excludes are still applied inside it);
    * a project is kept when it, or one of its ancestors, is included;
    * a group with no remaining children is kept only if it is included.

    Args:
        root: Root node of the tree to filter (never removed itself)
        include_pred: Returns True if the node is explicitly included
        exclude_pred: Returns True if the node is excluded
    """
    def process_node(node: Node, ancestor_included: bool) -> None:
        for child in list(node.children):
            if exclude_pred(child):
                child.parent = None
                continue
            included = ancestor_included or include_pred(child)
            if not child.is_leaf:
                process_node(child, included)
                # It may have become a leaf if all its children were removed
                if child.is_leaf and not included:
                    child.parent = None
            elif not included:
                child.parent = None

    process_node(root, False)


class TreeFilter:
    """Apply include/exclude filters to a tree using a functional approach."""

    def __init__(
        self,
        includes: Optional[List[str]] = None,
        excludes: Optional[List[str]] = None,
    ):
        """Initialize the filter with include/exclude patterns.
        
        Args:
            includes: List of glob patterns to include (None/empty = include all)
            excludes: List of glob patterns to exclude
        """
        self.includes = includes or []
        self.excludes = excludes or []
        
        # Build functional predicates
        self._include_pred = create_include_predicate(self.includes)
        self._exclude_pred = create_exclude_predicate(self.excludes)

    def apply(self, root: Node) -> None:
        """Apply the filter to the tree, removing nodes that don't match.
        
        Args:
            root: Root node of the tree to filter
        """
        filter_tree_functional(root, self._include_pred, self._exclude_pred)


class GitlabTreeBuilder:
    """Builds the tree structure from different sources.

    Discovery from GitLab runs as independent tasks (one per group or
    subgroup) on a single bounded thread pool of ``api_concurrency`` workers.
    Tasks never wait on each other, so the number of threads stays bounded
    whatever the depth of the group hierarchy. All tree mutations go through
    a lock because anytree is not thread-safe.
    """

    def __init__(
        self,
        gitlab,
        *,
        progress: ProgressBar,
        naming: Optional[FolderNaming],
        method: CloneMethod,
        archived: Optional[bool],
        include_shared: bool,
        hide_token: bool,
        token: str,
        logger: Optional[logging.Logger] = None,
        error_handler: Optional[Callable[[str, Optional[Exception]], None]] = None,
        api_concurrency: int = 5,
    ):
        self.gitlab = gitlab
        self.progress = progress
        self.naming = naming or FolderNaming.NAME
        self.method = method
        self.archived = archived
        self.include_shared = include_shared
        self.hide_token = hide_token
        self.token = token
        self.log = logger or logging.getLogger(__name__)
        self.error_handler = error_handler
        self.api_concurrency = max(1, api_concurrency or 1)
        self._tree_lock = threading.RLock()
        self._pool: Optional[concurrent.futures.ThreadPoolExecutor] = None
        self._pending_lock = threading.Lock()
        self._pending: list[tuple[concurrent.futures.Future, str]] = []

    def _handle_error(self, message: str, exc: Optional[Exception]) -> None:
        if self.error_handler:
            self.error_handler(message, exc)
        else:
            if exc:
                self.log.error(message, exc_info=True)
            else:
                self.log.error(message)

    # ------------------------------------------------------------------
    # Task scheduling
    # ------------------------------------------------------------------
    def _spawn(self, description: str, fn: Callable[..., None], *args: Any) -> None:
        """Run ``fn(*args)`` on the shared pool, or inline when no pool is active."""
        if self._pool is None:
            fn(*args)
            return
        future = self._pool.submit(fn, *args)
        with self._pending_lock:
            self._pending.append((future, description))

    def _run_tasks(self, tasks: list[tuple[str, Callable[..., None], tuple]]) -> None:
        """Run the given tasks, and every task they spawn, to completion."""
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.api_concurrency) as pool:
            self._pool = pool
            try:
                for description, fn, args in tasks:
                    self._spawn(description, fn, *args)
                self._drain()
            except BaseException:
                pool.shutdown(wait=True, cancel_futures=True)
                raise
            finally:
                self._pool = None
                with self._pending_lock:
                    self._pending = []

    def _drain(self) -> None:
        # A task spawns its children before it completes, so once a batch has
        # completed, every task it spawned is already in self._pending.
        while True:
            with self._pending_lock:
                if not self._pending:
                    return
                batch, self._pending = self._pending, []
            for future, description in batch:
                try:
                    future.result()
                except GitlabberTreeError:
                    raise
                except Exception as exc:
                    self._handle_error(f"Error processing {description}: {exc}", exc)

    # ------------------------------------------------------------------
    # Builders
    # ------------------------------------------------------------------
    def build_from_gitlab(
        self, base_url: str, group_search: Optional[str]
    ) -> Node:
        root = Node("", root_path="", url=base_url, type="root")

        groups = list(self.gitlab.groups.list(
            as_list=False,
            archived=self.archived,
            get_all=True,
            search=group_search,
        ))

        root_groups = self._select_root_groups(groups)
        self.progress.init_progress(len(root_groups))

        self._run_tasks([
            (f"group {name}", self._process_group, (group, root, name))
            for group, name in root_groups
        ])

        self.progress.finish_progress()
        return root

    def _select_root_groups(self, groups: list) -> list[tuple[Any, str]]:
        """Pick the groups to start discovery from, with their node names.

        A group is a root if no ancestor of it is in the list: top-level
        groups, but also subgroups whose parent is not visible (a membership
        in a subgroup only) or not returned (``--group-search`` matching a
        subgroup). Groups with a listed ancestor are reached through it.
        Roots that are not top-level are named after their full path so
        their place in the hierarchy is kept on disk.
        """
        full_paths = {
            fp for g in groups
            if isinstance(fp := getattr(g, "full_path", None), str)
        }
        listed_ids = {getattr(g, "id", None) for g in groups}

        roots: list[tuple[Any, str]] = []
        for group in groups:
            if group.parent_id is None:
                roots.append((group, self._name_of(group)))
                continue
            full_path = getattr(group, "full_path", None)
            if isinstance(full_path, str):
                parts = full_path.split("/")
                has_listed_ancestor = any(
                    "/".join(parts[:i]) in full_paths for i in range(1, len(parts))
                )
            else:
                has_listed_ancestor = group.parent_id in listed_ids
            if not has_listed_ancestor:
                roots.append((group, self._qualified_name_of(group)))
        return roots

    def _name_of(self, obj) -> str:
        return obj.name if self.naming == FolderNaming.NAME else obj.path

    def _qualified_name_of(self, group) -> str:
        """Name of a group including its ancestors, e.g. ``company/backend``."""
        if self.naming == FolderNaming.NAME:
            full_name = getattr(group, "full_name", None)
            if isinstance(full_name, str) and full_name:
                return "/".join(part.strip() for part in full_name.split(" / "))
        else:
            full_path = getattr(group, "full_path", None)
            if isinstance(full_path, str) and full_path:
                return full_path
        return self._name_of(group)

    def _process_group(self, group, root: Node, name: Optional[str] = None) -> None:
        """Create a node for a root group and discover its children."""
        node = self._make_node("group", name or self._name_of(group), root, group.web_url)
        self.progress.show_progress_detailed(node.name, "group", "processing")
        self._expand(group, node)

    def _expand(self, group, node: Node) -> None:
        """Add a group's subgroups (expanded by spawned tasks) and projects."""
        self.get_subgroups(group, node)
        self.get_projects(group, node)

    def build_from_file(self, path: str) -> Node:
        file_path = Path(path)
        if not file_path.exists():
            raise GitlabberTreeError(f"Tree file does not exist: {path}")

        try:
            with file_path.open("r") as stream:
                data = yaml.safe_load(stream)
        except yaml.YAMLError as exc:
            raise GitlabberTreeError(f"Failed to parse YAML file {path}: {exc}") from exc

        if data is None:
            raise GitlabberTreeError(f"Tree file {path} is empty or invalid.")

        return DictImporter().import_(data)

    def build_from_user_projects(self, base_url: str) -> Node:
        root = Node("", root_path="", url=base_url, type="root")
        user = self.gitlab.users.get(self.gitlab.user.id)
        username = user.username
        projects = user.projects.list(
            as_list=False, archived=self.archived, get_all=True
        )
        self.progress.init_progress(len(projects))
        personal_root = self._make_node(
            "group",
            f"{username}-personal-projects",
            root,
            url=f"{base_url}/users/{username}/projects",
        )
        self.add_projects(personal_root, projects)
        return root

    # ------------------------------------------------------------------
    # Tree mutation (thread-safe)
    # ------------------------------------------------------------------
    def _root_path(self, node: Node) -> str:
        return "/".join(str(n.name) for n in node.path)

    def _make_node(self, type_: str, name: str, parent: Node, url: str) -> Node:
        with self._tree_lock:
            node = Node(name=name, parent=parent, url=url, type=type_)
            node.root_path = self._root_path(node)
        return node

    def _detach(self, node: Node) -> None:
        with self._tree_lock:
            node.parent = None

    def add_projects(self, parent: Node, projects) -> None:
        for project in projects:
            try:
                project_id = self._name_of(project)
                project_url = build_project_url(
                    http_url=project.http_url_to_repo,
                    ssh_url=project.ssh_url_to_repo,
                    method=self.method,
                    token=self.token,
                    hide_token=self.hide_token,
                    logger=self.log,
                )
                node = self._make_node("project", project_id, parent, project_url)
                self.progress.show_progress_detailed(node.name, "project", "adding")
            except AttributeError as exc:
                self._handle_error(
                    f"Failed to add project '{getattr(project, 'name', 'unknown')}': missing attribute - {exc}",
                    exc,
                )
                continue
            except Exception as exc:  # pragma: no cover
                self._handle_error(
                    f"Failed to add project '{getattr(project, 'name', 'unknown')}': {exc}",
                    exc,
                )
                continue

    # ------------------------------------------------------------------
    # GitLab API discovery
    # ------------------------------------------------------------------
    def get_projects(self, group, parent: Node) -> None:
        try:
            projects = list(group.projects.list(
                archived=self.archived, with_shared=self.include_shared, get_all=True
            ))

            if self.include_shared and hasattr(group, "shared_projects"):
                # with_shared=True usually already returns projects shared
                # with the group: add only the ones not seen yet.
                seen_ids = {
                    pid for p in projects
                    if (pid := getattr(p, "id", None)) is not None
                }
                for shared in group.shared_projects.list(get_all=True):
                    shared_id = getattr(shared, "id", None)
                    if shared_id is not None and shared_id in seen_ids:
                        continue
                    seen_ids.add(shared_id)
                    projects.append(shared)

            self.progress.update_progress_length(len(projects))
            self.add_projects(parent, projects)
        except GitlabListError as error:
            from .exceptions import format_error_with_suggestion
            error_type = 'api_permission'
            if error.response_code == 404:
                error_type = 'api_404'
            elif error.response_code == 503:
                error_type = 'api_503'
            error_msg, suggestion = format_error_with_suggestion(
                error_type,
                f"Error getting projects on {getattr(group, 'name', 'unknown')} id: "
                f"[{getattr(group, 'id', 'unknown')}] error message: [{error.error_message}]",
                {'group_name': getattr(group, 'name', 'unknown'), 'response_code': error.response_code}
            )
            self._handle_error(error_msg, error)

    def get_subgroups(self, group, parent: Node) -> None:
        """Add a node for each subgroup of ``group`` and schedule its expansion.

        Nodes are created right away (in API order, before the group's
        projects); fetching each subgroup's details and children runs as a
        separate task on the shared pool, or inline when no pool is active.

        Args:
            group: GitLab group object
            parent: Parent node in the tree
        """
        try:
            subgroups = list(group.subgroups.list(as_list=False, get_all=True))
        except GitlabListError as error:
            from .exceptions import format_error_with_suggestion
            if error.response_code == 404:
                error_msg, suggestion = format_error_with_suggestion(
                    'api_404',
                    f"{error.response_code} error while listing subgroup with name: "
                    f"{getattr(group, 'name', 'unknown')} [id: {getattr(group, 'id', 'unknown')}]. "
                    f"Message: {error.error_message}",
                    {'group_name': getattr(group, 'name', 'unknown')}
                )
            else:
                error_msg, suggestion = format_error_with_suggestion(
                    'api_permission',
                    f"Failed to get subgroups for group {getattr(group, 'name', 'unknown')}: {error.error_message}",
                    {'response_code': error.response_code}
                )
            self._handle_error(error_msg, error)
            return

        self.progress.update_progress_length(len(subgroups))
        for subgroup_def in subgroups:
            node = self._make_node(
                "subgroup", self._name_of(subgroup_def), parent, subgroup_def.web_url
            )
            self.progress.show_progress_detailed(node.name, "subgroup", "processing")
            self._spawn(
                f"subgroup {node.root_path}",
                self._expand_subgroup, subgroup_def, node, group,
            )

    def _expand_subgroup(self, subgroup_def, node: Node, parent_group) -> None:
        subgroup = self._fetch_subgroup_detail(subgroup_def, parent_group)
        if subgroup is None:
            self._detach(node)
            return
        self._expand(subgroup, node)

    def _fetch_subgroup_detail(self, subgroup_def, parent_group=None) -> Optional[Any]:
        """Fetch the full subgroup object (needed for its projects/subgroups).

        Args:
            subgroup_def: Subgroup definition from list
            parent_group: The group the subgroup was listed from

        Returns:
            Subgroup object or None if error
        """
        try:
            return self.gitlab.groups.get(subgroup_def.id)
        except GitlabGetError as error:
            from .exceptions import format_error_with_suggestion
            parent_name = getattr(parent_group, 'name', 'unknown')
            if error.response_code == 404:
                error_msg, suggestion = format_error_with_suggestion(
                    'api_404',
                    f"{error.response_code} error while getting subgroup "
                    f"[id: {getattr(subgroup_def, 'id', 'unknown')}] of group: "
                    f"{parent_name} [id: {getattr(parent_group, 'id', 'unknown')}]. "
                    f"Message: {error.error_message}",
                    {'group_name': parent_name}
                )
            else:
                error_msg, suggestion = format_error_with_suggestion(
                    'api_permission',
                    f"Error getting subgroup [id: {getattr(subgroup_def, 'id', 'unknown')}] "
                    f"of group {parent_name}: {error.error_message}",
                    {'response_code': error.response_code}
                )
            self._handle_error(error_msg, error)
            return None
