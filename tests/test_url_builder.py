from unittest import mock

from gitlabber.method import CloneMethod
from gitlabber.url_builder import build_project_url, select_project_url


def test_select_project_url_http():
    url = select_project_url(
        http_url="https://example.com/http.git",
        ssh_url="git@example.com:ssh.git",
        method=CloneMethod.HTTP,
    )
    assert url == "https://example.com/http.git"


def test_select_project_url_ssh():
    url = select_project_url(
        http_url="https://example.com/http.git",
        ssh_url="git@example.com:ssh.git",
        method=CloneMethod.SSH,
    )
    assert url == "git@example.com:ssh.git"


def test_build_project_url_with_token_injection():
    logger = mock.Mock()
    url = build_project_url(
        http_url="https://example.com/group/project.git",
        ssh_url="git@example.com:group/project.git",
        method=CloneMethod.HTTP,
        token="secret",
        hide_token=False,
        logger=logger,
    )
    assert url == "https://gitlab-token:secret@example.com/group/project.git"
    # The token must never reach the logs
    logger.debug.assert_called_with(
        "Generated URL: %s", "https://***@example.com/group/project.git"
    )


def test_build_project_url_hide_token():
    logger = mock.Mock()
    base_url = "https://example.com/group/project.git"
    url = build_project_url(
        http_url=base_url,
        ssh_url="git@example.com:group/project.git",
        method=CloneMethod.HTTP,
        token="secret",
        hide_token=True,
        logger=logger,
    )
    assert url == base_url
    logger.debug.assert_called_with("Hiding token from project url: %s", base_url)


def test_build_project_url_ssh_ignores_token():
    logger = mock.Mock()
    ssh_url = "git@example.com:group/project.git"
    url = build_project_url(
        http_url="https://example.com/group/project.git",
        ssh_url=ssh_url,
        method=CloneMethod.SSH,
        token="secret",
        hide_token=False,
        logger=logger,
    )
    assert url == ssh_url
    logger.debug.assert_not_called()


def test_build_project_url_no_token():
    """Test build_project_url when token is None."""
    url = build_project_url(
        http_url="https://example.com/group/project.git",
        ssh_url="git@example.com:group/project.git",
        method=CloneMethod.HTTP,
        token=None,
        hide_token=False,
        logger=None,
    )
    assert url == "https://example.com/group/project.git"


def test_build_project_url_no_logger():
    """Test build_project_url when logger is None (uses default logger)."""
    url = build_project_url(
        http_url="https://example.com/group/project.git",
        ssh_url="git@example.com:group/project.git",
        method=CloneMethod.HTTP,
        token="secret",
        hide_token=False,
        logger=None,
    )
    assert url == "https://gitlab-token:secret@example.com/group/project.git"



def test_mask_credentials_in_text():
    from gitlabber.url_builder import mask_credentials
    text = "Cmd('git') failed: git clone -- https://gitlab-token:glpat-X@gl.com/a/b.git /dest"
    assert mask_credentials(text) == "Cmd('git') failed: git clone -- https://***@gl.com/a/b.git /dest"
    assert mask_credentials("git@gl.com:a/b.git") == "git@gl.com:a/b.git"
    assert mask_credentials("") == ""


def test_strip_and_inject_credentials():
    from gitlabber.url_builder import inject_token, strip_url_credentials
    assert strip_url_credentials("https://gitlab-token:T@gl.com:8443/a.git") == "https://gl.com:8443/a.git"
    assert strip_url_credentials("git@gl.com:a.git") == "git@gl.com:a.git"
    assert inject_token("https://gl.com/a.git", "T") == "https://gitlab-token:T@gl.com/a.git"
    assert inject_token("https://u:p@gl.com/a.git", "T") == "https://u:p@gl.com/a.git"
    assert inject_token("git@gl.com:a.git", "T") == "git@gl.com:a.git"


def test_masking_formatter_masks_messages_and_tracebacks():
    import logging
    from gitlabber.url_builder import CredentialMaskingFormatter
    formatter = CredentialMaskingFormatter("%(message)s")
    try:
        raise RuntimeError("clone of https://gitlab-token:SECRET@gl.com/a.git failed")
    except RuntimeError:
        import sys
        record = logging.LogRecord(
            "x", logging.ERROR, __file__, 1, "url %s", ("https://u:SECRET@gl.com",), sys.exc_info()
        )
    output = formatter.format(record)
    assert "SECRET" not in output
    assert "https://***@gl.com" in output
