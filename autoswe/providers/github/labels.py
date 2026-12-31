"""GitHub label management helpers (depends one-way on tracking.labels)."""
from __future__ import annotations

from autoswe.core.logging_utils import log
from autoswe.providers.github.api import gh_get, gh_get_all, gh_post, gh_put
from autoswe.tracking.labels import _PREFIX, AUTOSWE_LABELS, _validate_status


def _ensure_repo_labels(owner: str, repo: str, token: str) -> None:
    """Ensure all autoswe:* labels exist in the repo."""
    existing = gh_get_all(f"/repos/{owner}/{repo}/labels", token)
    existing_names = {lb["name"] for lb in existing}
    for name, props in AUTOSWE_LABELS.items():
        if name not in existing_names:
            gh_post(f"/repos/{owner}/{repo}/labels", token, {
                "name": name, "color": props["color"], "description": props["description"]
            })
            log(f"[LABEL] Created {name} in {owner}/{repo}")


def _set_autoswe_status(owner: str, repo: str, issue_number: int, status_label: str, token: str) -> None:
    """Set autoSWE status label, preserving non-status labels."""
    _validate_status(status_label)
    current = gh_get(f"/repos/{owner}/{repo}/issues/{issue_number}/labels", token)
    non_status = [lb["name"] for lb in current if not lb["name"].startswith(_PREFIX)]
    new_labels = [*non_status, status_label]
    gh_put(f"/repos/{owner}/{repo}/issues/{issue_number}/labels", token, {"labels": new_labels})
    log(f"[LABEL] {owner}/{repo}#{issue_number} -> {status_label}")


def _get_autoswe_status(labels: list):
    """Extract current status from labels list."""
    for label in labels:
        name = label if isinstance(label, str) else label.get("name", "")
        if name.startswith(_PREFIX):
            return name.replace(_PREFIX, "")
    return None
