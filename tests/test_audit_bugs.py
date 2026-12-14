"""Adversarial & edge-case tests verifying bugs and functional defects found during code review."""

from __future__ import annotations

import os
import zipfile
from pathlib import Path

import pytest

from ol_ce_sync import cli, git_ops
from ol_ce_sync.auth import AuthSession, StoredCookie, session_from_cookie_header
from ol_ce_sync.backends.http_backend import HttpBackend, HttpEntity
from ol_ce_sync.config import default_config, write_default_config
from ol_ce_sync.diff import build_push_plan
from ol_ce_sync.errors import (
    BackendError,
    ConfigError,
    OlSyncError,
)
from ol_ce_sync.project_safety import validate_local_project_tree
from ol_ce_sync.snapshot import safe_extract_zip
from ol_ce_sync.sync_engine import SyncEngine
from ol_ce_sync.utils.text import is_text_path


def write(path: Path, content: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")


def commit_all(repo: Path, message: str) -> str:
    git_ops.run_git(repo, ["add", "-A"])
    git_ops.run_git(repo, ["commit", "-m", message], identity=True)
    return git_ops.head_commit(repo)


class InMemoryOverleafBackend:
    """Realistic stateful fake backend supporting folders, files, rename, move, delete, snapshot."""

    def __init__(self, initial_files: dict[str, bytes]) -> None:
        self.files: dict[str, bytes] = dict(initial_files)
        self.ops: list[tuple] = []

    def authenticate(self) -> None:
        pass

    def download_project_snapshot(self, project_id: str, dest_dir: Path) -> None:
        dest_dir.mkdir(parents=True, exist_ok=True)
        for rel, data in self.files.items():
            target = dest_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

    def create_folder(self, project_id: str, path: str) -> None:
        self.ops.append(("mkdir", path))

    def write_text_file(
        self, project_id: str, path: str, content: str, *, expected_sha256: str | None = None
    ) -> None:
        self.ops.append(("write_text", path))
        self.files[path] = content.encode("utf-8")

    def upload_binary_file(self, project_id: str, path: str, content: bytes) -> None:
        self.ops.append(("upload_binary", path))
        self.files[path] = content

    def delete_path(self, project_id: str, path: str) -> None:
        self.ops.append(("delete", path))
        self.files.pop(path, None)

    def move_path(self, project_id: str, old_path: str, new_path: str) -> None:
        self.ops.append(("move", old_path, new_path))
        if old_path not in self.files:
            raise BackendError(f"Missing source: {old_path}")
        if new_path in self.files:
            raise BackendError(f"Destination already exists: {new_path}")
        self.files[new_path] = self.files.pop(old_path)


def prepare_repo(repo: Path, initial_files: dict[str, bytes]) -> InMemoryOverleafBackend:
    git_ops.ensure_git_repo(repo, "main")
    cfg = default_config(repo, host="http://example.test", project_id="p1")
    write_default_config(cfg, force=True)
    snap = repo.parent / f"snap_{repo.name}"
    snap.mkdir(exist_ok=True)
    for rel, data in initial_files.items():
        write(snap / rel, data)
    remote = git_ops.import_snapshot_to_branch(
        repo, snap, branch="overleaf-remote", patterns=cfg.ignore.patterns, message="init"
    )
    git_ops.initialize_unborn_branch_from_ref(repo, "overleaf-remote")
    engine = SyncEngine(repo)
    engine._write_remote_branch_owner(cfg)
    engine._write_metadata(cfg.sync.last_synced_file, remote)
    engine._write_metadata(cfg.sync.last_remote_snapshot_file, remote)
    return InMemoryOverleafBackend(initial_files)


# 1. CLI ignores dry_run_default = true in config.toml
def test_bug_cli_ignores_dry_run_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    backend = prepare_repo(repo, {"main.tex": b"v1\n"})
    cfg_path = repo / ".ol-sync" / "config.toml"
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8").replace(
            "dry_run_default = false",
            "dry_run_default = true",
        ),
        encoding="utf-8",
    )
    write(repo / "main.tex", "v2\n")
    commit_all(repo, "edit main")
    monkeypatch.chdir(repo)
    monkeypatch.setattr("ol_ce_sync.sync_engine.create_backend", lambda config: backend)

    exit_code = cli.main(["push", "--fast"])
    assert exit_code == 0
    # BUG: dry_run_default = true was ignored, so backend WAS mutated!
    assert backend.ops == [], f"Expected dry-run (no remote mutations), got: {backend.ops}"


