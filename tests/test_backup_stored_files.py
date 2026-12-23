"""Issue #1620: a backup says which stored files it lacks, `verify` checks a
finished one, and a failed one leaves nothing behind."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from netbbs import backup as backup_module
from netbbs.auth.users import create_user
from netbbs.backup import BackupError, create_backup, main, restore_backup
from netbbs.files.areas import create_file_area
from netbbs.files.entries import upload_file
from netbbs.link.node_identity import bootstrap_node_identity
from netbbs.operational_history import list_operational_run_history
from netbbs.storage.database import Database

GAME = b"game " * 400
MAP = b"map " * 100


@pytest.fixture(autouse=True)
def isolated_voidrunner_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("VOIDRUNNER_SAVE_DIR", str(tmp_path / "voidrunner-careers"))


@pytest.fixture
def node(tmp_path):
    """A node with an identity and two files in the area "Games"."""
    db_path = tmp_path / "node" / "netbbs.db"
    db_path.parent.mkdir()
    identity_dir = tmp_path / "node" / "identity"
    bootstrap_node_identity("test-node").save(identity_dir)
    db = Database(db_path)
    try:
        sysop = create_user(db, "sysop", password="hunter2", user_level=255)
        area = create_file_area(db, "Games", creator=sysop)
        for name, data in (("game.zip", GAME), ("map.txt", MAP)):
            upload_file(db, area, sysop, name, data)
    finally:
        db.close()
    return {"db_path": db_path, "identity_dir": identity_dir}


def _stored(root: Path, content: bytes) -> Path:
    """Where `content` lies under a node's or a backup's file storage."""
    sha256 = hashlib.sha256(content).hexdigest()
    return root / sha256[:2] / sha256


def _node_storage(node) -> Path:
    return node["db_path"].parent / "netbbs_files"


def _delete_on_the_node(node, content: bytes) -> None:
    """What deleting an entry and then reclaiming its storage leaves."""
    path = _stored(_node_storage(node), content)
    conn = sqlite3.connect(node["db_path"])
    conn.execute("DELETE FROM files WHERE sha256 = ?", (path.name,))
    conn.commit()
    conn.close()
    path.unlink()


def _during_the_file_copy(monkeypatch, *, once_listed=None, once_copied=None) -> None:
    """Let the node act while a backup copies its file storage: when the
    storage has been listed but not read, or when it has been copied."""
    real_copytree = backup_module.shutil.copytree

    def copytree(source, target, *args, **kwargs):
        if Path(target).name != "files":  # another tree, or a folder within this one
            return real_copytree(source, target, *args, **kwargs)
        ignore = kwargs.pop("ignore")

        def listed(directory, names):
            if once_listed is not None:
                once_listed(Path(directory))
            return ignore(directory, names)

        real_copytree(source, target, *args, ignore=listed, **kwargs)
        if once_copied is not None:
            once_copied()

    monkeypatch.setattr(backup_module.shutil, "copytree", copytree)


def _verify(backup: Path, capsys) -> tuple[bool, str]:
    """Run `verify` as a SysOp does: whether it exited cleanly, and its output
    on one line."""
    capsys.readouterr()
    try:
        main(["verify", "--from", str(backup)])
        failure = ""
    except SystemExit as exc:
        assert isinstance(exc.code, str)  # exits 1, saying this on stderr
        failure = exc.code
    return not failure, " ".join((capsys.readouterr().out + failure).split())


def _contents(directory: Path) -> dict[str, bytes]:
    return {path.relative_to(directory).as_posix(): path.read_bytes()
            for path in directory.rglob("*") if path.is_file()}


# -- verify --------------------------------------------------------------------


def test_verify_passes_on_a_good_backup(tmp_path, node, capsys):
    backup = create_backup(**node, destination=tmp_path / "backup")

    good, output = _verify(backup, capsys)

    assert good, output
    assert "is good" in output and "2 listed files" in output


@pytest.mark.parametrize("damage, reported", [
    (lambda path: path.unlink(), "is missing"),
    (lambda path: path.write_bytes(GAME[:500]), "is damaged: 500 bytes instead of 2000"),
    (lambda path: path.write_bytes(GAME[:-1] + b"X"), "is damaged: its content was altered"),
], ids=["missing", "short", "altered"])
def test_verify_names_a_file_that_is_missing_short_or_altered(tmp_path, node, capsys, damage, reported):
    backup = create_backup(**node, destination=tmp_path / "backup")
    damage(_stored(backup / "files", GAME))

    good, output = _verify(backup, capsys)

    assert not good
    assert f'"game.zip" in file area "Games" {reported}' in output
    assert "map.txt" not in output
    assert "1 problem in" in output


def test_verify_lists_every_problem_rather_than_the_first(tmp_path, node, capsys):
    backup = create_backup(**node, destination=tmp_path / "backup")
    _stored(backup / "files", MAP).unlink()
    unlisted = backup / "files" / "00" / ("0" * 64)
    unlisted.parent.mkdir(exist_ok=True)
    unlisted.write_bytes(b"not what its name says")
    (backup / "identity" / "transitions.json").unlink()
    conn = sqlite3.connect(backup / "netbbs.db")
    conn.execute("DELETE FROM node_config")
    conn.execute("INSERT INTO node_config (key, value) VALUES ('altered', 'yes')")
    conn.commit()
    conn.close()

    good, output = _verify(backup, capsys)

    assert not good
    assert '"map.txt" in file area "Games" is missing' in output
    assert "no file area lists is damaged (files/00/" in output
    assert "missing 'identity/transitions.json'" in output
    assert "checksum mismatch for 'netbbs.db'" in output


def test_verify_reports_an_unreadable_database_instead_of_crashing(tmp_path, node, capsys):
    backup = create_backup(**node, destination=tmp_path / "backup")
    (backup / "netbbs.db").write_bytes(b"no database at all" * 500)

    good, output = _verify(backup, capsys)

    assert not good
    assert "checksum mismatch for 'netbbs.db'" in output and "database snapshot cannot be read" in output


def test_verify_refuses_a_directory_that_is_no_backup(tmp_path, capsys):
    good, output = _verify(tmp_path, capsys)

    assert not good and "not a backup directory" in output


@pytest.mark.parametrize("damaged", [False, True])
def test_verify_changes_nothing_in_the_backup(tmp_path, node, capsys, damaged):
    from tests.test_backup import _populate_war_dialer

    _populate_war_dialer(node["db_path"])
    backup = create_backup(**node, destination=tmp_path / "backup")
    if damaged:
        _stored(backup / "files", GAME).write_bytes(b"short")
    before = _contents(backup)

    good, output = _verify(backup, capsys)

    assert good is not damaged, output
    assert _contents(backup) == before


# -- what create reports ---------------------------------------------------------


@pytest.mark.parametrize("damage, state", [
    (lambda path: path.unlink(), "missing"),
    (lambda path: path.write_bytes(GAME[:500]), "damaged"),
], ids=["missing", "short"])
def test_a_file_missing_from_the_node_is_named_and_the_backup_still_restores(tmp_path, node, capsys, damage, state):
    damage(_stored(_node_storage(node), GAME))
    backup = tmp_path / "backup"

    main(["create", "--db", str(node["db_path"]), "--identity-dir", str(node["identity_dir"]), "--to", str(backup)])

    output = " ".join(capsys.readouterr().out.split())
    assert "WARNING: 1 stored file is missing or damaged" in output
    assert f'"game.zip" in file area "Games": {state}' in output
    assert "map.txt" not in output
    good, output = _verify(backup, capsys)
    assert not good and '"game.zip" in file area "Games" is missing' in output

    main(["restore", "--from", str(backup), "--db", str(tmp_path / "restored" / "netbbs.db"),
          "--identity-dir", str(tmp_path / "restored-identity")])

    output = " ".join(capsys.readouterr().out.split())
    assert 'WARNING: this backup lists 1 file it has no content for.' in output and '"game.zip"' in output
    assert _stored(tmp_path / "restored" / "netbbs_files", MAP).read_bytes() == MAP


def test_the_backup_history_counts_missing_files(tmp_path, node):
    _stored(_node_storage(node), GAME).unlink()
    _stored(_node_storage(node), MAP).unlink()

    create_backup(**node, destination=tmp_path / "backup")

    db = Database(node["db_path"])
    try:
        run, = list_operational_run_history(db, "backup")
    finally:
        db.close()
    assert run.outcome == "succeeded; 2 stored files missing or damaged"


def test_a_file_name_cannot_send_terminal_controls_to_the_sysop(tmp_path, node, capsys):
    conn = sqlite3.connect(node["db_path"])
    conn.execute("UPDATE files SET filename = ? WHERE filename = 'game.zip'", ("ga\x1b[2Jme.zip",))
    conn.commit()
    conn.close()
    _stored(_node_storage(node), GAME).unlink()

    main(["create", "--db", str(node["db_path"]), "--identity-dir", str(node["identity_dir"]),
          "--to", str(tmp_path / "backup")])
    created = capsys.readouterr().out
    _good, verified = _verify(tmp_path / "backup", capsys)

    assert "ga[2Jme.zip" in created and "ga[2Jme.zip" in verified
    assert "\x1b" not in created + verified


# -- a live node ------------------------------------------------------------------


def test_a_file_deleted_while_the_backup_runs_is_no_fault(tmp_path, node, monkeypatch, capsys):
    """The snapshot still lists it. Its content goes after the storage was
    listed, the moment at which a plain copy fails."""
    victim = _stored(_node_storage(node), GAME)

    def delete(directory):
        if directory == victim.parent:
            _delete_on_the_node(node, GAME)

    _during_the_file_copy(monkeypatch, once_listed=delete)

    backup = create_backup(**node, destination=tmp_path / "backup")

    assert not victim.exists()
    assert backup_module.stored_file_warnings(backup) == []
    good, output = _verify(backup, capsys)
    assert good, output
    assert "1 listed file was deleted on the node while this backup was made" in output
    assert _stored(backup / "files", MAP).read_bytes() == MAP


def test_a_file_put_back_while_the_backup_runs_is_captured(tmp_path, node, monkeypatch, capsys):
    """Deleted and uploaded again: absent when the copy came past, there
    afterwards."""
    path = _stored(_node_storage(node), GAME)
    path.unlink()
    _during_the_file_copy(monkeypatch, once_copied=lambda: path.write_bytes(GAME))

    backup = create_backup(**node, destination=tmp_path / "backup")

    assert backup_module.stored_file_warnings(backup) == []
    good, output = _verify(backup, capsys)
    assert good, output


# -- a backup that fails ------------------------------------------------------------


@pytest.mark.parametrize("step", ["database", "files", "identity", "manifest"])
def test_a_failed_backup_can_be_retried_to_the_same_path(tmp_path, node, monkeypatch, step):
    full = OSError(28, "No space left on device")
    real_copytree = backup_module.shutil.copytree

    def out_of_space(*args, **kwargs):
        raise full

    def copytree(source, target, *args, **kwargs):
        if Path(target).name == step:
            Path(target).mkdir()
            raise full
        return real_copytree(source, target, *args, **kwargs)

    destination = tmp_path / "backup"
    with monkeypatch.context() as broken:
        if step == "database":
            broken.setattr(backup_module, "snapshot_database", out_of_space)
        elif step == "manifest":
            broken.setattr(backup_module.json, "dumps", out_of_space)
        else:
            broken.setattr(backup_module.shutil, "copytree", copytree)
        with pytest.raises(OSError, match="No space left"):
            create_backup(**node, destination=destination)
    assert not destination.exists()

    assert create_backup(**node, destination=destination) == destination
    assert json.loads((destination / "manifest.json").read_text())["checksums"]


def test_a_file_that_cannot_be_copied_stops_the_backup_at_once(tmp_path, node, monkeypatch, capsys):
    """A full disk, met while copying the files: one clear line, no list of
    every file that did not fit, and nothing left behind."""
    def disk_full(source, target):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(backup_module.shutil, "copystat", disk_full)

    with pytest.raises(SystemExit) as failure:
        main(["create", "--db", str(node["db_path"]), "--identity-dir", str(node["identity_dir"]),
              "--to", str(tmp_path / "backup")])
    said = " ".join(failure.value.code.split())
    assert said.startswith("backup failed: could not copy ") and said.endswith(": No space left on device")
    assert not (tmp_path / "backup").exists()


# -- SQLite's side files --------------------------------------------------------------


def test_a_backup_holds_no_sqlite_side_files(tmp_path, node):
    from tests.test_backup import _populate_war_dialer

    _populate_war_dialer(node["db_path"])  # its check opens the snapshot once more

    backup = create_backup(**node, destination=tmp_path / "backup")

    assert [name for name in _contents(backup) if name.endswith(("-wal", "-shm", "-journal"))] == []


def test_a_backup_from_before_these_checks_still_verifies_and_restores(tmp_path, node, capsys):
    backup = create_backup(**node, destination=tmp_path / "backup")
    manifest = json.loads((backup / "manifest.json").read_text())
    del manifest["stored_files"]
    (backup / "manifest.json").write_text(json.dumps(manifest))
    for suffix in ("-wal", "-shm"):
        (backup / f".netbbs.db.managed-dns-snapshot{suffix}").write_bytes(b"")

    good, output = _verify(backup, capsys)
    assert good, output
    target = tmp_path / "restored" / "netbbs.db"
    restore_backup(source=backup, db_path=target, identity_dir=tmp_path / "restored-identity")

    assert target.exists() and _stored(tmp_path / "restored" / "netbbs_files", GAME).read_bytes() == GAME
    assert [path.name for path in target.parent.iterdir() if "managed-dns-snapshot" in path.name] == []


def test_restore_still_refuses_a_damaged_stored_file(tmp_path, node):
    backup = create_backup(**node, destination=tmp_path / "backup")
    _stored(backup / "files", GAME).write_bytes(GAME[:500])

    with pytest.raises(BackupError, match="does not match its own content hash"):
        restore_backup(source=backup, db_path=tmp_path / "restored.db", identity_dir=tmp_path / "restored-identity")
    assert not (tmp_path / "restored.db").exists()
