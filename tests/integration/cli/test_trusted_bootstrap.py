"""B2: real SQLite and daemon processes; only synthetic private profiles are used."""

import hashlib
import json
import os
import re
import select
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from openbot.cli import _seed_daemon_profile_db, discover_cli_session
from openbot.storage.migrate import connect, load_migrations, migrate
from openbot.storage.profile_files import prepare_profile_directory

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def bootstrap_db(tmp_path):
    path = tmp_path / "state.sqlite"
    migrate(path, load_migrations(ROOT / "db/migrations"))
    db = connect(path)
    try:
        yield db
    finally:
        db.close()


def seed(db, profile_id="pro_synthetic", workspace_id="wsp_synthetic"):
    return _seed_daemon_profile_db(
        db, profile_id=profile_id, workspace_id=workspace_id, runtime_epoch="ep_synthetic"
    )


def test_bootstrap_random_identity_is_loaded_from_database(bootstrap_db):
    db = bootstrap_db
    seed(db)
    owner = db.execute("SELECT principal_id FROM principals WHERE role='OWNER'").fetchone()[0]
    session = db.execute("SELECT session_id FROM sessions").fetchone()[0]
    assert re.fullmatch(r"pri_[0-9a-f]{32}", owner)
    assert re.fullmatch(r"ses_[0-9a-f]{32}", session)
    context = seed(db)
    assert context.principal_id == owner
    assert context.session_id == session


def test_bootstrap_identity_creation_uses_server_utc_clock(bootstrap_db, monkeypatch):
    monkeypatch.setattr("time.time_ns", lambda: 1_800_000_000_000_000_000)
    seed(bootstrap_db)
    assert (
        bootstrap_db.execute("SELECT created_at FROM principals").fetchone()[0] == 1_800_000_000_000
    )


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE principals SET status='REVOKED',revoked_at=1234 WHERE role='OWNER'",
        "UPDATE sessions SET status='CLOSED',version=version+1",
        "UPDATE workspaces SET status='DISABLED',version=version+1",
    ],
)
def test_bootstrap_does_not_recreate_revoked_or_unavailable_identity(bootstrap_db, sql):
    db = bootstrap_db
    seed(db)
    db.execute(sql)
    before = list(db.iterdump())
    with pytest.raises(PermissionError, match="PROFILE_IDENTITY_INVALID"):
        seed(db)
    assert list(db.iterdump()) == before


def test_bootstrap_rejects_legacy_test_owner_without_rekeying(bootstrap_db):
    db = bootstrap_db
    seed(db)
    db.execute("PRAGMA foreign_keys=OFF")
    db.execute("UPDATE principals SET principal_id='pri_test1'")
    db.execute("UPDATE sessions SET owner_id='pri_test1',session_id='ses_test1'")
    db.execute("PRAGMA foreign_keys=ON")
    before = list(db.iterdump())
    with pytest.raises(PermissionError, match="PROFILE_IDENTITY_INVALID"):
        seed(db)
    assert list(db.iterdump()) == before


def test_bootstrap_rejects_mismatched_profile_label(bootstrap_db):
    seed(bootstrap_db)
    with pytest.raises(PermissionError, match="PROFILE_IDENTITY_INVALID"):
        seed(bootstrap_db, profile_id="pro_other")


def test_bootstrap_loads_current_identity_revision_and_rejects_ambiguous_local_sessions(
    bootstrap_db,
):
    db = bootstrap_db
    seed(db)
    db.execute("UPDATE profile_config SET identity_epoch=2,version=version+1")
    assert seed(db).identity_epoch == 2
    owner, workspace = db.execute("SELECT owner_id,workspace_id FROM sessions").fetchone()
    db.execute(
        "INSERT INTO sessions(session_id,owner_id,workspace_id,status,created_at,updated_at) "
        "VALUES(?, ?, ?, 'OPEN', 1000,1000)",
        ("ses_" + "f" * 32, owner, workspace),
    )
    with pytest.raises(PermissionError, match="PROFILE_IDENTITY_INVALID"):
        seed(db)


