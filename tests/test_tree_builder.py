"""Tests for GitlabTreeBuilder discovery and TreeFilter, using fake GitLab objects."""

import threading
import time
from types import SimpleNamespace

import pytest
from anytree import Node
from gitlab.exceptions import GitlabGetError

from gitlabber.exceptions import GitlabberTreeError
from gitlabber.method import CloneMethod
from gitlabber.naming import FolderNaming
from gitlabber.progress import ProgressBar
from gitlabber.tree_builder import GitlabTreeBuilder, TreeFilter


class FakeList:
    def __init__(self, items=(), delay=0.0, on_list=None):
        self.items = list(items)
        self.delay = delay
        self.on_list = on_list

    def list(self, **kwargs):
        if self.on_list:
            self.on_list()
        if self.delay:
            time.sleep(self.delay)
        search = kwargs.get("search")
        if search:
            return [i for i in self.items if search in i.name]
        return list(self.items)


def project(pid, name):
    return SimpleNamespace(
        id=pid,
        name=name,
        path=name,
        http_url_to_repo=f"https://gl.example.com/{name}.git",
        ssh_url_to_repo=f"git@gl.example.com:{name}.git",
    )


def group(gid, name, *, parent=None, subgroups=(), projects=(), shared=(), delay=0.0, on_list=None):
    full_path = f"{parent.full_path}/{name}" if parent else name
    full_name = f"{parent.full_name} / {name.title()}" if parent else name.title()
    g = SimpleNamespace(
        id=gid,
        name=name,
        path=name,
        full_path=full_path,
        full_name=full_name,
        web_url=f"https://gl.example.com/{full_path}",
        parent_id=parent.id if parent else None,
    )
    g.subgroups = FakeList(subgroups, delay, on_list)
    g.projects = FakeList(projects, delay, on_list)
    g.shared_projects = FakeList(shared)
    return g


class FakeGitlab:
    def __init__(self, listed_groups, all_groups=None):
        registry = {g.id: g for g in (all_groups or listed_groups)}
        self.groups = SimpleNamespace(
            list=lambda **kw: FakeList(listed_groups).list(**kw),
            get=lambda gid: registry[gid],
        )


def builder(gitlab, api_concurrency=5, naming=FolderNaming.PATH, error_handler=None):
    return GitlabTreeBuilder(
        gitlab,
        progress=ProgressBar("test", True),
        naming=naming,
        method=CloneMethod.SSH,
        archived=None,
        include_shared=True,
        hide_token=True,
        token="tkn",
        error_handler=error_handler,
        api_concurrency=api_concurrency,
    )


def leaf_paths(root):
    return sorted(n.root_path for n in root.leaves)


@pytest.mark.parametrize("api_concurrency", [1, 8])
def test_wide_tree_loses_no_nodes(api_concurrency):
    """Many subgroups and projects attached concurrently to the same parents."""
    all_groups = []
    top = []
    for t in range(6):
        parent = group(1000 + t, f"top{t}")
        subs = []
        for s in range(15):
            sub = group(t * 100 + s, f"sub{s}", parent=parent,
                        projects=[project(t * 10000 + s * 100 + p, f"p{p}") for p in range(8)])
            subs.append(sub)
        parent.subgroups = FakeList(subs)
        parent.projects = FakeList([project(900000 + t * 100 + p, f"tp{p}") for p in range(10)])
        top.append(parent)
        all_groups += [parent] + subs

    root = builder(FakeGitlab(top, all_groups), api_concurrency).build_from_gitlab("https://gl", None)

    assert len(root.leaves) == 6 * (15 * 8 + 10)
    assert len(set(leaf_paths(root))) == len(root.leaves)


def test_deep_tree_uses_bounded_threads():
    """Discovery of a deep hierarchy never runs more than api_concurrency workers."""
    active = set()
    peak = [0]
    lock = threading.Lock()

    def on_list():
        with lock:
            active.add(threading.get_ident())
            peak[0] = max(peak[0], len(active))

    all_groups = []

    def build(level, parent, prefix):
        g = group(len(all_groups) + 1, f"{prefix}", parent=parent, delay=0.001, on_list=on_list)
        all_groups.append(g)
        if level < 5:
            g.subgroups = FakeList([build(level + 1, g, f"g{level}_{i}") for i in range(3)], 0.001, on_list)
        g.projects = FakeList([project(100000 + len(all_groups), "p")], 0.001, on_list)
        return g

    top = build(0, None, "root")
    baseline = threading.active_count()
    root = builder(FakeGitlab([top], all_groups), api_concurrency=3).build_from_gitlab("https://gl", None)

    # 1 + 3 + 9 + 27 + 81 + 243 groups, one project each
    assert len(root.leaves) == sum(3 ** i for i in range(6))
    assert peak[0] <= 3
    assert threading.active_count() <= baseline


