"""Redact local worktree paths before posting content to external services.

Prevents host filesystem paths from leaking into GitHub/Azure comments,
PR titles, and PR bodies.
"""
from __future__ import annotations

import os
import re

_TOKEN_RE = re.compile(r"(?:[A-Za-z]:)?[\\/][^\s'\"]*")


def _worktree_leaf() -> str:
    """Return the leaf directory name used for worktree storage."""
    worktree_dir = os.environ.get("WORKTREE_DIR")
    if not worktree_dir:
        # Lazy import avoids import-order cycles with config.py.
        from autoswe.core.config import load_config

        worktree_dir = load_config().get("WORKTREE_DIR") or "worktrees"
    if worktree_dir.startswith("/") or (len(worktree_dir) > 1 and worktree_dir[1] == ":"):
        leaf = worktree_dir.rstrip("/\\").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
        return leaf or "worktrees"
    return worktree_dir


def redact_worktree_paths(text: str) -> str:
    """Mask local worktree root paths in *text* so they don't leak host info.

    Replaces any path token containing the worktree leaf directory so that
    everything up to (and including) the parent of the leaf becomes ``"..."``,
    preserving the relative tail after the leaf for readability.

    The ``leaf`` is derived from the ``WORKTREE_DIR`` environment variable
    (falling back to ``config/autoswe.env``, then ``"worktrees"``; basename
    if absolute, else the value itself).

    Idempotent: text already carrying a ``".../`` prefix will not re-match.
    No-op when the text contains no worktree paths.
    """
    leaf = _worktree_leaf()
    if not leaf or leaf not in text:
        return text

    leaf_re = re.compile(rf"[\\/]{re.escape(leaf)}(?=[\\/])")

    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        first_slash = token.find("/")
        first_backslash = token.find("\\")
        if first_slash == -1:
            first_sep = first_backslash
        elif first_backslash == -1:
            first_sep = first_slash
        else:
            first_sep = min(first_slash, first_backslash)
        if first_sep == -1:
            return token
        m = leaf_re.search(token[first_sep + 1:])
        if m is None:
            return token
        return f".../{leaf}{token[first_sep + 1 + m.end():]}"

    return _TOKEN_RE.sub(_replace, text)


def redact_outbound(text: str) -> str:
    """Redact worktree paths AND sensitive credentials before posting outbound.

    Single chokepoint for any content that leaves the process to an external
    service (issue comments, PR titles/bodies).  Applies
    :func:`redact_worktree_paths` first, then ``mask_sensitive`` so that
    credential-bearing URLs (e.g. clone URLs with an embedded PAT that surface
    in ``CalledProcessError`` messages or git stderr) are scrubbed in the same
    pass — no future caller can bypass either transform.
    """
    # Lazy import: logging_utils is imported early across the codebase; keeping
    # the mask_sensitive import inside the function avoids any module-load-time
    # ordering concern for redact.py.
    from autoswe.core.logging_utils import mask_sensitive

    return mask_sensitive(redact_worktree_paths(text))