def test_bootstrap_initial_identity_rows_rollback_together(bootstrap_db):
    db = bootstrap_db
    db.execute(
        "CREATE TRIGGER synthetic_bootstrap_failure BEFORE INSERT ON principals "
        "BEGIN SELECT RAISE(ABORT, 'synthetic-bootstrap-failure'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="synthetic-bootstrap-failure"):
        seed(db)
    for table in (
        "profile_config",
        "principals",
        "sessions",
        "workspaces",
        "runtime_instances",
        "policy_revisions",
        "tool_registry",
    ):
        assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_profile_rejects_unprotected_writable_ancestor(tmp_path):
    shared = tmp_path / "shared-parent"
    shared.mkdir(mode=0o777)
    shared.chmod(0o777)
    with pytest.raises(PermissionError, match="PROFILE_DIRECTORY_UNSAFE"):
        prepare_profile_directory(shared / "private-profile")


def test_profile_uses_validated_parent_after_ancestor_symlink_swap(tmp_path, monkeypatch):
    safe, alternate, shared = (tmp_path / name for name in ("safe", "alternate", "shared"))
    for directory in (safe, alternate, shared):
        directory.mkdir(mode=0o700)
    alternate.chmod(0o777)
    shared.chmod(0o777)
    alias = shared / "parent"
    alias.symlink_to(safe, target_is_directory=True)
    original_mkdir = Path.mkdir

    def swap_then_mkdir(path, *args, **kwargs):
        if path.name == "profile" and alias.resolve() == safe:
            alias.unlink()
            alias.symlink_to(alternate, target_is_directory=True)
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", swap_then_mkdir)
    profile = prepare_profile_directory(alias / "profile")
    assert profile == safe / "profile"
    assert not (alternate / "profile").exists()


def test_profile_creates_private_intermediate_directories_even_with_group_write_umask(tmp_path):
    original_umask = os.umask(0o002)
    try:
        profile = prepare_profile_directory(tmp_path / "new-parent" / "profile")
    finally:
        os.umask(original_umask)
    assert profile.parent.stat().st_mode & 0o077 == 0
    assert prepare_profile_directory(profile) == profile


@contextmanager
def daemon(profile):
    env = {**os.environ, "PYTHONPATH": str(ROOT / "services/core/src")}
    process = subprocess.Popen(
        [sys.executable, "-m", "openbot", "daemon", "serve", "--profile-dir", str(profile)],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert select.select([process.stdout], [], [], 12)[0], "DAEMON_START_TIMEOUT"
        metadata = json.loads(process.stdout.readline())
        assert "host" in metadata, metadata
        yield process, metadata
    finally:
        if process.poll() is None:
            process.terminate()
        process.communicate(timeout=8)


def identity_from_disk(profile):
    db = connect(profile / "state.sqlite", readonly=True)
    try:
        return db.execute(
            "SELECT p.profile_id,p.identity_epoch,s.owner_id,s.session_id,s.workspace_id "
            "FROM profile_config p JOIN sessions s ON s.channel_identity_id IS NULL"
        ).fetchone()
    finally:
        db.close()


def test_real_daemon_restart_preserves_random_identity_and_authenticated_scope(tmp_path):
    profile = tmp_path / "private-profile"
    with daemon(profile) as (first, meta):
        identity = identity_from_disk(profile)
        assert profile.stat().st_mode & 0o077 == 0
        assert (profile / "owner_cli.token").stat().st_mode & 0o077 == 0
        for value, prefix in [
            (identity[0], "pro_"),
            (identity[2], "pri_"),
            (identity[3], "ses_"),
            (identity[4], "wsp_"),
        ]:
            assert re.fullmatch(prefix + "[0-9a-f]{32}", value)
        assert meta["profile_id"] == identity[0]
        session = discover_cli_session(profile)
        assert session is not None
        assert session.call("GET", "/v1/health").status_code == 200
        invalid_session = replace(session, token="obt_owner_cli_" + "0" * 48)
        assert invalid_session.call("GET", "/v1/health").status_code == 401
        assert (
            session.call(
                "POST",
                "/v1/tasks",
                body={
                    "workspace_id": meta["workspace_id"],
                    "goal": "synthetic bootstrap scope",
                    "network_mode": "OFFLINE",
                    "owner_id": "pri_test1",
                },
                idempotency_key="synthetic-forged-owner",
            ).status_code
            == 400
        )
        assert (
            session.call(
                "POST",
                "/v1/tasks",
                body={
                    "workspace_id": meta["workspace_id"],
                    "goal": "synthetic bootstrap scope",
                    "network_mode": "OFFLINE",
                },
                idempotency_key="synthetic-valid-owner",
            ).status_code
            == 201
        )
        first_pid = first.pid
        token_digest = hashlib.sha256((profile / "owner_cli.token").read_bytes()).digest()
        db = connect(profile / "state.sqlite", readonly=True)
        try:
            assert db.execute("SELECT owner_id FROM tasks").fetchall() == [(identity[2],)]
            assert db.execute("SELECT count(*) FROM operation_attempts").fetchone()[0] == 0
        finally:
            db.close()
    with daemon(profile) as (second, meta):
        assert second.pid != first_pid
        assert identity_from_disk(profile) == identity
        assert hashlib.sha256((profile / "owner_cli.token").read_bytes()).digest() == token_digest
        assert meta["profile_id"] == identity[0]
    db = connect(profile / "state.sqlite")
    try:
        db.execute("UPDATE principals SET status='REVOKED',revoked_at=1234 WHERE role='OWNER'")
    finally:
        db.close()
    result = subprocess.run(
        [sys.executable, "-m", "openbot", "daemon", "serve", "--profile-dir", str(profile)],
        env={**os.environ, "PYTHONPATH": str(ROOT / "services/core/src")},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 3
    assert "PROFILE_IDENTITY_INVALID" in result.stdout


@pytest.mark.parametrize(
    "unsafe", ["permissions", "profile_symlink", "token_symlink", "token_hardlink"]
)
def test_daemon_refuses_unsafe_profile_without_following_external_target(tmp_path, unsafe):
    profile = tmp_path / "profile"
    profile.mkdir(mode=0o700)
    outside = tmp_path / "outside"
    outside.write_bytes(b"synthetic-outside-marker")
    outside.chmod(0o600)
    if unsafe == "permissions":
        profile.chmod(0o755)
    elif unsafe == "profile_symlink":
        profile.rmdir()
        target = tmp_path / "other-profile"
        target.mkdir(mode=0o700)
        profile.symlink_to(target, target_is_directory=True)
    elif unsafe == "token_symlink":
        (profile / "owner_cli.token").symlink_to(outside)
    else:
        os.link(outside, profile / "owner_cli.token")
    result = subprocess.run(
        [sys.executable, "-m", "openbot", "daemon", "serve", "--profile-dir", str(profile)],
        env={**os.environ, "PYTHONPATH": str(ROOT / "services/core/src")},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 3
    assert "PROFILE_" in result.stdout
    assert outside.read_bytes() == b"synthetic-outside-marker"
    assert not (profile / "state.sqlite").exists()
