"""Regressions for a regular poller overlapping an active dispatch."""

import json
import os
from copy import deepcopy

import autoswe.core.config as cfg_mod
import autoswe.orch.loop as loop_mod
import autoswe.providers.factory as factory_mod
from autoswe.core.queue_store import LockedQueue, load_queue, save_queue
from autoswe.orch.types import Action, ApiState
from autoswe.providers.base import NormalizedComment, NormalizedIssue

SLUG = "gh:owner_repo_1"


def _seed_poll(isolated_autoswe_dir, monkeypatch):
    task = {
        "id": SLUG,
        "owner": "owner",
        "repo": "repo",
        "issue_number": 1,
        "title": "Test issue",
        "body": "Fix this",
        "autoswe_status": "planned",
        "base_branch": "main",
        "provider": "github",
        "suppress_welcome": True,
        "pr_number": None,
        "session_id": "session-1",
        "first_dispatched_at": "2026-01-01T00:00:00Z",
        "last_dispatched_command": "/plan",
        "last_dispatched_command_id": 10,
        "last_consumed_reply_id": 10,
        "bot_comment_ids": [12],
        "last_synced": "2026-01-01T00:00:00Z",
        "created_at": "2026-01-01T00:00:00Z",
        "attempt_count": 1,
        "gh_closed": False,
    }
    with LockedQueue() as lq:
        lq.queue[SLUG] = task

    repos_path = isolated_autoswe_dir / "config" / "repos.json"
    repos_path.write_text(json.dumps({
        "owner/repo": {"provider": "github", "pat": "fake", "base_branch": "main"}
    }))

    running = isolated_autoswe_dir / "running"
    pid_path = running / "gh_owner_repo_1.pid"
    pid_path.write_text(str(os.getpid()))
    monkeypatch.setattr(loop_mod, "RUNNING_DIR", running)
    monkeypatch.setattr(cfg_mod, "RUNNING_DIR", running)
    return pid_path


def _api_state(status="fixing"):
    return ApiState(
        issue=NormalizedIssue(
            number=1,
            title="Test issue",
            body="Fix this",
            owner="owner",
            repo="repo",
            state="open",
            is_pull_request=False,
            labels=[f"autoswe:{status}"],
            status=status,
            last_updated="2026-01-01T00:00:00Z",
        ),
        comments=(
            NormalizedComment(
                body="/plan", created_at="2026-01-01T01:00:00Z",
                author_login="OWNER", id=10,
            ),
            NormalizedComment(
                body="/fix", created_at="2026-01-01T02:00:00Z",
                author_login="OWNER", id=11,
            ),
            NormalizedComment(
                body="Dispatching fix", created_at="2026-01-01T03:00:00Z",
                author_login="BOT", id=12, is_bot=True,
            ),
        ),
    )


class _Tracker:
    def __init__(self):
        self.status_writes = []
        self.clear_writes = []

    def set_status(self, issue_number, label):
        self.status_writes.append((issue_number, label))

    def clear_status(self, issue_number):
        self.clear_writes.append(issue_number)

    def fetch_comments(self, *args, **kwargs):
        return []

    def post_comment(self, *args, **kwargs):
        return None


def _install_fakes(monkeypatch, tracker, api_state, on_read=None):
    monkeypatch.setattr(loop_mod, "get_tracker", lambda repo_cfg: tracker)
    monkeypatch.setattr(factory_mod, "get_tracker", lambda repo_cfg: tracker)

    def fake_read_api(*args, **kwargs):
        if on_read is not None:
            on_read()
        return {1: api_state}

    monkeypatch.setattr(loop_mod, "read_api", fake_read_api)
    # Keep overlap tests offline even when CI_WATCH is enabled in the host
    # environment.  These tests exercise queue/PID reconciliation, not CI.
    monkeypatch.setattr(loop_mod, "read_ci", lambda *args, **kwargs: None)
    decisions = []

    def fake_decide(world):
        decisions.append(world.task.slug)
        return Action(kind="noop", slug=world.task.slug)

    monkeypatch.setattr(loop_mod, "decide", fake_decide)
    dispatches = []

    def fake_dispatch(*args, **kwargs):
        dispatches.append(args[0].slug)

    monkeypatch.setattr(loop_mod, "_dispatch_task", fake_dispatch)
    return decisions, dispatches