# 2. ol init leaves .gitignore untracked so immediate ol pull fails
def test_bug_init_leaves_dirty_worktree_breaking_immediate_pull(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    backend = InMemoryOverleafBackend({"main.tex": b"hello\n"})
    monkeypatch.setattr("ol_ce_sync.sync_engine.create_backend", lambda config: backend)

    engine = SyncEngine(repo)
    engine.init(project_id="p1", host="http://example.test")
    # Immediately running pull after init should succeed, NOT raise DirtyWorktreeError
    engine.pull()


# 3. Cross-ignore-boundary rename: synced -> ignored fails to delete remote file
def test_bug_rename_synced_to_ignored_leaves_orphan_on_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    backend = prepare_repo(
        repo,
        {"main.tex": b"hello\n", "draft.tex": b"unique draft content 12345\n"},
    )
    (repo / "draft.tex").rename(repo / "draft.log")  # *.log is in ignore.patterns
    commit_all(repo, "rename synced to ignored")
    monkeypatch.setattr("ol_ce_sync.sync_engine.create_backend", lambda config: backend)

    # build_push_plan should emit a D for draft.tex, not empty!
    SyncEngine(repo).push(fast=True)
    assert "draft.tex" not in backend.files


# 4. Cross-ignore-boundary rename: ignored tracked -> synced fails to upload new file
def test_bug_rename_ignored_to_synced_misses_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    backend = prepare_repo(repo, {"main.tex": b"hello\n"})
    write(repo / "notes.log", "unique notes content 67890\n")
    commit_all(repo, "add ignored tracked file")
    # Simulate remote branch also carrying notes.log (as happens after a push!)
    git_ops.force_branch_to_ref(repo, "overleaf-remote", git_ops.head_commit(repo))

    (repo / "notes.log").rename(repo / "notes.tex")
    commit_all(repo, "rename ignored to synced")
    monkeypatch.setattr("ol_ce_sync.sync_engine.create_backend", lambda config: backend)

    SyncEngine(repo).push(fast=True)
    assert "notes.tex" in backend.files


# 5. diff.renames = copies causes Git C status to crash push
def test_bug_git_diff_renames_copies_breaks_push_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    content = b"line\n" * 50
    backend = prepare_repo(repo, {"main.tex": content})
    git_ops.run_git(repo, ["config", "diff.renames", "copies"])
    write(repo / "copy.tex", content)
    commit_all(repo, "copy main.tex")
    monkeypatch.setattr("ol_ce_sync.sync_engine.create_backend", lambda config: backend)

    SyncEngine(repo).push(fast=True)
    assert backend.files.get("copy.tex") == content


# 6. Chained rename (a.tex -> b.tex, b.tex -> c.tex) fails due to alphabetical execution order
def test_bug_chained_rename_collides_on_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    backend = prepare_repo(repo, {"a.tex": b"content-A\n" * 10, "b.tex": b"content-B\n" * 10})
    (repo / "b.tex").rename(repo / "c.tex")
    (repo / "a.tex").rename(repo / "b.tex")
    commit_all(repo, "chained rename a->b, b->c")
    monkeypatch.setattr("ol_ce_sync.sync_engine.create_backend", lambda config: backend)

    SyncEngine(repo).push(fast=True)
    assert backend.files == {"b.tex": b"content-A\n" * 10, "c.tex": b"content-B\n" * 10}


# 7. project_safety fails to reject FIFO (named pipe) due to dead code under path.is_file()
def test_bug_project_safety_misses_fifo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    os.mkfifo(repo / "pipe_entry")
    with pytest.raises(ConfigError, match="special filesystem entry"):
        validate_local_project_tree(repo)


# 8. utils/text.py misclassifies valid UTF-8 as binary when a multi-byte char crosses byte 4096
def test_bug_utf8_char_crossing_4096_classified_as_binary() -> None:
    # 4095 ASCII bytes + 3-byte Chinese character '中' (E4 B8 AD) -> split at byte 4096!
    content = (b"a" * 4095) + "中文配置\n".encode()
    assert is_text_path("config.yaml", content) is True


# 9. safe_extract_zip misses case-folding collision on parent dirs (Figures/a.png vs figures/b.png)
def test_bug_safe_extract_zip_misses_parent_dir_case_collision(tmp_path: Path) -> None:
    archive_path = tmp_path / "snapshot.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("Figures/a.png", b"img1")
        archive.writestr("figures/b.png", b"img2")

    with pytest.raises(OlSyncError, match="collide"):
        safe_extract_zip(archive_path, tmp_path / "out")


# 10. http_backend.move_path renames in source folder before moving, colliding with sibling
def test_bug_http_backend_move_path_collides_with_source_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = default_config(tmp_path, host="http://example.test", project_id="p1")
    backend = HttpBackend(cfg)
    folder_a = HttpEntity(
        id="fa",
        name="a",
        type="folder",
        path="a",
        children=[
            HttpEntity(id="d1", name="foo.tex", type="doc", path="a/foo.tex"),
            HttpEntity(id="d2", name="bar.tex", type="doc", path="a/bar.tex"),
        ],
    )
    folder_b = HttpEntity(id="fb", name="b", type="folder", path="b", children=[])
    root = HttpEntity(
        id="root", name="rootFolder", type="folder", path="", children=[folder_a, folder_b]
    )
    backend._tree_cache = root

    # Track real folder contents in simulated Overleaf server
    folders = {"fa": {"d1": "foo.tex", "d2": "bar.tex"}, "fb": {}}

    def fake_request(method: str, path: str, **kwargs):
        payload = kwargs.get("json", {})
        if path.endswith("/rename"):
            entity_id = path.split("/")[-2]
            new_name = payload["name"]
            for fid, contents in folders.items():
                if entity_id in contents:
                    if new_name in contents.values():
                        raise BackendError(f"400: {new_name} already exists in folder {fid}")
                    contents[entity_id] = new_name
                    break
        elif path.endswith("/move"):
            entity_id = path.split("/")[-2]
            dest_fid = payload["folder_id"]
            for _fid, contents in folders.items():
                if entity_id in contents:
                    name = contents[entity_id]
                    if name in folders[dest_fid].values():
                        raise BackendError(f"400: {name} already exists in folder {dest_fid}")
                    del contents[entity_id]
                    folders[dest_fid][entity_id] = name
                    break
        return None

    monkeypatch.setattr(backend, "_request", fake_request)
    # Moving a/foo.tex -> b/bar.tex should succeed because b/bar.tex does NOT exist!
    backend.move_path("p1", "a/foo.tex", "b/bar.tex")
    assert folders["fb"].get("d1") == "bar.tex"


# 11. ol auth status fails before ol init even when session.json exists
def test_bug_auth_status_fails_without_host_before_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    session_file = repo / ".ol-sync" / "session.json"
    session_from_cookie_header(
        "http://example.test", "default", "sharelatex.sid=abc"
    ).save(session_file)
    monkeypatch.chdir(repo)

    class FakeStatus:
        logged_in = True
        email = "user@example.test"
        user_id = "u1"
        error = None

    monkeypatch.setattr("ol_ce_sync.cli.check_session", lambda **kwargs: FakeStatus())
    assert cli.main(["auth", "status"]) == 0


# 12. AuthSession.build_requests_session drops cookie.secure flag
def test_bug_build_requests_session_drops_secure_flag() -> None:
    auth_session = AuthSession(
        host="https://overleaf.example.com",
        profile="default",
        cookies=(
            StoredCookie(
                name="sharelatex.sid",
                value="secret",
                domain="overleaf.example.com",
                path="/",
                secure=True,
            ),
        ),
        created_at=0.0,
        ssl_verify=True,
    )
    req_session = auth_session.build_requests_session()
    jar_cookies = list(req_session.cookies)
    assert len(jar_cookies) == 1
    assert jar_cookies[0].secure is True


# 13. require_clean_worktree_before_push = false pushes committed HEAD, never dirty worktree
def test_bug_dirty_worktree_push_only_pushes_committed_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    backend = prepare_repo(repo, {"main.tex": b"v1\n"})
    cfg_path = repo / ".ol-sync" / "config.toml"
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8").replace(
            "require_clean_worktree_before_push = true",
            "require_clean_worktree_before_push = false",
        ),
        encoding="utf-8",
    )
    write(repo / "main.tex", "v2-committed\n")
    commit_all(repo, "commit v2")
    write(repo / "main.tex", "v3-UNCOMMITTED\n")
    monkeypatch.setattr("ol_ce_sync.sync_engine.create_backend", lambda config: backend)

    SyncEngine(repo).push()
    assert backend.files["main.tex"] == b"v2-committed\n"
    assert git_ops.ref_tree_files(repo, "overleaf-remote", [])["main.tex"] == b"v2-committed\n"


