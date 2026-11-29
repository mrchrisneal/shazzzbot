import asyncio

import pytest

from shazzzbot import upgradegate

GENERATION = "data.20261126-000000.0123456789ab"


def proof(folder, name, value=GENERATION):
    path = folder / name
    path.write_text(value + "\n")
    path.chmod(0o444)


@pytest.mark.parametrize("marker", ["present", "missing", "unreadable"])
def test_only_the_required_proof_gates_restart(tmp_path, caplog, marker):
    tmp_path.chmod(0o711)
    if marker == "present":
        proof(tmp_path, "admitted")
    if marker == "unreadable":
        (tmp_path / "admitted").symlink_to("committed")
    gate = upgradegate.Gate(GENERATION, tmp_path)
    assert not gate.committed()
    proof(tmp_path, "committed")
    assert gate.committed() and gate.committed()
    assert caplog.text.count("admission marker is unavailable") == (marker != "present")


@pytest.mark.parametrize("bad", ["mode", "contents", "link"])
def test_trial_refuses_a_wrong_commit_proof(tmp_path, bad):
    tmp_path.chmod(0o711)
    proof(tmp_path, "committed", "another" if bad == "contents" else GENERATION)
    path = tmp_path / "committed"
    if bad == "mode":
        path.chmod(0o644)
    if bad == "link":
        path.rename(tmp_path / "actual")
        path.symlink_to("actual")
    assert not upgradegate.Gate(GENERATION, tmp_path).committed()


@pytest.mark.parametrize("marker", ["present", "missing", "unreadable"])
def test_trial_waits_with_a_heartbeat_until_proof_is_committed(tmp_path, caplog, marker):
    tmp_path.chmod(0o711)
    gate = upgradegate.Gate(GENERATION, tmp_path)

    async def exercise():
        beat = asyncio.Event()

        def heartbeat():
            beat.set()
            return True

        waiter = asyncio.create_task(gate.wait(heartbeat))
        try:
            await asyncio.wait_for(beat.wait(), 2)
            if marker == "present":
                proof(tmp_path, "admitted")
            elif marker == "unreadable":
                (tmp_path / "admitted").symlink_to("committed")
            assert not gate.committed() and not waiter.done()
            proof(tmp_path, "committed")
            await asyncio.wait_for(waiter, 3)
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)

    asyncio.run(exercise())
    assert caplog.text.count("admission marker is unavailable") == (marker != "present")


def test_activation_failure_requests_shutdown_once_and_close_skips_its_own_task(caplog):
    class ActivationError(Exception):
        pass

    failures = []

    async def activate():
        raise ActivationError("private detail")

    async def exercise():
        gate = upgradegate.Gate()

        async def failed(error):
            failures.append(type(error).__name__)
            await gate.close()

        gate.start(activate, failed)
        task = gate.task
        assert task is not None
        await asyncio.wait_for(task, 3)
        assert gate.task is None

    asyncio.run(exercise())
    assert failures == ["ActivationError"]
    assert "private detail" not in caplog.text


def test_activation_cancellation_does_not_request_shutdown():
    failures = []

    async def activate():
        await asyncio.sleep(60)

    async def failed(error):
        failures.append(error)

    async def exercise():
        gate = upgradegate.Gate()
        gate.start(activate, failed)
        await asyncio.sleep(0)
        await gate.close()
        assert gate.task is None

    asyncio.run(exercise())
    assert failures == []


@pytest.mark.parametrize("name", ["trial", "data.invalid"])
def test_generation_name_is_validated_on_startup(monkeypatch, name):
    monkeypatch.setenv(upgradegate.ENV, name)
    with pytest.raises(ValueError, match=r"^invalid data generation setting$"):
        upgradegate.from_environment()


def test_missing_proof_root_cannot_admit_a_candidate(tmp_path):
    root = tmp_path / "absent"
    gate = upgradegate.Gate(GENERATION, root)
    assert not gate.committed() and not root.exists()


def test_wait_retries_a_heartbeat_that_could_not_be_published(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    tmp_path.chmod(0o711)
    gate = upgradegate.Gate(GENERATION, tmp_path)
    attempts = []
    sleep = AsyncMock(side_effect=[None, None, AssertionError("heartbeat retry exceeded two sleeps")])
    monkeypatch.setattr(upgradegate.asyncio, "sleep", sleep)

    def heartbeat():
        attempts.append("beat")
        if len(attempts) == 1:
            return False
        proof(tmp_path, "committed")
        return True

    asyncio.run(asyncio.wait_for(gate.wait(heartbeat), 3))
    assert attempts == ["beat", "beat"] and gate.committed()
    assert [call.args for call in sleep.await_args_list] == [(1,), (1,)]


def test_start_does_not_replace_an_existing_activation_task():
    from unittest.mock import AsyncMock

    async def check():
        gate = upgradegate.Gate()
        activate, duplicate, failed = AsyncMock(), AsyncMock(), AsyncMock()
        gate.start(activate, failed)
        first = gate.task
        assert first is not None
        gate.start(duplicate, failed)
        assert gate.task is first
        await first
        activate.assert_awaited_once()
        duplicate.assert_not_awaited()
        failed.assert_not_awaited()
        await gate.close()

    asyncio.run(check())


def test_capability_prints_the_installer_protocol(capsys):
    upgradegate.capability()
    assert capsys.readouterr().out == "data-generation-v1\n"
