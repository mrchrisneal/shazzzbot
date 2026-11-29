import base64
import hashlib
import json
import os

import pytest

from shazzzbot.helper import generation_handoff as gh
from shazzzbot.helper.hooktrust import HANDOFF, RECOVERY_FIELD

OWNER = "a" * 32
SNAP = "20261128-120000.0123456789ab"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read(fd, name):
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd), "rb") as stream:
        return stream.read()


def write(fd, name, data):
    gh.replace_private(fd, name, data)


def directory(path):
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY)


class Scene:
    def __init__(self, tmp_path, monkeypatch):
        self.home = tmp_path / "home"
        self.transactions = self.home / "transactions"
        self.transactions.mkdir(parents=True, mode=0o700)
        self.transactions.chmod(0o700)
        (tmp_path / "flash").mkdir()
        self.hook = tmp_path / "flash" / "script"
        self.pending = True
        self.previous = b"#!/old\n"
        self.marker = True
        self.complete = True
        self.config = b"{}"
        self.live = []
        self.prior = {"archive_format": 2}
        self.recovery = None
        self.record = {}
        self.identity = {}
        self.old_identity = {}
        self.trust = {}
        monkeypatch.setattr(gh, "parse_hook", lambda *args, **kwargs: self._trust)
        monkeypatch.setattr(gh, "decision", lambda *args: self.complete)
        monkeypatch.setattr(gh, "read_generation", lambda *args: (None, self.config))
        monkeypatch.setattr(gh, "read_generation_entry", lambda *args: None)
        monkeypatch.setattr(gh, "verify_predecessor", lambda *args: None)
        monkeypatch.setattr(gh, "read_live_config", lambda *args: self.live.pop(0))

    @property
    def body(self):
        return b"#!/new\nPENDING = " + (b"true" if self.pending else b"false") + b"\n"

    def digest(self, pending):
        return sha(gh.selector_state(self.body, pending=pending) if self.pending != pending else self.body)

    def run(self, commit_only=False, on_predecessor=None):
        old = {"install_id": OWNER, "hook": str(self.hook),
               "hook_sha256": sha(self.previous) if self.previous is not None else "", **self.old_identity}
        record = {"format": 1, "snapshot": str(self.transactions / SNAP), "helper_only": True,
                  "identity": base64.b64encode(json.dumps(old).encode()).decode(),
                  "previous": base64.b64encode(self.previous).decode() if self.previous is not None else None,
                  "legacy": {}, "mirror": None, **self.record}
        raw = json.dumps(record).encode()
        self._trust = {"TRUST_FORMAT": 2, "PENDING": self.pending, RECOVERY_FIELD: self.recovery or sha(raw),
                       "PRIOR": self.prior if self.previous is not None else None, "ACTIVE": {"id": "new"},
                       **self.trust}
        identity = {"format": 1, "install_id": OWNER, "hook": str(self.hook), "hook_sha256": self.digest(True),
                    "active": True, **self.identity}
        (self.home / ".identity.json").write_text(json.dumps(identity))
        (self.transactions / HANDOFF).write_bytes(raw)
        if self.marker:
            marker = self.marker if isinstance(self.marker, str) else str(self.transactions / SNAP) + "\n"
            (self.transactions / "pending").write_text(marker)
        self.hook.write_bytes(self.body)
        fd = os.open(self.home, os.O_RDONLY | os.O_DIRECTORY)
        try:
            return gh.replay_generation(fd, self.home, self.hook, read=read, directory=directory, write=write,
                                        commit_only=commit_only, on_predecessor=on_predecessor)
        finally:
            os.close(fd)


@pytest.fixture
def scene(tmp_path, monkeypatch):
    return Scene(tmp_path, monkeypatch)


def test_commit_finalizes_the_selector_and_clears_the_handoff(scene):
    assert scene.run() is True
    finalized = b"#!/new\nPENDING = false\n"
    assert scene.hook.read_bytes() == finalized
    assert json.loads((scene.home / ".identity.json").read_bytes())["hook_sha256"] == sha(finalized)
    assert not (scene.transactions / "pending").exists() and not (scene.transactions / HANDOFF).exists()