# 14. Replacing a directory with a file orders D before A and deletes empty remote folder
def test_bug_replace_dir_with_file_ordering_and_empty_folder_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    prepare_repo(repo, {"dir/bar.tex": b"hello\n"})
    (repo / "dir" / "bar.tex").unlink()
    (repo / "dir").rmdir()
    write(repo / "dir", "now a file\n")
    commit_all(repo, "dir replaced by file")
    base = git_ops.head_commit(repo, "overleaf-remote")
    plan = build_push_plan(repo, base, [".ol-sync/"])
    assert [(op.status, op.path) for op in plan] == [("D", "dir/bar.tex"), ("A", "dir")]

    # Also verify HttpBackend._write_file deletes an empty folder before uploading file
    cfg = default_config(tmp_path, host="http://example.test", project_id="p1")
    hb = HttpBackend(cfg)
    empty_dir = HttpEntity(id="f_dir", name="dir", type="folder", path="dir", children=[])
    root = HttpEntity(id="root", name="rootFolder", type="folder", path="", children=[empty_dir])
    hb._tree_cache = root
    deleted_paths: list[str] = []
    uploaded: list[tuple[str, str, bytes]] = []

    monkeypatch.setattr(hb, "_load_tree_from_socket", lambda pid: root)
    monkeypatch.setattr(
        hb,
        "_request",
        lambda method, path, **kw: deleted_paths.append(f"{method} {path}"),
    )
    monkeypatch.setattr(
        hb,
        "_upload_new_file",
        lambda pid, fid, name, content: uploaded.append((fid, name, content)),
    )
    hb._write_file("p1", "dir", b"now a file\n")
    assert deleted_paths == ["DELETE /project/p1/folder/f_dir"]
    assert uploaded == [("root", "dir", b"now a file\n")]


