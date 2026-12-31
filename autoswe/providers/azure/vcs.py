"""Azure DevOps VCSProvider — wraps Azure Repos REST API.

Handles clone URLs, branch naming, PR discovery, and PR creation via the
Azure DevOps REST API.
"""
from __future__ import annotations

import re

from autoswe.core.logging_utils import get_debug_logger
from autoswe.core.redact import redact_outbound
from autoswe.providers.azure.api import (
    _ado_api_version,
    _encode_path_segment,
    _normalize_azure_parts,
    ado_get,
    ado_patch_json,
    ado_post,
)
from autoswe.providers.base import Capability, CIFailure, CIStatus, LinkageState, PRResult

dbg = get_debug_logger()

# Azure Pipelines build statuses/results
_PENDING_STATUSES = {"notStarted", "inProgress", "postponed", "cancelling"}
_FAILURE_RESULTS = {"failed", "canceled"}
_SUCCESS_RESULTS = {"succeeded", "partiallySucceeded"}

# Azure PR mergeStatus values, mapped onto LinkageState.merge_state.
_MERGE_STATE_MAP = {
    "succeeded": "clean",
    "conflicts": "conflicts",
    "rejectedByPolicy": "conflicts",
    "failure": "conflicts",
    "queued": "pending",
    "notSet": "unknown",
}


def _issue_number_from_branch(branch: str) -> int | None:
    """Best-effort extraction of the issue number from the autoSWE branch
    naming convention (``autoswe/issue-{n}``) — the only place ADO's PR
    create/update calls learn which work item to link (edge E3), since
    ``VCSProvider.open_pull_request`` carries no issue number."""
    m = re.search(r"issue-(\d+)$", branch)
    return int(m.group(1)) if m else None


