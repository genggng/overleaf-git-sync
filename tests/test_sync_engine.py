from __future__ import annotations

from pathlib import Path

import pytest

from ol_ce_sync import git_ops
from ol_ce_sync.backends.base import ProjectTree
from ol_ce_sync.config import default_config, load_config, write_default_config
from ol_ce_sync.errors import ConfigError, DirtyWorktreeError, PartialPushError, RemoteChangedError
from ol_ce_sync.sync_engine import SyncEngine
from tests.conftest import commit_all, write


class FakeBackend:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files

    def authenticate(self) -> None:
        return

    def download_project_snapshot(self, project_id: str, dest_dir: Path) -> None:
        dest_dir.mkdir(parents=True, exist_ok=True)
        for rel_path, content in self.files.items():
            path = dest_dir / rel_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

    def list_project_tree(self, project_id: str) -> ProjectTree:
        return ProjectTree(entries=())

    def write_text_file(
        self, project_id: str, path: str, content: str, *, expected_sha256: str | None = None
    ) -> None:
        raise AssertionError("unexpected write_text_file call")

    def upload_binary_file(self, project_id: str, path: str, content: bytes) -> None:
        raise AssertionError("unexpected upload_binary_file call")

    def create_folder(self, project_id: str, path: str) -> None:
        raise AssertionError("unexpected create_folder call")

    def delete_path(self, project_id: str, path: str) -> None:
        raise AssertionError("unexpected delete_path call")

    def move_path(self, project_id: str, old_path: str, new_path: str) -> None:
        raise AssertionError("unexpected move_path call")


class RecordingBackend(FakeBackend):
    def __init__(self, files: dict[str, bytes]) -> None:
        super().__init__(files)
        self.text_writes: dict[str, str] = {}

    def write_text_file(
        self, project_id: str, path: str, content: str, *, expected_sha256: str | None = None
    ) -> None:
        self.text_writes[path] = content
        self.files[path] = content.encode("utf-8")

    def create_folder(self, project_id: str, path: str) -> None:
        return


class EventuallyConsistentDeleteBackend(FakeBackend):
    def __init__(self, snapshots: list[dict[str, bytes]]) -> None:
        super().__init__(snapshots[-1])
        self.snapshots = snapshots
        self.download_calls = 0
        self.deleted_paths: list[str] = []

    def download_project_snapshot(self, project_id: str, dest_dir: Path) -> None:
        dest_dir.mkdir(parents=True, exist_ok=True)
        index = min(self.download_calls, len(self.snapshots) - 1)
        for rel_path, content in self.snapshots[index].items():
            path = dest_dir / rel_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        self.download_calls += 1

    def create_folder(self, project_id: str, path: str) -> None:
        return

    def delete_path(self, project_id: str, path: str) -> None:
        self.deleted_paths.append(path)


class SequencedRecordingBackend(RecordingBackend):
    def __init__(self, snapshots: list[dict[str, bytes]]) -> None:
        super().__init__(dict(snapshots[0]))
        self.snapshots = snapshots
        self.download_calls = 0

    def download_project_snapshot(self, project_id: str, dest_dir: Path) -> None:
        index = min(self.download_calls, len(self.snapshots) - 1)
        self.files = dict(self.snapshots[index])
        self.download_calls += 1
        return super().download_project_snapshot(project_id, dest_dir)


class FailingSecondWriteBackend(RecordingBackend):
    def __init__(self, files: dict[str, bytes]) -> None:
        super().__init__(files)
        self.write_calls = 0

    def write_text_file(
        self, project_id: str, path: str, content: str, *, expected_sha256: str | None = None
    ) -> None:
        self.write_calls += 1
        if self.write_calls == 2:
            raise RuntimeError("simulated second write failure")
        super().write_text_file(project_id, path, content)


def write_config(repo: Path) -> None:
    write_default_config(default_config(repo, project_id="project123"))


def prepare_synced_repo(repo: Path) -> str:
    git_ops.ensure_git_repo(repo, "main")
    write_config(repo)
    snapshot = repo.parent / f"{repo.name}-initial-snapshot"
    snapshot.mkdir(parents=True, exist_ok=True)
    write(snapshot / "main.tex", "base\n")
    remote_commit = git_ops.import_snapshot_to_branch(
        repo,
        snapshot,
        branch="overleaf-remote",
        patterns=[".ol-sync/"],
        message="overleaf: initial snapshot",
    )
    git_ops.merge_branch(repo, "overleaf-remote")
    head = git_ops.head_commit(repo)
    metadata_dir = repo / ".ol-sync"
    metadata_dir.mkdir(parents=True, exist_ok=True)
    (metadata_dir / "last_synced_commit").write_text(head + "\n", encoding="utf-8")
    (metadata_dir / "last_remote_snapshot_commit").write_text(
        remote_commit + "\n", encoding="utf-8"
    )
    return head