def test_commit_of_a_finalized_selector_without_a_marker_keeps_the_hook(scene):
    scene.pending, scene.marker = False, False
    scene.identity = {"hook_sha256": "0" * 64}
    with pytest.raises(ValueError, match="identity changed"):
        scene.run()
    scene.identity = {"hook_sha256": sha(b"#!/new\nPENDING = false\n")}
    assert scene.run() is True
    assert scene.hook.read_bytes() == scene.body and not (scene.transactions / HANDOFF).exists()


def test_a_stale_handoff_behind_a_finalized_selector_is_ignored(scene):
    scene.pending, scene.marker, scene.recovery = False, False, "0" * 64
    scene.identity = {"hook_sha256": sha(b"#!/new\nPENDING = false\n")}
    assert scene.run() is None
    assert (scene.transactions / HANDOFF).exists()


@pytest.mark.parametrize(("change", "message"), [
    ({"recovery": "0" * 64}, "no longer matches the flash selector"),
    ({"trust": {"TRUST_FORMAT": 1}}, "no longer matches the flash selector"),
    ({"identity": {"active": 1}}, "invalid helper identity"),
    ({"record": {"format": 2}}, "invalid helper generation handoff"),
    ({"record": {"snapshot": "relative/" + SNAP}}, "invalid helper generation snapshot"),
    ({"record": {"helper_only": False}}, "invalid helper generation snapshot"),
    ({"marker": False}, "no longer matches the pending transaction"),
    ({"old_identity": {"install_id": "b" * 32}}, "predecessor no longer matches"),
    ({"identity": {"hook_sha256": "0" * 64}}, "identity changed"),
    ({"complete": False, "_commit_only": True}, "is not committed"),
    ({"config": None}, "committed helper config is missing"),
])
def test_replay_refuses_a_handoff_that_does_not_match(scene, change, message):
    for name, value in change.items():
        if name != "_commit_only":
            setattr(scene, name, value)
    with pytest.raises(ValueError, match=message):
        scene.run(commit_only=change.get("_commit_only", False))


def test_replay_refuses_a_marker_for_another_transaction(scene):
    scene.marker = "other\n"
    with pytest.raises(ValueError, match="pending transaction"):
        scene.run()


def test_replay_refuses_an_unsafe_transactions_directory(scene):
    scene.transactions.chmod(0o755)
    with pytest.raises(ValueError, match="unsafe helper handoff directory"):
        scene.run()


def test_rollback_without_a_predecessor_removes_the_hook(scene):
    scene.complete, scene.previous = False, None
    assert scene.run() is False
    assert not scene.hook.exists()


@pytest.mark.parametrize(("live", "drafts"), [([b"{}"], 0), ([None], 0), ([b"edit", b"edit"], 1)])
def test_format_one_rollback_restores_config(scene, live, drafts):
    scene.complete, scene.prior, scene.live = False, {"archive_format": 1}, list(live)
    config = scene.home / "config.json"
    if live[0] is not None:
        config.write_bytes(live[0])
    before = config.stat().st_ino if live == [b"{}"] else None
    assert scene.run() is False
    assert scene.hook.read_bytes() == scene.previous
    assert [path.read_bytes() for path in scene.home.glob("config.draft.*.json")] == [b"edit"] * drafts
    assert config.read_bytes() == scene.config
    if before is not None:
        assert config.stat().st_ino == before


def test_format_one_rollback_refuses_a_config_edited_mid_rollback(scene):
    scene.complete, scene.prior, scene.live = False, {"archive_format": 1}, [b"edit", b"again"]
    with pytest.raises(ValueError, match="changed during rollback"):
        scene.run()
    assert scene.hook.read_bytes() == scene.body
    assert json.loads((scene.home / ".identity.json").read_bytes())["hook_sha256"] == scene.digest(True)
    assert [path.read_bytes() for path in scene.home.glob("config.draft.*.json")] == [b"edit"]


def test_rollback_reports_the_predecessor(scene):
    scene.complete = False
    seen = []
    assert scene.run(on_predecessor=seen.append) is False
    assert seen == [scene.previous]