# 15. http_backend.move_path handles double collision (a/bar.tex AND b/foo.tex both exist)
def test_bug_http_backend_move_path_double_collision_uses_temp_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = default_config(tmp_path, host="http://example.test", project_id="p1")
    backend = HttpBackend(cfg)
    folder_a = HttpEntity(
        id="fa",
        name="a",
        type="folder",
        path="a",
        children=[
            HttpEntity(id="d1", name="foo.tex", type="doc", path="a/foo.tex"),
            HttpEntity(id="d2", name="bar.tex", type="doc", path="a/bar.tex"),
        ],
    )
    folder_b = HttpEntity(
        id="fb",
        name="b",
        type="folder",
        path="b",
        children=[
            HttpEntity(id="d3", name="foo.tex", type="doc", path="b/foo.tex"),
        ],
    )
    root = HttpEntity(
        id="root", name="rootFolder", type="folder", path="", children=[folder_a, folder_b]
    )
    backend._tree_cache = root
    folders = {"fa": {"d1": "foo.tex", "d2": "bar.tex"}, "fb": {"d3": "foo.tex"}}

    def fake_request(method: str, path: str, **kwargs):
        payload = kwargs.get("json", {})
        if path.endswith("/rename"):
            entity_id = path.split("/")[-2]
            new_name = payload["name"]
            for fid, contents in folders.items():
                if entity_id in contents:
                    if new_name in contents.values():
                        raise BackendError(f"400: {new_name} already exists in folder {fid}")
                    contents[entity_id] = new_name
                    break
        elif path.endswith("/move"):
            entity_id = path.split("/")[-2]
            dest_fid = payload["folder_id"]
            for _fid, contents in folders.items():
                if entity_id in contents:
                    name = contents[entity_id]
                    if name in folders[dest_fid].values():
                        raise BackendError(f"400: {name} already exists in folder {dest_fid}")
                    del contents[entity_id]
                    folders[dest_fid][entity_id] = name
                    break
        return None

    monkeypatch.setattr(backend, "_request", fake_request)
    backend.move_path("p1", "a/foo.tex", "b/bar.tex")
    assert folders["fb"].get("d1") == "bar.tex"
    assert folders["fb"].get("d3") == "foo.tex"
    assert folders["fa"].get("d2") == "bar.tex"