def _cfg(tmp_path):
    return {
        "MAX_CONCURRENT": 1,
        "SILENT_REPORTING": True,
        "WORKTREE_DIR": str(tmp_path / "worktrees"),
    }


def test_regular_poll_defers_active_slug_and_preserves_completion(
    isolated_autoswe_dir, monkeypatch, tmp_path,
):
    pid_path = _seed_poll(isolated_autoswe_dir, monkeypatch)
    tracker = _Tracker()

    def complete_targeted_worker():
        # The targeted dispatch has saved its terminal state and released its
        # lock while the regular poller is still using its old snapshot.
        with LockedQueue() as lq:
            lq.queue[SLUG]["autoswe_status"] = "fixed"
            lq.queue[SLUG]["last_dispatched_command"] = "/fix"
            lq.queue[SLUG]["last_dispatched_command_id"] = 11
            lq.queue[SLUG]["last_consumed_reply_id"] = 11
        pid_path.unlink()

    decisions, dispatches = _install_fakes(
        monkeypatch, tracker, _api_state("fixing"), complete_targeted_worker,
    )

    loop_mod.poll(_cfg(tmp_path), mode="full", repo_filter="owner/repo")

    assert decisions == []
    assert dispatches == []
    assert tracker.status_writes == []
    assert tracker.clear_writes == []
    assert load_queue()[SLUG]["autoswe_status"] == "fixed"


def test_regular_poll_defers_completion_before_recovery_snapshot(
    isolated_autoswe_dir, monkeypatch, tmp_path,
):
    pid_path = _seed_poll(isolated_autoswe_dir, monkeypatch)
    tracker = _Tracker()
    recovery_skip = []

    def complete_during_recovery(cfg, queue, repos_cfg, skip_slugs=None):
        # The targeted worker finishes while recovery is running.  The
        # regular cycle must already have recorded that it was active.
        recovery_skip.append(set(skip_slugs or ()))
        with LockedQueue() as lq:
            lq.queue[SLUG]["autoswe_status"] = "fixed"
        pid_path.unlink()

    monkeypatch.setattr(
        loop_mod, "_recover_orphaned_worktrees", complete_during_recovery,
    )
    decisions, dispatches = _install_fakes(
        monkeypatch, tracker, _api_state("fixing"),
    )

    loop_mod.poll(_cfg(tmp_path), mode="full", repo_filter="owner/repo")

    assert recovery_skip == [{SLUG}]
    assert decisions == []
    assert dispatches == []
    assert tracker.status_writes == []
    assert tracker.clear_writes == []
    assert load_queue()[SLUG]["autoswe_status"] == "fixed"


def test_heal_rechecks_deferral_immediately_before_clear(
    isolated_autoswe_dir, monkeypatch, tmp_path,
):
    pid_path = _seed_poll(isolated_autoswe_dir, monkeypatch)
    pid_path.unlink()
    with LockedQueue() as lq:
        lq.queue[SLUG].update({
            "autoswe_status": "fixed",
            "attempt_count": 0,
            "first_dispatched_at": None,
            "last_dispatched_command": None,
            "last_dispatched_command_id": None,
            "last_consumed_reply_id": None,
            "bot_comment_ids": [],
            "welcome_comment_id": 12,
            "fix_summary": None,
            "pr_number": None,
            "plan_file_path": None,
            "gh_closed": False,
        })

    # Arm the race after Phase 1's decision.  Reading the completed status in
    # Phase 2 then simulates a targeted worker starting just before the heal
    # clear, after the loop-entry ownership check has already passed.
    armed = []

    class PidOnStatusRead(dict):
        def get(self, key, default=None):
            if key == "autoswe_status" and armed and not pid_path.exists():
                pid_path.write_text(str(os.getpid()))
            return super().get(key, default)

    queue = load_queue()
    queue[SLUG] = PidOnStatusRead(queue[SLUG])
    monkeypatch.setattr(loop_mod, "load_queue", lambda: queue)
    tracker = _Tracker()
    _install_fakes(monkeypatch, tracker, _api_state("fixed"))
    fake_decide = loop_mod.decide

    def decide_and_arm(world):
        action = fake_decide(world)
        armed.append(True)
        return action

    monkeypatch.setattr(loop_mod, "decide", decide_and_arm)
    loop_mod.poll(_cfg(tmp_path), mode="sync", repo_filter="owner/repo")

    assert tracker.clear_writes == []
    assert tracker.status_writes == []
    assert queue[SLUG]["autoswe_status"] == "fixed"
    assert load_queue()[SLUG]["autoswe_status"] == "fixed"


