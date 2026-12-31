"""Tests for autoswe.cli — poller drain loop logic."""

from argparse import Namespace
from unittest.mock import patch

# ---------------------------------------------------------------------------
# _cmd_poller drain loop
# ---------------------------------------------------------------------------

def test_poller_non_drain_single_run():
    """Without --drain, the poller runs one full poll cycle."""
    cfg = {"MAX_DRAIN_CYCLES": 50}
    args = Namespace(drain=False, max_cycles=None)

    with patch("autoswe.cli.orch_poll", return_value=0) as mock_poll:
        from autoswe.cli import _cmd_poller
        _cmd_poller(args, cfg)

    mock_poll.assert_called_once_with(cfg, mode="full")


def test_poller_drain_exits_on_zero_tasks():
    """Drain mode exits when a full cycle processes 0 tasks."""
    cfg = {"MAX_DRAIN_CYCLES": 50}
    args = Namespace(drain=True, max_cycles=None)

    with patch("autoswe.cli.orch_poll", return_value=0) as mock_poll:
        from autoswe.cli import _cmd_poller
        _cmd_poller(args, cfg)

    mock_poll.assert_called_once_with(cfg, mode="drain")


def test_poller_drain_calls_once():
    """Drain mode calls orch_poll with drain mode - the drain loop is internal."""
    cfg = {"MAX_DRAIN_CYCLES": 50}
    args = Namespace(drain=True, max_cycles=None)

    with patch("autoswe.cli.orch_poll") as mock_poll:
        # First call returns 2, second returns 0 -> drain exits
        mock_poll.side_effect = [2, 0]
        from autoswe.cli import _cmd_poller
        _cmd_poller(args, cfg)

    # orch_poll is called once with mode="drain"; the drain loop is inside poll()
    assert mock_poll.call_count == 1
    mock_poll.assert_called_with(cfg, mode="drain")


def test_poller_max_cycles_overrides_cfg_without_mutation():
    """--max-cycles sets MAX_DRAIN_CYCLES in the cfg passed to orch_poll without mutating input cfg."""
    cfg = {"MAX_DRAIN_CYCLES": 50}
    args = Namespace(drain=True, max_cycles=7)

    with patch("autoswe.cli.orch_poll", return_value=0) as mock_poll:
        from autoswe.cli import _cmd_poller
        _cmd_poller(args, cfg)

    assert cfg["MAX_DRAIN_CYCLES"] == 50
    mock_poll.assert_called_once_with({"MAX_DRAIN_CYCLES": 7}, mode="drain")


def test_poller_max_cycles_none_leaves_cfg_unchanged():
    """When max_cycles is None, cfg is passed through unchanged."""
    cfg = {"MAX_DRAIN_CYCLES": 50}
    args = Namespace(drain=True, max_cycles=None)

    with patch("autoswe.cli.orch_poll", return_value=0) as mock_poll:
        from autoswe.cli import _cmd_poller
        _cmd_poller(args, cfg)

    passed_cfg = mock_poll.call_args[0][0]
    assert passed_cfg is cfg
    assert passed_cfg["MAX_DRAIN_CYCLES"] == 50


def test_sync_calls_poll_sync_mode():
    """The sync command calls orch_poll in sync-only mode."""
    cfg = {}
    args = Namespace(repo=None)

    with patch("autoswe.cli.orch_poll") as mock_poll:
        from autoswe.cli import _cmd_sync
        _cmd_sync(args, cfg)

    mock_poll.assert_called_once_with(cfg, mode="sync", repo_filter=None)


def test_sync_single_repo_filters():
    """The sync command with --repo passes repo_filter to orch_poll."""
    cfg = {}
    args = Namespace(repo="owner/repo")

    with patch("autoswe.cli.orch_poll") as mock_poll, \
         patch("autoswe.cli.load_repos_config", return_value={"owner/repo": {"provider": "github", "pat": "x"}}):
        from autoswe.cli import _cmd_sync
        _cmd_sync(args, cfg)

    mock_poll.assert_called_once_with(cfg, mode="sync", repo_filter="owner/repo")


def test_sync_passes_cfg_to_load_repos_config():
    """_cmd_sync must pass cfg through so an Azure done_state mismatch is a
    startup error here too (issue #245 §1.5), not only from the poller."""
    cfg = {"done_state": "Resolved"}
    args = Namespace(repo="owner/repo")

    with patch("autoswe.cli.orch_poll"), \
         patch("autoswe.cli.load_repos_config",
               return_value={"owner/repo": {"provider": "github", "pat": "x"}}) as mock_load:
        from autoswe.cli import _cmd_sync
        _cmd_sync(args, cfg)

    mock_load.assert_called_once_with(cfg)


def test_queue_list_passes_cfg_to_load_repos_config():
    """_cmd_queue_list must pass cfg through to load_repos_config (issue #245 §1.5)."""
    cfg = {"done_state": "Resolved"}
    args = Namespace(status=None)
    queue = {"o/r/1": {"id": "o/r/1", "owner": "o", "repo": "r", "issue_number": 1,
                        "created_at": "", "pr_number": None}}

    with patch("autoswe.cli._load_json", return_value=queue), \
         patch("autoswe.cli.load_repos_config", return_value={}) as mock_load:
        from autoswe.cli import _cmd_queue_list
        _cmd_queue_list(args, cfg)

    mock_load.assert_called_once_with(cfg)


