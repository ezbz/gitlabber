"""Utilities for building repository clone URLs."""

from __future__ import annotations

import logging
import re
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

from .method import CloneMethod

LogLike = logging.Logger

# Matches the userinfo part ("user:password@") of any scheme://userinfo@host URL.
_URL_CREDENTIALS_RE = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+@")


def mask_credentials(text: str) -> str:
    """Replace credentials embedded in any URL inside ``text`` with ``***``.

    Use this before logging or displaying anything that may contain a clone
    URL, a git command line or an error message produced by git.
    """
    if not text:
        return text
    return _URL_CREDENTIALS_RE.sub(r"\g<scheme>***@", str(text))


def strip_url_credentials(url: str) -> str:
    """Return ``url`` without any ``user:password@`` part."""
    if not url or "@" not in url:
        return url
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.username and not parts.password:
        return url
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


def inject_token(url: str, token: str) -> str:
    """Embed ``token`` in an HTTP(S) URL that carries no credentials yet."""
    if not url or not token:
        return url
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or parts.username or parts.password:
        return url
    return _inject_token(url, token)


class CredentialMaskingFormatter(logging.Formatter):
    """Logging formatter that masks credentials embedded in URLs.

    Masks the whole formatted record, so messages, arguments and tracebacks
    (including git command lines logged by GitPython) are covered.
    """

    def format(self, record: logging.LogRecord) -> str:
        return mask_credentials(super().format(record))


def _inject_token(url: str, token: str) -> str:
    """Inject a masked token into the provided HTTP URL."""
    return url.replace("://", f"://gitlab-token:{token}@")


def select_project_url(
    *,
    http_url: str,
    ssh_url: str,
    method: CloneMethod,
) -> str:
    """Select the appropriate base URL for a project based on clone method.
    
    Args:
        http_url: HTTP/HTTPS URL for the project
        ssh_url: SSH URL for the project
        method: Clone method to use (SSH or HTTP)
        
    Returns:
        The appropriate URL based on the clone method
    """
    if method is CloneMethod.SSH:
        return ssh_url
    return http_url


def build_project_url(
    *,
    http_url: str,
    ssh_url: str,
    method: CloneMethod,
    token: Optional[str],
    hide_token: bool,
    logger: Optional[LogLike] = None,
) -> str:
    """Build the final project URL with optional token injection.
    
    This function selects the appropriate URL based on the clone method
    and optionally injects a token for HTTP authentication. If hide_token
    is True, the token is not included in the URL (for security).
    
    Args:
        http_url: HTTP/HTTPS URL for the project
        ssh_url: SSH URL for the project
        method: Clone method to use (SSH or HTTP)
        token: Optional personal access token for HTTP authentication
        hide_token: If True, don't include token in URL even if provided
        logger: Optional logger instance for debug messages
        
    Returns:
        The final project URL ready for cloning
    """
    log = logger or logging.getLogger(__name__)
    base_url = select_project_url(http_url=http_url, ssh_url=ssh_url, method=method)

    if method is CloneMethod.HTTP and token:
        if hide_token:
            log.debug("Hiding token from project url: %s", base_url)
            return base_url

        tokenized_url = _inject_token(base_url, token)
        log.debug("Generated URL: %s", mask_credentials(tokenized_url))
        return tokenized_url

    return base_url