def test_reconciliation_rereads_queue_after_worker_finishes_between_checks(
    isolated_autoswe_dir, monkeypatch, tmp_path,
):
    pid_path = _seed_poll(isolated_autoswe_dir, monkeypatch)
    pid_path.unlink()
    tracker = _Tracker()

    def complete_targeted_worker():
        # Simulate a targeted worker starting and finishing entirely between
        # the regular poller's PID checks.  Its terminal queue write is the
        # authoritative state; no live PID remains for the later checks.
        pid_path.write_text(str(os.getpid()))
        with LockedQueue() as lq:
            lq.queue[SLUG].update({
                "autoswe_status": "fixed",
                "last_dispatched_command": "/fix",
                "last_dispatched_command_id": 11,
                "last_consumed_reply_id": 11,
            })
        pid_path.unlink()

    _install_fakes(
        monkeypatch, tracker, _api_state("fixing"), complete_targeted_worker,
    )

    loop_mod.poll(_cfg(tmp_path), mode="sync", repo_filter="owner/repo")

    assert tracker.status_writes == []
    assert tracker.clear_writes == []
    assert load_queue()[SLUG]["autoswe_status"] == "fixed"


def test_regular_poll_resumes_label_mirror_after_worker_completes(
    isolated_autoswe_dir, monkeypatch, tmp_path,
):
    pid_path = _seed_poll(isolated_autoswe_dir, monkeypatch)
    pid_path.unlink()
    with LockedQueue() as lq:
        lq.queue[SLUG]["autoswe_status"] = "fixed"

    tracker = _Tracker()
    _install_fakes(monkeypatch, tracker, _api_state("planned"))

    loop_mod.poll(_cfg(tmp_path), mode="full", repo_filter="owner/repo")

    assert tracker.status_writes == [(1, "autoswe:fixed")]


def test_cycle_baseline_protects_active_entry_and_merges_other_changes(
    isolated_autoswe_dir,
):
    active = "gh:active"
    other = "gh:other"
    with LockedQueue() as lq:
        lq.queue[active] = {
            "id": active, "autoswe_status": "planned", "title": "original",
            "bot_comment_ids": [1], "last_synced": "old",
        }
        lq.queue[other] = {
            "id": other, "autoswe_status": "planned", "title": "other",
            "bot_comment_ids": [1], "last_synced": "old",
        }

    baseline = load_queue()
    patch = deepcopy(baseline)
    patch[active]["title"] = "stale title"
    patch[other]["last_synced"] = "new"

    # A targeted worker finishes while the regular cycle has its snapshot.
    with LockedQueue() as lq:
        lq.queue[active].update({
            "autoswe_status": "fixed", "bot_comment_ids": [1, 2],
        })
        lq.queue[other].update({
            "autoswe_status": "fixed", "bot_comment_ids": [1, 2],
        })

    save_queue(patch, baseline=baseline, protected_slugs={active})
    saved = load_queue()

    # Protected entries are not overwritten, even by a changed snapshot.
    assert saved[active]["autoswe_status"] == "fixed"
    assert saved[active]["title"] == "original"
    assert saved[active]["bot_comment_ids"] == [1, 2]
    # The unrelated entry still gets our field change without losing the
    # concurrent terminal status or comment ID.
    assert saved[other]["autoswe_status"] == "fixed"
    assert saved[other]["last_synced"] == "new"
    assert saved[other]["bot_comment_ids"] == [1, 2]