def test_preserve_draft_accepts_an_identical_existing_draft_and_refuses_a_collision(tmp_path):
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        gh.preserve_draft(fd, b"draft", read)
        gh.preserve_draft(fd, b"draft", read)
        name = next(tmp_path.glob("config.draft.*.json"))
        name.write_bytes(b"other")
        with pytest.raises(ValueError, match="digest prefix collision"):
            gh.preserve_draft(fd, b"draft", read)
    finally:
        os.close(fd)


def test_reconcile_mirror_skips_absent_refuses_invalid_and_tolerates_read_errors(monkeypatch):
    assert gh.reconcile_mirror(0, b"{}", None, read) is None
    with pytest.raises(ValueError, match="invalid helper config mirror"):
        gh.reconcile_mirror(0, b"{}", ["a", "b"], read)

    def broken(*args):
        raise OSError("gone")
    monkeypatch.setattr(gh, "read_live_config", broken)
    assert gh.reconcile_mirror(0, b"{}", [None], read) is None


def test_selector_state_refuses_an_unknown_selector():
    with pytest.raises(ValueError, match="invalid helper selector state"):
        gh.selector_state(b"#!/x\n", pending=True)


@pytest.fixture
def backups(tmp_path):
    root = tmp_path / "backups"
    (root / SNAP).mkdir(parents=True)
    home, hook = tmp_path / "home", tmp_path / "flash" / "script"
    manifest = {"format": 2, "helper": str(home), "helper_inode": [1, 2], "hook": str(hook.parent), "app": "/app"}
    (root / SNAP / "manifest.json").write_text(json.dumps(manifest))
    (root / SNAP / "recovery.json").write_text("{}")
    (root / ("journal." + SNAP)).write_text("{}")
    return root / SNAP, home, hook


def _decide(backups, helper_only, inode=(1, 2)):
    snapshot, home, hook = backups
    return gh.decision(snapshot, helper_only, home, hook, list(inode), OWNER, read, directory)


def _state(snapshot, home, hook, **changes):
    return {"role": "bot", "backup_root": str(snapshot.parent), "app_dir": "/app", "helper_dir": str(home),
            "hook_dir": str(hook.parent), "install_id": OWNER, "helper_changed": "1", "committed": "1",
            "rolled_back": "0", **changes}


def test_decision_refuses_a_snapshot_for_another_installation(backups):
    with pytest.raises(ValueError, match="does not match this installation"):
        _decide(backups, True, inode=(9, 9))


def test_decision_refuses_a_helper_only_snapshot_without_a_helper_change(backups, monkeypatch):
    monkeypatch.setattr(gh, "parse_helper_recovery", lambda *args: ["0", "0", "0", ""])
    with pytest.raises(ValueError, match="no recorded helper change"):
        _decide(backups, True)


@pytest.mark.parametrize(("changes", "message"), [
    ({"role": "proxy"}, "journal does not match"),
    ({"rolled_back": "1"}, "conflicting terminal decisions"),
])
def test_decision_refuses_a_bad_journal(backups, monkeypatch, changes, message):
    monkeypatch.setattr(gh, "parse_recovery_journal", lambda *args: _state(*backups, **changes))
    with pytest.raises(ValueError, match=message):
        _decide(backups, False)


def test_decision_reads_the_journal_commit(backups, monkeypatch):
    monkeypatch.setattr(gh, "parse_recovery_journal", lambda *args: _state(*backups))
    assert _decide(backups, False) is True


def test_format_one_predecessor_must_pin_its_archive(monkeypatch, tmp_path):
    monkeypatch.setattr(gh, "parse_hook", lambda *args, **kwargs: {"TRUST_FORMAT": 1, "PINS": [],
                                                                    "CONFIG_SHA256": "c"})
    with pytest.raises(ValueError, match="previous helper selector changed"):
        gh.verify_predecessor(0, tmp_path, tmp_path / "script", OWNER, b"",
                              {"archive_format": 1, "archive_sha256": "a", "config_sha256": "c"}, {}, read)


def test_released_predecessor_needs_its_recorded_files(tmp_path):
    with pytest.raises(ValueError, match="missing released helper predecessor verification"):
        gh.verify_predecessor(0, tmp_path, tmp_path / "script", OWNER, b"", {"archive_format": 0}, None, read)
