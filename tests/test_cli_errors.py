"""CLI error handling, validation and option wiring."""

from types import SimpleNamespace
from unittest import mock

import pytest
import typer
from typer.testing import CliRunner

from gitlabber import cli
from gitlabber.archive import ArchivedResults
from gitlabber.exceptions import GitlabberAuthenticationError, GitlabberGitError
from gitlabber.format import PrintFormat
from gitlabber.method import CloneMethod
from gitlabber.naming import FolderNaming

runner = CliRunner()


def _settings(**overrides):
    values = dict(token=None, url=None, method=None, naming=None, includes=None,
                  excludes=None, concurrency=None, api_concurrency=None, api_rate_limit=None)
    values.update(overrides)
    return SimpleNamespace(**values)


def _run(settings=None, **overrides):
    kwargs = dict(
        dest="/tmp/dest", token="glpat-SECRET", hide_token=False, url="https://gl.example.com",
        verbose=False, file=None, concurrency=None, api_concurrency=None, api_rate_limit=None,
        print_tree_only=False, print_format=PrintFormat.TREE, naming=FolderNaming.NAME,
        method=CloneMethod.SSH, archived=ArchivedResults.INCLUDE, include=None, exclude=None,
        recursive=False, use_fetch=False, mirror=False, include_shared=True, group_search=None,
        user_projects=False, git_options=None, fail_fast=False,
        settings=settings or _settings(),
    )
    kwargs.update(overrides)
    return cli.run_gitlabber(**kwargs)


@pytest.fixture
def tree_cls():
    with mock.patch("gitlabber.cli.GitlabTree") as tree, \
            mock.patch("gitlabber.cli.config_logging"):
        tree.return_value.is_empty.return_value = False
        yield tree


def test_gitlabber_error_exits_1_with_message_and_suggestion(tree_cls, capsys):
    tree_cls.side_effect = GitlabberAuthenticationError("Failed to authenticate", "Check your token")
    with pytest.raises(typer.Exit) as excinfo:
        _run()
    assert excinfo.value.exit_code == 1
    err = capsys.readouterr().err
    assert "Failed to authenticate" in err
    assert "Check your token" in err
    assert "glpat-SECRET" not in err


def test_sync_failure_exits_1(tree_cls, capsys):
    tree_cls.return_value.sync_tree.side_effect = GitlabberGitError("1 of 2 projects failed to sync: /g/p")
    with pytest.raises(typer.Exit) as excinfo:
        _run()
    assert excinfo.value.exit_code == 1
    assert "1 of 2 projects failed to sync" in capsys.readouterr().err


def test_api_rate_limit_from_env_and_option(tree_cls):
    _run(settings=_settings(api_rate_limit=500))
    assert tree_cls.call_args.kwargs["config"].api_rate_limit == 500

    _run(settings=_settings(api_rate_limit=500), api_rate_limit=100)
    assert tree_cls.call_args.kwargs["config"].api_rate_limit == 100


def test_out_of_range_env_concurrency_is_a_clean_error(tree_cls, capsys):
    with pytest.raises(typer.Exit) as excinfo:
        _run(settings=_settings(api_concurrency=50))
    assert excinfo.value.exit_code == 1
    assert "api_concurrency" in capsys.readouterr().err
    tree_cls.assert_not_called()


def test_file_mode_needs_no_url_or_token(tree_cls):
    with mock.patch("gitlabber.cli.TokenStorage") as storage:
        storage.return_value.is_available.return_value = False
        _run(file="tree.yaml", url=None, token=None)
    config = tree_cls.call_args.kwargs["config"]
    assert config.in_file == "tree.yaml"
    assert config.url == "" and config.token == ""


def test_api_concurrency_option_range():
    with mock.patch("gitlabber.cli.GitlabberSettings", return_value=_settings()), \
            mock.patch("gitlabber.cli.GitlabTree") as tree:
        result = runner.invoke(cli.app, ["-t", "x", "-u", "https://gl.example.com", "-p",
                                         "--api-concurrency", "50"])
    assert result.exit_code == 2
    assert "between 1 and 20" in result.output
    tree.assert_not_called()


def test_invalid_env_settings_are_a_clean_error():
    with mock.patch.dict("os.environ", {"GITLABBER_GIT_CONCURRENCY": "-1"}):
        result = runner.invoke(cli.app, ["-p"])
    assert result.exit_code == 1
    assert "Invalid configuration" in result.output
    assert "Traceback" not in result.output


def test_tracebacks_do_not_show_locals():
    assert cli.app.pretty_exceptions_show_locals is False
