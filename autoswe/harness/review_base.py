"""Resolve the base ref used for review diffs."""
from __future__ import annotations


def resolve_review_diff_base(task: dict, repo_cfg: dict | None = None) -> str:
    """Return the branch that should be used as the review diff base.

    ``plan_branch`` normally records the reference branch from which the work
    branch was cut.  A value equal to the generated work branch is not a valid
    fork base: its remote-tracking ref normally matches ``HEAD``, producing an
    empty diff and hiding changes relative to the configured base.  In that
    case, fall back to the configured repository base branch.  Genuine pinned
    branches such as ``docs`` remain the review base.

    The caller should retain the three-dot diff form so Git compares ``HEAD``
    with the merge base of this ref and ``HEAD``.
    """
    base_branch = task.get("base_branch", "main")
    plan_branch = task.get("plan_branch")

    # Deferred import avoids a provider/prompt import cycle during module load.
    from autoswe.providers.factory import get_vcs

    vcs_cfg = dict(repo_cfg or {})
    vcs_cfg.setdefault("owner", task["owner"])
    vcs_cfg.setdefault("repo", task["repo"])
    vcs_cfg.setdefault("provider", "github")
    work_branch = get_vcs(vcs_cfg).branch_name(task["issue_number"])

    selected = plan_branch or base_branch
    if plan_branch == work_branch:
        selected = base_branch
    if selected == work_branch:
        # This also rejects a configured base_branch that names the feature
        # branch when no plan_branch fallback is available.
        raise ValueError(
            f"review base {selected!r} is the work branch; choose a different base"
        )
    return selected