def test_dispatch_baseline_refresh_preserves_concurrent_fields(
    isolated_autoswe_dir, monkeypatch, tmp_path,
):
    pid_path = _seed_poll(isolated_autoswe_dir, monkeypatch)
    pid_path.unlink()
    with LockedQueue() as lq:
        lq.queue[SLUG]["title"] = "original"

    tracker = _Tracker()
    _install_fakes(monkeypatch, tracker, _api_state("fixing"))
    monkeypatch.setattr(
        loop_mod, "decide", lambda world: Action(kind="fix", slug=SLUG),
    )

    real_save_queue = loop_mod.save_queue
    injected = []

    def save_and_concurrent_write(queue_patch, **kwargs):
        real_save_queue(queue_patch, **kwargs)
        if not injected:
            injected.append(True)
            # This is the small window between the dispatch save and its
            # baseline refresh: another writer commits a field update.
            with LockedQueue() as lq:
                lq.queue[SLUG]["title"] = "concurrent title"

    monkeypatch.setattr(loop_mod, "save_queue", save_and_concurrent_write)

    def dispatch(pt, action, tracker, repo_cfg, provider, cfg, queue, now_iso, **kwargs):
        queue[SLUG]["autoswe_status"] = "fixing"
        kwargs["persist_callback"](queue[SLUG])
        return True

    monkeypatch.setattr(loop_mod, "_dispatch_task", dispatch)
    loop_mod.poll(_cfg(tmp_path), mode="full", repo_filter="owner/repo")

    assert injected == [True]
    assert load_queue()[SLUG]["title"] == "concurrent title"


def test_full_poll_preserves_dead_pid_for_orphan_recovery(
    isolated_autoswe_dir, monkeypatch, tmp_path,
):
    pid_path = _seed_poll(isolated_autoswe_dir, monkeypatch)
    pid_path.write_text("99999999")
    with LockedQueue() as lq:
        lq.queue[SLUG]["autoswe_status"] = "fixing"

    tracker = _Tracker()
    _install_fakes(monkeypatch, tracker, _api_state("fixing"))
    cfg = _cfg(tmp_path)
    cfg["WORKTREE_ORPHAN_POLICY"] = "log_only"

    loop_mod.poll(cfg, mode="full", repo_filter="owner/repo")

    # Recovery must still see the dead PID after the initial deferral scan,
    # clear it, and reset the interrupted running state for the next dispatch.
    assert load_queue()[SLUG]["autoswe_status"] == "pending"
    assert not pid_path.exists()


def test_final_save_excludes_worker_for_changed_slug(
    isolated_autoswe_dir, monkeypatch, tmp_path,
):
    pid_path = _seed_poll(isolated_autoswe_dir, monkeypatch)
    pid_path.unlink()
    tracker = _Tracker()
    _install_fakes(monkeypatch, tracker, _api_state("planned"))

    real_save_queue = loop_mod.save_queue
    worker_lock_attempts = []

    def save_with_targeted_worker(queue_patch, **kwargs):
        if SLUG in queue_patch:
            # Pause at the final save boundary and simulate a targeted worker
            # trying to start after the regular poller's last PID sample.
            lock = loop_mod._acquire_pid_lock(loop_mod.slug_to_filename(SLUG))
            worker_lock_attempts.append(lock is not None)
            if lock is not None:
                pid_path.write_text(str(os.getpid()))
                with LockedQueue() as lq:
                    lq.queue[SLUG]["autoswe_status"] = "fixed"
            try:
                return real_save_queue(queue_patch, **kwargs)
            finally:
                if lock is not None:
                    pid_path.unlink(missing_ok=True)
                    loop_mod._release_pid_lock(lock)
        return real_save_queue(queue_patch, **kwargs)

    monkeypatch.setattr(loop_mod, "save_queue", save_with_targeted_worker)
    loop_mod.poll(_cfg(tmp_path), mode="sync", repo_filter="owner/repo")

    # The changed entry's lock must remain held through save_queue(), so the
    # targeted worker cannot start in the validation/save window.
    assert worker_lock_attempts == [False]
    assert not pid_path.exists()