class AzureVCS:
    """Azure DevOps-backed VCS provider.

    ``repo_cfg`` must contain::

        {
            "provider": "azure",
            "org": "my-org",
            "project": "my-project",
            "repo": "my-repo",       # repo name within the project
            "pat": "azure_pat_here",
        }
    """

    def __init__(self, repo_cfg: dict):
        self._repo_cfg = repo_cfg
        self._pat = repo_cfg.get("pat") or repo_cfg.get("token", "")
        # Single source of org/project/repo partition (issue #168 F-08):
        # build_repo_cfg normalises the main path; _normalize_azure_parts
        # covers inline throwaway repo_cfg dicts that skip build_repo_cfg.
        self._org, self._project, self._repo = _normalize_azure_parts(repo_cfg)
        # Raw owner, kept only for the filesystem worktree layout when the
        # config is a degenerate 2-part shape (owner="o", repo="r") that
        # _normalize_azure_parts cannot split into org/project/repo.
        self._owner = repo_cfg.get("owner", "")

        # URL-encode for safe use in REST API request URLs
        self._org_enc = _encode_path_segment(self._org)
        self._project_enc = _encode_path_segment(self._project)
        self._repo_enc = _encode_path_segment(self._repo)

    # ---- Repo ID resolution (moved from AzureTracker; VCS-side since it
    # feeds web-URL construction) ----

    def resolve_repo_id(self) -> str | None:
        """Resolve the Git repository UUID for this repo.

        Azure DevOps web URLs require the repo UUID (not the display name)
        in the `_git/{repo-id}/...` path segment. This method queries the
        repos API, finds the repo matching self._repo by name, and returns
        its UUID. Result is cached on first successful call.

        Returns the UUID string, or None if lookup fails.
        """
        # The poll loop resolves the UUID once per repo and writes it back onto
        # repo_cfg["repo_id"] (loop.py) so every downstream URL builder reuses
        # it without a fresh API call. Prefer that shared value; it is also how
        # offline tests seed the UUID without hitting the network.
        seeded = self._repo_cfg.get("repo_id")
        if seeded:
            self._resolved_repo_id = seeded
            return seeded
        if getattr(self, "_resolved_repo_id", None) is not None:
            return self._resolved_repo_id
        try:
            repos_path = _ado_api_version(
                f"https://dev.azure.com/{self._org_enc}/{self._project_enc}/_apis/git/repositories"
            )
            result = ado_get(repos_path, self._pat)
            for repo_entry in result.get("value", []):
                if repo_entry.get("name", "").lower() == self._repo.lower():
                    self._resolved_repo_id = repo_entry.get("id", "")
                    return self._resolved_repo_id
        except RuntimeError as e:  # ADO API raises RuntimeError on HTTP error.
            dbg.warning(
                "resolve_repo_id: failed to resolve UUID for %s/%s: %s: %s",
                self._org, self._project, type(e).__name__, e,
            )
        return None

    def slug_prefix(self) -> str:
        return "ado"

    def pid_prefix(self) -> str:
        return "ado_"

    def worktree_path_parts(self) -> tuple[str, ...]:
        """Path parts for worktree/clone directories: (org, project, repo).

        For a fully-normalised config (from ``build_repo_cfg``) this is the
        three-part (org, project, repo). For a degenerate 2-part throwaway
        config (owner="o", repo="r") that never reached normalisation, fall
        back to (owner, repo) so the on-disk layout matches the pre-seam
        convention rather than collapsing to ``_repo``.
        """
        if not self._org and not self._project and self._owner:
            return (self._owner, self._repo)
        return (self._org, self._project, self._repo)

    def commit_url(self, commit_sha: str) -> str | None:
        """Clickable Azure DevOps commit URL, or None when parts are unset.

        Uses the resolved repo UUID when available, else the repo name.
        """
        org, project, repo = self._org, self._project, self._repo
        if org and project and repo:
            repo_id = self.resolve_repo_id()
            repo_e = _encode_path_segment(repo_id or repo)
            return (
                f"https://dev.azure.com/{_encode_path_segment(org)}/"
                f"{_encode_path_segment(project)}/_git/{repo_e}/commit/{commit_sha}"
            )
        return None

    def branch_url(self, branch: str) -> str | None:
        """Clickable Azure DevOps branch-view URL, or None when parts are unset."""
        org, project, repo = self._org, self._project, self._repo
        if org and project and repo:
            repo_id = self.resolve_repo_id()
            repo_e = _encode_path_segment(repo_id or repo)
            branch_e = _encode_path_segment(branch)
            return (
                f"https://dev.azure.com/{_encode_path_segment(org)}/"
                f"{_encode_path_segment(project)}/_git/{repo_e}?version=GB{branch_e}"
            )
        return None

    # ---- Protocol: VCSProvider ----

    def clone_url(self) -> str:
        """Return the full HTTPS clone URL with embedded PAT."""
        return (
            f"https://autoswe:{self._pat}@"
            f"dev.azure.com/{self._org_enc}/{self._project_enc}/_git/{self._repo_enc}"
        )

    def format_pr_ref(self, pr_url: str, number: int | None) -> str:
        """Return the PR reference to embed in a posted comment (``!N`` on Azure)."""
        if number is not None:
            return f"!{number}"
        tail = pr_url.rstrip("/").rsplit("/", 1)[-1]
        if tail.isdigit():
            return f"!{tail}"
        return pr_url

    def branch_name(self, issue_number: int) -> str:
        """Return the branch name for an issue."""
        return f"autoswe/issue-{issue_number}"

    def find_existing_pr(self, branch: str) -> PRResult | None:
        """Check if an active PR for the branch already exists.

        Returns the PR's **web** URL (see :meth:`_web_pr_url`), not the raw
        ``url`` field the list API returns — that field is the ``_apis/...``
        request URL, which is not the clickable link the user expects. The
        fresh-create path (:meth:`open_pull_request`) builds the same web URL,
        so a re-dispatched ``/pr`` posts a consistent link (issue #252 follow-up:
        the idempotent "already exists" comment used to show the raw API URL).
        """
        branch_enc = _encode_path_segment(branch)
        path = _ado_api_version(
            f"https://dev.azure.com/{self._org_enc}/{self._project_enc}/_apis/git/repositories/"
            f"{self._repo_enc}/pullrequests"
            f"?searchCriteria.sourceRefName=refs/heads/{branch_enc}"
            f"&searchCriteria.status=active"
        )
        result = ado_get(path, self._pat)
        prs = result.get("value", [])
        if prs:
            pr = prs[0]
            pr_id = pr.get("pullRequestId")
            return PRResult(
                number=pr_id,
                url=self._web_pr_url(pr_id),
            )
        return None

    def _web_pr_url(self, pr_id: int | None) -> str:
        """Build the clickable ADO web URL for a PR id.

        ADO's REST responses expose the ``_apis/...`` request URL in ``url``,
        which is not what a human wants to click. The web form is
        ``.../_git/{repo}/pullrequest/{id}`` — the same shape the browser and
        the open-PR path produce.
        """
        if not pr_id:
            return ""
        return f"https://dev.azure.com/{self._org_enc}/{self._project_enc}/_git/{self._repo_enc}/pullrequest/{pr_id}"

    def open_pull_request(
        self,
        branch: str,
        base: str,
        title: str,
        body: str,
        *,
        link_issue: bool = True,
    ) -> PRResult:
        """Open a pull request in Azure Repos."""
        path = _ado_api_version(
            f"https://dev.azure.com/{self._org_enc}/{self._project_enc}/_apis/git/repositories/"
            f"{self._repo_enc}/pullrequests"
        )
        pr_data = {
            "sourceRefName": f"refs/heads/{branch}",
            "targetRefName": f"refs/heads/{base}",
            "title": redact_outbound(title),
            "description": redact_outbound(body),
        }
        issue_num = _issue_number_from_branch(branch) if link_issue else None
        if issue_num is not None:
            # E3: link the PR to the work item at creation time so it never
            # depends on a separate follow-up call succeeding.
            pr_data["workItemRefs"] = [{"id": issue_num}]
        result = ado_post(path, self._pat, body=pr_data)
        # ADO returns the API URL in "url"; construct the clickable web URL instead
        pr_id = result.get("pullRequestId")
        return PRResult(
            number=pr_id,
            url=self._web_pr_url(pr_id),
        )

    def link_branch_to_issue(
        self,
        issue_number: int,
        commit_sha: str,
        branch: str,
    ) -> None:
        """Azure DevOps does not have an equivalent feature — no-op."""

    def _builds_url(self, branch: str) -> str:
        """Build the repo-scoped Azure Pipelines builds URL for *branch*."""
        branch_enc = _encode_path_segment(branch)
        repo_id = self.resolve_repo_id()
        repo_filter = (
            f"&repositoryId={_encode_path_segment(repo_id)}&repositoryType=TfsGit"
            if repo_id else ""
        )
        return _ado_api_version(
            f"https://dev.azure.com/{self._org_enc}/{self._project_enc}/_apis/build/builds"
            f"?branchName=refs/heads/{branch_enc}{repo_filter}&statusFilter=all&$top=20"
            f"&queryOrder=queueTimeDescending"
        )

    @staticmethod
    def _latest_builds_per_pipeline(builds: list[dict]) -> list[dict]:
        """Keep only the most recent build per pipeline definition."""
        latest: list[dict] = []
        seen: set = set()
        for b in builds:
            defn = b.get("definition") or {}
            key = defn.get("id")
            if key is None:
                key = defn.get("name")
            if key is None:
                key = b.get("id")
            if key is not None:
                if key in seen:
                    continue
                seen.add(key)
            latest.append(b)
        return latest

    def _build_url(self, build_id: int | str | None) -> str | None:
        if not build_id:
            return None
        return (
            f"https://dev.azure.com/{self._org_enc}/{self._project_enc}"
            f"/_build/results?buildId={build_id}"
        )

    def get_ci_status(self, branch: str, ref_sha: str | None = None) -> CIStatus:
        """Return aggregated CI status from the latest Azure Pipelines build per pipeline.

        ``ref_sha`` pins the verdict to a specific commit via each build's
        ``sourceVersion``: builds are queried by branch, not SHA, so when a
        latest build's ``sourceVersion`` differs from *ref_sha* that build is
        stale — it belongs to an older commit. If all latest builds are stale,
        reports ``state="pending", stale=True`` rather than trusting old
        results as green or red.
        """
        path = self._builds_url(branch)
        try:
            result = ado_get(path, self._pat)
        except Exception:
            # Fail-safe: the build API could not be consulted. Never report
            # "no CI" from a failed read — the gate blocks on state="error".
            return CIStatus(state="error", summary="could not query builds")

        builds = result.get("value", [])
        if not builds:
            return CIStatus(state="none", summary="no builds found")

        latest_builds = self._latest_builds_per_pipeline(builds)

        def _is_stale(b: dict) -> bool:
            sv = b.get("sourceVersion") or None
            return bool(ref_sha and sv and sv.lower() != str(ref_sha).lower())

        fresh = [b for b in latest_builds if not _is_stale(b)]
        if not fresh:
            first = latest_builds[0]
            name = (first.get("definition") or {}).get("name", "build")
            source_version = first.get("sourceVersion") or None
            build_url = self._build_url(first.get("id"))
            return CIStatus(
                state="pending", stale=True, head_sha=source_version,
                url=build_url, total=len(latest_builds), pending_count=0,
                summary=f"build '{name}' predates branch head (stale)",
            )

        failing: list[str] = []
        pending_count = 0
        success_count = 0
        first_fail_url: str | None = None
        first_pending_url: str | None = None
        first_success_url: str | None = None
        first_pending_name = "build"
        first_success_name = "build"
        head_sha = fresh[0].get("sourceVersion") or None
        fallback_url = self._build_url(fresh[0].get("id"))

        for b in fresh:
            name = (b.get("definition") or {}).get("name", "build")
            status = b.get("status")
            build_result = b.get("result")
            b_url = self._build_url(b.get("id"))
            if status in _PENDING_STATUSES:
                pending_count += 1
                if first_pending_url is None:
                    first_pending_url = b_url
                    first_pending_name = name
            elif build_result in _FAILURE_RESULTS:
                failing.append(name)
                if first_fail_url is None:
                    first_fail_url = b_url
            elif build_result in _SUCCESS_RESULTS:
                success_count += 1
                if first_success_url is None:
                    first_success_url = b_url
                    first_success_name = name

        total = len(fresh)
        if failing:
            summary = (
                f"build '{failing[0]}' failed" if total == 1
                else f"{len(failing)} build(s) failed: {', '.join(failing)}"
            )
            return CIStatus(
                state="failure", head_sha=head_sha,
                url=first_fail_url or fallback_url,
                total=total, failing=failing, pending_count=pending_count,
                summary=summary,
            )
        if pending_count:
            summary = (
                f"build '{first_pending_name}' in progress" if total == 1
                else f"{pending_count} build(s) in progress"
            )
            return CIStatus(
                state="pending", head_sha=head_sha,
                url=first_pending_url or fallback_url,
                total=total, pending_count=pending_count,
                summary=summary,
            )
        if success_count:
            summary = (
                f"build '{first_success_name}' succeeded" if total == 1
                else f"{success_count} build(s) succeeded"
            )
            return CIStatus(
                state="success", head_sha=head_sha,
                url=first_success_url or fallback_url,
                total=total, summary=summary,
            )
        return CIStatus(
            state="none", head_sha=head_sha, url=fallback_url,
            total=total, summary="no build result",
        )

    def get_ci_failures(
        self, branch: str, ref_sha: str | None = None, *, limit: int = 3, max_chars: int = 4000,
    ) -> list[CIFailure]:
        """Feedback text for up to *limit* failed timeline records (issue #245 §2.1).

        Reads the timelines of failing non-stale latest builds across pipelines
        and reports each failed record's ``issues`` (structured warning/error
        entries Azure Pipelines already attaches — no log download required).
        Best-effort: any read failure yields fewer (possibly zero) failures.
        """
        path = self._builds_url(branch)
        try:
            result = ado_get(path, self._pat)
        except Exception:
            return []
        builds = result.get("value", [])
        if not builds:
            return []

        latest_builds = self._latest_builds_per_pipeline(builds)
        failures: list[CIFailure] = []
        for build in latest_builds:
            if len(failures) >= limit:
                break
            source_version = build.get("sourceVersion") or None
            if ref_sha and source_version and source_version.lower() != str(ref_sha).lower():
                continue  # stale build — not the commit we were asked about
            if build.get("result") not in _FAILURE_RESULTS:
                continue
            build_id = build.get("id")
            if not build_id:
                continue
            build_url = self._build_url(build_id)

            timeline_path = _ado_api_version(
                f"https://dev.azure.com/{self._org_enc}/{self._project_enc}/_apis/build/builds/"
                f"{build_id}/timeline"
            )
            try:
                timeline = ado_get(timeline_path, self._pat)
            except Exception:
                continue

            for record in timeline.get("records", []):
                if len(failures) >= limit:
                    break
                if record.get("result") not in _FAILURE_RESULTS:
                    continue
                issues = record.get("issues") or []
                excerpt = "\n".join(
                    str(i.get("message", "")) for i in issues if i.get("message")
                )
                if not excerpt:
                    excerpt = f"{record.get('type', 'record')} failed (no issue detail available)"
                failures.append(CIFailure(
                    check=record.get("name", "build"),
                    url=f"{build_url}&view=logs&j={record.get('id')}" if record.get("id") else build_url,
                    excerpt=excerpt[:max_chars],
                ))
        return failures

    def capabilities(self) -> frozenset[Capability]:
        """ADO declares PR/CI/merge edges but not branch-link or auto-close.

        No platform-managed issue->branch link exists (E1, §1.3 — unverified,
        so the declared-absent no-op stays until a live probe confirms
        otherwise), and merging never transitions a work item's state (E5 —
        ``close_issue`` is a real write the tracker must perform).
        """
        return frozenset({
            Capability.PR_ISSUE_LINK,
            Capability.CI_PER_COMMIT,
            Capability.CI_LOGS,
            Capability.MERGE_STATUS,
        })

    def commit_trailer(self, issue_number: int) -> str:
        """Return the Azure Boards commit-message trailer (issue #245 E2).

        ``#N`` in a commit message is ADO's auto-link convention — it
        associates the commit with the work item without triggering a state
        transition (Azure Boards never auto-closes on commit or merge).
        """
        return f"#{issue_number}"

    def link_pr_to_issue(self, issue_number: int, pr_number: int) -> None:
        """Attach the work item to the PR via ``workItemRefs`` (edge E3).

        ``workItemRefs`` on update has replace-semantics, so read the
        existing refs first, preserve them, and only PATCH when
        *issue_number* is not already linked.
        """
        get_path = _ado_api_version(
            f"https://dev.azure.com/{self._org_enc}/{self._project_enc}/_apis/git/repositories/"
            f"{self._repo_enc}/pullrequests/{pr_number}?include=workItemRefs"
        )
        pr = ado_get(get_path, self._pat)
        existing_refs = pr.get("workItemRefs") or []
        if any(str(r.get("id")) == str(issue_number) for r in existing_refs):
            return
        merged_refs = [
            {"id": r["id"]} for r in existing_refs if r.get("id") is not None
        ]
        merged_refs.append({"id": issue_number})
        patch_path = _ado_api_version(
            f"https://dev.azure.com/{self._org_enc}/{self._project_enc}/_apis/git/repositories/"
            f"{self._repo_enc}/pullrequests/{pr_number}"
        )
        ado_patch_json(patch_path, self._pat, body={"workItemRefs": merged_refs})

    def get_linkage(
        self, issue_number: int, branch: str, pr_number: int | None,
    ) -> LinkageState:
        """Read the current linkage state for *issue_number* / *pr_number*.

        Best-effort: any read failure reports ``pr_link`` as missing rather
        than raising, so ``ensure_links`` can proceed with self-heal writes.
        ADO has no branch-link capability (§1.3), so ``"branch"`` is always
        reported missing — a declared absence, not a failed read.
        """
        missing: list[str] = ["branch"]
        if pr_number is None:
            missing.append("pr_link")
            return LinkageState(missing=tuple(missing))

        path = _ado_api_version(
            f"https://dev.azure.com/{self._org_enc}/{self._project_enc}/_apis/git/repositories/"
            f"{self._repo_enc}/pullrequests/{pr_number}?include=workItemRefs"
        )
        try:
            pr = ado_get(path, self._pat)
        except Exception as e:
            dbg.warning("get_linkage: could not fetch PR %s: %s: %s",
                        pr_number, type(e).__name__, e)
            missing.append("pr_link")
            return LinkageState(pr_number=pr_number, missing=tuple(missing))

        refs = pr.get("workItemRefs") or []
        pr_linked = any(str(r.get("id")) == str(issue_number) for r in refs)
        if not pr_linked:
            missing.append("pr_link")

        merged = pr.get("status") == "completed"
        merge_state = _MERGE_STATE_MAP.get(pr.get("mergeStatus"), "unknown")
        head_sha = (pr.get("lastMergeSourceCommit") or {}).get("commitId")

        return LinkageState(
            branch_linked=False,
            pr_linked=pr_linked,
            closes_on_merge=False,  # ADO never auto-closes on merge (E5)
            merged=merged,
            pr_number=pr_number,
            head_sha=head_sha,
            merge_state=merge_state,
            missing=tuple(missing),
        )