def test_status_data_reports_gui_fields(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    head = prepare_synced_repo(repo)
    write(repo / "section.tex", "new section\n")
    commit_all(repo, "add section")

    data = SyncEngine(repo).status_data()

    assert data["schema_version"] == 1
    assert data["branch"] == "main"
    assert data["working_tree_clean"] is True
    assert data["working_tree_changes"] == []
    assert data["conflicts"] == []
    assert data["interrupted_push"] is False
    assert data["last_synced_commit"] == head
    assert data["last_synced_at"] is not None
    assert str(data["last_synced_at"]).endswith("+00:00")
    assert data["changes_known"] is True
    assert data["remote_freshness"] == "not_checked"
    assert data["project"] == {
        "name": "overleaf-project",
        "project_id": "project123",
        "host": "http://localhost",
    }
    assert data["changes"] == [
        {
            "status": "A",
            "display_status": "A",
            "path": "section.tex",
            "old_path": None,
            "is_text": True,
        }
    ]


def test_pull_requires_clean_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    prepare_synced_repo(repo)
    write(repo / "notes.tex", "dirty\n")
    monkeypatch.setattr("ol_ce_sync.sync_engine.create_backend", lambda config: FakeBackend({}))

    with pytest.raises(DirtyWorktreeError):
        SyncEngine(repo).pull()


def test_pull_stages_remote_changes_instead_of_committing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    previous_head = prepare_synced_repo(repo)
    metadata_path = repo / ".ol-sync" / "last_synced_commit"
    monkeypatch.setattr(
        "ol_ce_sync.sync_engine.create_backend",
        lambda config: FakeBackend({"main.tex": b"remote\n"}),
    )

    SyncEngine(repo).pull()

    assert git_ops.head_commit(repo) == previous_head
    assert git_ops.has_staged_changes(repo)
    assert (repo / "main.tex").read_text(encoding="utf-8") == "remote\n"
    assert (repo / ".git" / "MERGE_HEAD").exists()
    assert metadata_path.read_text(encoding="utf-8").strip() == previous_head


def test_pull_noop_clears_merge_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    previous_head = prepare_synced_repo(repo)
    metadata_path = repo / ".ol-sync" / "last_synced_commit"
    monkeypatch.setattr(
        "ol_ce_sync.sync_engine.create_backend",
        lambda config: FakeBackend({"main.tex": b"base\n"}),
    )

    SyncEngine(repo).pull()

    assert git_ops.head_commit(repo) == previous_head
    assert not git_ops.has_dirty_worktree(repo)
    assert not git_ops.has_merge_in_progress(repo)
    assert metadata_path.read_text(encoding="utf-8").strip() == previous_head


def test_pull_noop_returns_without_opening_merge(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    prepare_synced_repo(repo)
    monkeypatch.setattr(
        "ol_ce_sync.sync_engine.create_backend",
        lambda config: FakeBackend({"main.tex": b"base\n"}),
    )

    calls: list[tuple[str, bool]] = []
    original_merge_branch = git_ops.merge_branch

    def recording_merge_branch(
        repo_path: Path,
        branch: str,
        *,
        commit: bool = True,
        allow_unrelated_histories: bool = False,
    ) -> None:
        calls.append((branch, commit))
        return original_merge_branch(
            repo_path,
            branch,
            commit=commit,
            allow_unrelated_histories=allow_unrelated_histories,
        )

    monkeypatch.setattr("ol_ce_sync.sync_engine.git_ops.merge_branch", recording_merge_branch)

    SyncEngine(repo).pull()

    assert ("overleaf-remote", False) not in calls


def test_pull_preserves_untracked_files_ignored_only_by_gitignore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    prepare_synced_repo(repo)
    write(repo / ".gitignore", "*.cachex\n")
    commit_all(repo, "track gitignore rule")
    write(repo / "build" / "local.cachex", "keep\n")
    monkeypatch.setattr(
        "ol_ce_sync.sync_engine.create_backend",
        lambda config: FakeBackend({"main.tex": b"remote\n"}),
    )

    SyncEngine(repo).pull()

    assert (repo / "build" / "local.cachex").read_text(encoding="utf-8") == "keep\n"


def test_init_appends_default_gitignore_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git_ops.ensure_git_repo(repo, "main")
    (repo / ".gitignore").write_text("custom.log\n", encoding="utf-8")
    commit_all(repo, "track gitignore")
    monkeypatch.setattr(
        "ol_ce_sync.sync_engine.create_backend",
        lambda config: FakeBackend({"main.tex": b"hello\n"}),
    )

    SyncEngine(repo).init(project_id="project123")

    gitignore = (repo / ".gitignore").read_text(encoding="utf-8")
    assert "custom.log" in gitignore
    assert ".ol-sync/" in gitignore
    assert "*.aux" in gitignore
    assert "*.run.xml" in gitignore


def test_init_on_empty_directory_does_not_fail_before_orphan_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(
        "ol_ce_sync.sync_engine.create_backend",
        lambda config: FakeBackend({"main.tex": b"hello\n"}),
    )

    SyncEngine(repo).init(project_id="project123")

    assert (repo / ".gitignore").exists()
    assert git_ops.branch_exists(repo, "overleaf-remote")


def test_init_keeps_pdf_source_asset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(
        "ol_ce_sync.sync_engine.create_backend",
        lambda config: FakeBackend({"figures/result.pdf": b"%PDF-source"}),
    )

    SyncEngine(repo).init(project_id="project123")

    assert (repo / "figures" / "result.pdf").read_bytes() == b"%PDF-source"


def test_init_refuses_nonempty_directory_without_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    write(repo / "README.md", "existing repo\n")
    monkeypatch.setattr(
        "ol_ce_sync.sync_engine.create_backend",
        lambda config: FakeBackend({"main.tex": b"hello\n"}),
    )

    with pytest.raises(ConfigError, match="non-empty directory"):
        SyncEngine(repo).init(project_id="project123")


def test_init_force_preserves_non_git_local_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    write(repo / "notes.tex", "local\n")
    monkeypatch.setattr(
        "ol_ce_sync.sync_engine.create_backend",
        lambda config: FakeBackend({"main.tex": b"remote\n"}),
    )

    SyncEngine(repo).init(project_id="project123", force=True)

    assert (repo / "notes.tex").read_text(encoding="utf-8") == "local\n"
    assert (repo / "main.tex").read_text(encoding="utf-8") == "remote\n"
    assert "local: pre-sync safety snapshot" in git_ops.run_git(
        repo, ["log", "--format=%s", "--all"]
    ).stdout


def test_init_refuses_to_rebind_existing_repo_without_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git_ops.ensure_git_repo(repo, "main")
    write(repo / "notes.tex", "local\n")
    commit_all(repo, "local base")
    write_config(repo)
    monkeypatch.setattr(
        "ol_ce_sync.sync_engine.create_backend",
        lambda config: FakeBackend({"main.tex": b"remote\n"}),
    )

    with pytest.raises(ConfigError, match="already bound"):
        SyncEngine(repo).init(
            project_id="project999",
            host="http://example.test",
            project_name="paper-2",
        )


def test_init_force_can_rebind_existing_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git_ops.ensure_git_repo(repo, "main")
    write(repo / "notes.tex", "local\n")
    commit_all(repo, "local base")
    write_config(repo)
    monkeypatch.setattr(
        "ol_ce_sync.sync_engine.create_backend",
        lambda config: FakeBackend({"main.tex": b"remote\n"}),
    )

    SyncEngine(repo).init(
        project_id="project999",
        host="http://example.test",
        project_name="paper-2",
        force=True,
    )

    config = default_config(
        repo,
        host="http://example.test",
        project_id="project999",
        project_name="paper-2",
    )
    assert load_config(repo).project == config.project


def test_init_can_keep_existing_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git_ops.ensure_git_repo(repo, "main")
    write(repo / "notes.tex", "local\n")
    commit_all(repo, "local base")
    write_config(repo)
    monkeypatch.setattr(
        "ol_ce_sync.sync_engine.create_backend",
        lambda config: FakeBackend({"main.tex": b"remote\n"}),
    )

    SyncEngine(repo).init(
        project_id="ignored-project",
        host="http://ignored.test",
        project_name="ignored-name",
        overwrite_config=False,
    )

    config = load_config(repo)
    assert config.project.project_id == "project123"
    assert config.project.host == "http://localhost"


def test_push_fast_skips_freshness_pull(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    prepare_synced_repo(repo)
    write(repo / "main.tex", "updated\n")
    commit_all(repo, "local update")
    backend = RecordingBackend({"main.tex": b"base\n"})
    monkeypatch.setattr("ol_ce_sync.sync_engine.create_backend", lambda config: backend)

    pull_called = False

    def fail_pull(*args, **kwargs):
        nonlocal pull_called
        pull_called = True
        raise AssertionError("freshness pull should be skipped")

    monkeypatch.setattr(SyncEngine, "_pull_no_lock", fail_pull)

    SyncEngine(repo).push(fast=True)

    assert pull_called is False
    assert backend.text_writes["main.tex"] == "updated\n"


def test_push_aborts_when_remote_changes_after_freshness_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    prepare_synced_repo(repo)
    write(repo / "main.tex", "local\n")
    commit_all(repo, "local update")
    backend = SequencedRecordingBackend(
        [
            {"main.tex": b"base\n"},
            {"main.tex": b"concurrent remote edit\n"},
        ]
    )
    monkeypatch.setattr("ol_ce_sync.sync_engine.create_backend", lambda config: backend)

    with pytest.raises(RemoteChangedError, match="changed after"):
        SyncEngine(repo).push()

    assert backend.text_writes == {}
    assert not (repo / ".ol-sync" / "push_journal.json").exists()


def test_push_validates_all_text_encoding_before_remote_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    prepare_synced_repo(repo)
    (repo / "latin1.tex").write_bytes(b"caf\xe9")
    commit_all(repo, "add non utf8 file")
    backend = RecordingBackend({"main.tex": b"base\n"})
    monkeypatch.setattr("ol_ce_sync.sync_engine.create_backend", lambda config: backend)

    with pytest.raises(ConfigError, match="not valid UTF-8"):
        SyncEngine(repo).push(fast=True)

    assert backend.text_writes == {}


def test_partial_push_keeps_recovery_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    prepare_synced_repo(repo)
    write(repo / "a.tex", "one\n")
    write(repo / "b.tex", "two\n")
    commit_all(repo, "add two files")
    backend = FailingSecondWriteBackend({"main.tex": b"base\n"})
    monkeypatch.setattr("ol_ce_sync.sync_engine.create_backend", lambda config: backend)

    with pytest.raises(PartialPushError, match="recover"):
        SyncEngine(repo).push(fast=True)

    journal = repo / ".ol-sync" / "push_journal.json"
    assert journal.exists()
    assert '"completed_indices": [\n    0\n  ]' in journal.read_text(encoding="utf-8")

    SyncEngine(repo).recover()

    assert not journal.exists()


def test_push_dry_run_does_not_contact_overleaf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    prepare_synced_repo(repo)
    write(repo / "main.tex", "local\n")
    commit_all(repo, "local update")
    backend = SequencedRecordingBackend([{"main.tex": b"base\n"}])
    monkeypatch.setattr("ol_ce_sync.sync_engine.create_backend", lambda config: backend)

    SyncEngine(repo).push(dry_run=True)

    assert backend.download_calls == 0
    assert backend.text_writes == {}


def test_second_push_after_successful_push_does_not_create_synthetic_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    prepare_synced_repo(repo)
    backend = RecordingBackend({"main.tex": b"base\n"})
    monkeypatch.setattr("ol_ce_sync.sync_engine.create_backend", lambda config: backend)

    write(repo / "main.tex", "v1\n")
    commit_all(repo, "local update 1")
    SyncEngine(repo).push(fast=True)

    first_push_head = git_ops.head_commit(repo)
    assert git_ops.head_commit(repo, "overleaf-remote") == first_push_head

    write(repo / "main.tex", "v2\n")
    commit_all(repo, "local update 2")

    SyncEngine(repo).push()

    assert backend.text_writes["main.tex"] == "v2\n"
    assert git_ops.head_commit(repo, "overleaf-remote") == git_ops.head_commit(repo)


def test_push_retries_verification_for_eventually_consistent_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git_ops.ensure_git_repo(repo, "main")
    write_config(repo)
    snapshot = repo.parent / f"{repo.name}-initial-snapshot"
    snapshot.mkdir(parents=True, exist_ok=True)
    write(snapshot / "main.tex", "base\n")
    write(snapshot / "Chapter" / "Chapter_07_system_eval.tex", "old\n")
    remote_commit = git_ops.import_snapshot_to_branch(
        repo,
        snapshot,
        branch="overleaf-remote",
        patterns=[".ol-sync/"],
        message="overleaf: initial snapshot",
    )
    git_ops.merge_branch(repo, "overleaf-remote")
    (repo / "Chapter" / "Chapter_07_system_eval.tex").unlink()
    commit_all(repo, "delete chapter 7")
    metadata_dir = repo / ".ol-sync"
    metadata_dir.mkdir(parents=True, exist_ok=True)
    head = git_ops.head_commit(repo)
    (metadata_dir / "last_synced_commit").write_text(head + "\n", encoding="utf-8")
    (metadata_dir / "last_remote_snapshot_commit").write_text(
        remote_commit + "\n", encoding="utf-8"
    )

    backend = EventuallyConsistentDeleteBackend(
        [
            {
                "main.tex": b"base\n",
                "Chapter/Chapter_07_system_eval.tex": b"old\n",
            },
            {
                "main.tex": b"base\n",
                "Chapter/Chapter_07_system_eval.tex": b"old\n",
            },
            {"main.tex": b"base\n"},
        ]
    )
    monkeypatch.setattr("ol_ce_sync.sync_engine.create_backend", lambda config: backend)
    monkeypatch.setattr("ol_ce_sync.sync_engine.time.sleep", lambda _: None)

    SyncEngine(repo).push(fast=True)

    assert backend.deleted_paths == ["Chapter/Chapter_07_system_eval.tex"]
    assert backend.download_calls == 3