def test_shared_projects_are_not_duplicated():
    own = project(1, "own")
    shared = project(2, "shared")
    other_shared = project(3, "other")
    g = group(10, "team", projects=[own, shared], shared=[shared, other_shared])

    root = builder(FakeGitlab([g])).build_from_gitlab("https://gl", None)

    assert leaf_paths(root) == ["/team/other", "/team/own", "/team/shared"]


def test_group_search_matching_subgroup_is_a_root():
    company = group(1, "company")
    backend = group(2, "backend", parent=company, projects=[project(5, "api")])
    company.subgroups = FakeList([backend])

    gl = FakeGitlab([company, backend], [company, backend])
    root = builder(gl).build_from_gitlab("https://gl", "backend")

    # Only the subgroup matches; it keeps its full path on disk
    assert leaf_paths(root) == ["/company/backend/api"]


def test_subgroup_membership_only_with_name_naming():
    company = group(1, "company")
    backend = group(2, "backend", parent=company, projects=[project(5, "api")])

    # The user can only see the subgroup
    root = builder(FakeGitlab([backend]), naming=FolderNaming.NAME).build_from_gitlab("https://gl", None)

    assert leaf_paths(root) == ["/Company/Backend/api"]


def test_subgroup_with_listed_ancestor_is_not_duplicated():
    company = group(1, "company")
    middle = group(2, "middle", parent=company)
    deep = group(3, "deep", parent=middle, projects=[project(5, "api")])
    company.subgroups = FakeList([middle])
    middle.subgroups = FakeList([deep])

    # A search that returns the top group and the deep subgroup, not the middle one
    root = builder(FakeGitlab([company, deep], [company, middle, deep])).build_from_gitlab("https://gl", None)

    assert leaf_paths(root) == ["/company/middle/deep/api"]


def test_failed_subgroup_fetch_is_dropped_and_reported():
    errors = []
    company = group(1, "company")
    broken = group(2, "broken", parent=company)
    ok = group(3, "ok", parent=company, projects=[project(5, "api")])
    company.subgroups = FakeList([broken, ok])
    gl = FakeGitlab([company], [company, ok])  # broken is not fetchable

    def get(gid):
        if gid == 2:
            raise GitlabGetError(response_code=404, error_message="Not Found")
        return {1: company, 3: ok}[gid]

    gl.groups.get = get
    root = builder(gl, error_handler=lambda msg, exc: errors.append(msg)).build_from_gitlab("https://gl", None)

    assert leaf_paths(root) == ["/company/ok/api"]
    assert len(errors) == 1 and "404 error while getting subgroup" in errors[0]


def test_fail_fast_error_in_task_propagates():
    company = group(1, "company")
    sub = group(2, "sub", parent=company)
    company.subgroups = FakeList([sub])
    gl = FakeGitlab([company], [company])

    def get(gid):
        raise GitlabGetError(response_code=403, error_message="Forbidden")

    gl.groups.get = get

    def fail_fast(msg, exc):
        raise GitlabberTreeError(msg) from exc

    with pytest.raises(GitlabberTreeError, match="Forbidden"):
        builder(gl, error_handler=fail_fast).build_from_gitlab("https://gl", None)


def _sample_tree():
    root = Node("", root_path="", type="root")
    for gname, children in {
        "team": {"legacy": ["old1", "old2"], "core": ["api", "web"]},
        "other": {"misc": ["tool"]},
    }.items():
        g = Node(gname, parent=root, root_path=f"/{gname}", type="group")
        for sname, projects in children.items():
            s = Node(sname, parent=g, root_path=f"/{gname}/{sname}", type="subgroup")
            for p in projects:
                Node(p, parent=s, root_path=f"/{gname}/{sname}/{p}", type="project")
    return root


def test_exclude_pattern_matching_a_group_removes_its_subtree():
    root = _sample_tree()
    TreeFilter(excludes=["/team/legacy"]).apply(root)
    assert leaf_paths(root) == ["/other/misc/tool", "/team/core/api", "/team/core/web"]


def test_include_pattern_matching_a_group_keeps_its_subtree():
    root = _sample_tree()
    TreeFilter(includes=["/team/core"], excludes=["/team/core/web"]).apply(root)
    assert leaf_paths(root) == ["/team/core/api"]


def test_include_pattern_matching_projects_still_works():
    root = _sample_tree()
    TreeFilter(includes=["/team/*/old1"]).apply(root)
    assert leaf_paths(root) == ["/team/legacy/old1"]