def test_queue_status_passes_cfg_to_load_repos_config():
    """_cmd_queue_status must pass cfg through to load_repos_config (issue #245 §1.5)."""
    cfg = {"done_state": "Resolved"}
    args = Namespace(repo="o/r", issue=1, provider="github")
    queue = {"gh:o_r_1": {"id": "gh:o_r_1", "owner": "o", "repo": "r", "issue_number": 1}}

    with patch("autoswe.cli._load_json", return_value=queue), \
         patch("autoswe.cli.load_repos_config", return_value={}) as mock_load:
        from autoswe.cli import _cmd_queue_status
        _cmd_queue_status(args, cfg)

    mock_load.assert_called_once_with(cfg)


def test_dispatch_calls_poll_full_mode():
    """The dispatch command calls orch_poll in full mode."""
    cfg = {}
    args = Namespace()

    with patch("autoswe.cli.orch_poll", return_value=3) as mock_poll:
        from autoswe.cli import _cmd_dispatch
        _cmd_dispatch(args, cfg)

    mock_poll.assert_called_once_with(cfg, mode="full")


# ---------------------------------------------------------------------------
# _cmd_queue_list / _cmd_queue_status (provider + single fetch)
# ---------------------------------------------------------------------------

def test_queue_list_passes_azure_provider_to_build_repo_cfg():
    """_cmd_queue_list forwards task provider to build_repo_cfg so Azure repos normalize."""
    cfg = {}
    repos_cfg = {}
    args = Namespace(status=None)
    queue = {
        "az:org_proj_repo_7": {
            "id": "az:org_proj_repo_7",
            "provider": "azure",
            "owner": "org/proj",
            "repo": "repo",
            "issue_number": 7,
            "created_at": "2026-01-01T00:00:00Z",
            "pr_number": None,
        }
    }

    with patch("autoswe.cli._load_json", return_value=queue), \
         patch("autoswe.cli.load_repos_config", return_value=repos_cfg), \
         patch("autoswe.cli.build_repo_cfg", return_value={"provider": "azure", "pat": ""}) as mock_build:
        from autoswe.cli import _cmd_queue_list
        _cmd_queue_list(args, cfg)

    mock_build.assert_called_once_with("org/proj", "repo", cfg, repos_cfg, provider="azure")


def test_queue_list_status_filter_fetches_issue_once_per_task(capsys):
    """_cmd_queue_list --status calls fetch_issue once per task and reuses the status for display."""
    cfg = {}
    repos_cfg = {"o/r": {"provider": "github", "pat": "tok"}}
    args = Namespace(status="queued")
    queue = {
        "gh:o_r_1": {
            "id": "gh:o_r_1",
            "provider": "github",
            "owner": "o",
            "repo": "r",
            "issue_number": 1,
            "created_at": "2026-01-01T00:00:00Z",
            "pr_number": None,
        },
        "gh:o_r_2": {
            "id": "gh:o_r_2",
            "provider": "github",
            "owner": "o",
            "repo": "r",
            "issue_number": 2,
            "created_at": "2026-01-02T00:00:00Z",
            "pr_number": 9,
        },
    }

    class FakeTracker:
        def __init__(self):
            self.fetched = []

        def fetch_issue(self, number):
            self.fetched.append(number)
            return {"number": number}

        def get_status(self, issue):
            return "queued" if issue["number"] == 1 else "done"

    tracker = FakeTracker()

    with patch("autoswe.cli._load_json", return_value=queue), \
         patch("autoswe.cli.load_repos_config", return_value=repos_cfg), \
         patch("autoswe.cli.get_tracker", return_value=tracker):
        from autoswe.cli import _cmd_queue_list
        _cmd_queue_list(args, cfg)

    assert tracker.fetched == [1, 2]
    out = capsys.readouterr().out
    assert "gh:o_r_1" in out
    assert "queued" in out
    assert "gh:o_r_2" not in out


def test_queue_list_status_filter_skips_repo_without_pat(capsys):
    """_cmd_queue_list --status skips repos without a PAT instead of calling get_tracker."""
    cfg = {}
    repos_cfg = {}
    args = Namespace(status="queued")
    queue = {
        "gh:o_r_1": {
            "id": "gh:o_r_1",
            "owner": "o",
            "repo": "r",
            "issue_number": 1,
            "created_at": "2026-01-01T00:00:00Z",
            "pr_number": None,
        }
    }

    with patch("autoswe.cli._load_json", return_value=queue), \
         patch("autoswe.cli.load_repos_config", return_value=repos_cfg), \
         patch("autoswe.cli.get_tracker") as mock_tracker:
        from autoswe.cli import _cmd_queue_list
        _cmd_queue_list(args, cfg)

    mock_tracker.assert_not_called()
    out = capsys.readouterr().out
    assert "gh:o_r_1" not in out


def test_queue_status_passes_azure_provider_to_build_repo_cfg():
    """_cmd_queue_status forwards provider to build_repo_cfg so Azure repos normalize."""
    cfg = {}
    repos_cfg = {}
    args = Namespace(repo="org/proj/repo", issue=42, provider="azure")
    queue = {
        "ado:org_proj_repo_42": {
            "id": "ado:org_proj_repo_42",
            "provider": "azure",
            "owner": "org/proj",
            "repo": "repo",
            "issue_number": 42,
        }
    }

    with patch("autoswe.cli._load_json", return_value=queue), \
         patch("autoswe.cli.load_repos_config", return_value=repos_cfg), \
         patch("autoswe.cli.build_repo_cfg", return_value={"provider": "azure", "pat": ""}) as mock_build:
        from autoswe.cli import _cmd_queue_status
        _cmd_queue_status(args, cfg)

    mock_build.assert_called_once_with("org/proj", "repo", cfg, repos_cfg, provider="azure")
