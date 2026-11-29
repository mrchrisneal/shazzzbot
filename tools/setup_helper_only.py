from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import secrets
import zipfile
from pathlib import Path
from typing import Any

from shazzzbot.helper import footprint, formats, generations, hooktrust
from shazzzbot.helper.constants import VERSION, version_number
from tools.setup_files import helper_home, read_safe, write_safe
from tools.setup_helper_legacy import baseline as released_baseline
from tools.setup_schedule import active

LOG = logging.getLogger(__name__)
RELEASE_PROOF = "verified-release.json"
BUNDLE_INPUTS = ("helper.pyz", *footprint.BUNDLE_FILES, RELEASE_PROOF)


def preflight(home: Path) -> dict[str, Any]:
    try:
        with helper_home(home) as fd:
            info = os.fstat(fd)
            try:
                identity = footprint.identity(fd)
            except FileNotFoundError:
                if os.listdir(fd):
                    raise ValueError("helper directory contains unidentified files") from None
                identity = None
            digest = hashlib.sha256()
            for name in (*footprint.CORE_FILES, ".identity.json", "helper.pyz.prev"):
                try:
                    data = footprint.read_at(fd, name)
                except FileNotFoundError:
                    continue
                digest.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
            return {"install_id": identity["install_id"] if identity else secrets.token_hex(16),
                    "inode": [info.st_dev, info.st_ino], "fingerprint": digest.hexdigest(),
                    "fresh": identity is None}
    except FileNotFoundError:
        return {"install_id": secrets.token_hex(16), "inode": None, "fingerprint": "missing", "fresh": True}


def installed_trust(home: Path, fd: int, body: bytes, *, hook: Path | None = None) -> dict:
    hook = footprint.HOOK if hook is None else hook
    value = footprint.identity(fd)
    if value["hook"] != str(hook) or hashlib.sha256(body).hexdigest() != value["hook_sha256"]:
        raise ValueError("helper hook does not match its identity")
    if hooktrust.declares_format(body):
        return hooktrust.parse_hook(body, str(home), str(hook), install_id=value["install_id"])
    old = released_baseline(home, hook, value["install_id"])
    if old.hook != body:
        raise ValueError("released helper hook changed during validation")
    return {"TRUST_FORMAT": 0, "VERSION": old.version, "PINS": [hashlib.sha256(old.archive).hexdigest()],
            "CONFIG_SHA256": hashlib.sha256(old.config).hexdigest()}


def config_pin(trust: dict) -> str:
    return trust["ACTIVE"]["config_sha256"] if trust["TRUST_FORMAT"] == 2 else trust["CONFIG_SHA256"]


def verified_config(fd: int, trust: dict, live: bytes | None) -> bytes:
    if trust["TRUST_FORMAT"] == 2:
        try:
            _, config = generations.select(fd, trust["ACTIVE"])
        except (OSError, ValueError) as error:
            LOG.debug("Active generation failed archive or config verification (%s)", type(error).__name__)
            raise
        LOG.debug("Selected the active generation config because it matches the flash selector")
        return config
    if trust["TRUST_FORMAT"] == 0:
        if live is None or hashlib.sha256(live).hexdigest() != config_pin(trust):
            raise ValueError("released helper config changed during verification")
        LOG.debug("Selected config.json from the verified released helper installation")
        return live
    return hooktrust.pinned_config(fd, config_pin(trust), live, footprint.read_at)


def approval_baseline(fd: int, trust: dict, live: bytes | None) -> bytes | None:
    try:
        return verified_config(fd, trust, live)
    except hooktrust.NoPinnedConfig:
        if live is None:
            raise
        LOG.debug("Retained config.json as a draft for interactive approval")
        return None


def current(home: Path, stage: Path, *, unattended: bool = False) -> bool:
    with helper_home(home) as fd:
        try:
            body = read_safe(footprint.HOOK)
            trust = installed_trust(home, fd, body)
            live = hooktrust.read_live_config(fd, footprint.read_at)
            if trust["TRUST_FORMAT"] == 2:
                archive, config = generations.select(fd, trust["ACTIVE"])
                entry = hooktrust.read_generation_entry(fd, trust, footprint.read_at)
                with hooktrust.generation_dir(fd, hooktrust.GENERATION_ROOT) as root, \
                        hooktrust.generation_dir(root, trust["ACTIVE"]["id"]) as folder:
                    manifest = footprint.read_at(folder, footprint.BUNDLE_FILES[1], 65536)
                footprint.read_at(fd, "api.key", 4096)
                return (not trust["PENDING"]
                        and not hooktrust.generation_pending(fd, selector=trust.get(hooktrust.RECOVERY_FIELD))
                        and archive == read_safe(stage / "helper.pyz", private=True)
                        and entry == read_safe(stage / footprint.BUNDLE_FILES[0], private=True)
                        and manifest == read_safe(stage / footprint.BUNDLE_FILES[1], private=True)
                        and (config == live or (unattended and live is not None
                                                and _signed_bundle(_bundle_inputs(stage)))))
            if trust["TRUST_FORMAT"] == 0:
                return False
            policy = formats.load(json.loads(footprint.read_at(fd, "policy.json", 65536)), "helper policy", 1)
            hooktrust.trust_archive(footprint.read_at(fd, "helper.pyz"), trust["PINS"])
            if policy.get("sha256") != trust["PINS"][0] \
                    or policy.get("previous_sha256") not in [None, *trust["PINS"]]:
                raise ValueError("helper policy no longer matches flash")
            if policy.get("artifact") != str(home / "helper.pyz") or policy.get("config") != str(home / "config.json"):
                raise ValueError("helper installation policy leaves its private home")
            footprint.read_at(fd, "api.key")
            if approval_baseline(fd, trust, live) != live:
                return False
            for name in ("helper.pyz", *footprint.BUNDLE_FILES):
                if footprint.read_at(fd, name) != read_safe(stage / name, private=True):
                    return False
            identity = footprint.identity(fd)
            if not identity["active"] or not active(Path(identity["hook"]).parent):
                return False
            footprint.read_hook_trust(identity, home)
            return True
        except FileNotFoundError:
            return False


def require_profile(home: Path, expected: str, *, stage: Path | None = None, pinned: bool = False) -> None:
    if expected not in {"full", "api"}:
        raise ValueError("invalid required helper profile")
    if stage is not None:
        if captured(stage)["candidate"] is None:
            return
        try:
            raw = approved(home, stage)
        except FileNotFoundError:
            raise ValueError("staged helper configuration is missing") from None
    else:
        expected_inode = json.loads(os.environ.get("SHAZZZBOT_HELPER_INODE", "null"))
        with helper_home(home, expected_inode) as fd:
            try:
                hook = read_safe(footprint.HOOK)
            except FileNotFoundError:
                identity = footprint.identity(fd)
                if pinned or identity["active"] or identity["hook_sha256"] or hooktrust.read_live_config(
                        fd, footprint.read_at) is not None:
                    raise ValueError("installed helper hook is missing") from None
                return
            trust = installed_trust(home, fd, hook)
            raw = verified_config(fd, trust, hooktrust.read_live_config(fd, footprint.read_at))
    value = formats.load(json.loads(raw), "helper config", 1)
    if value.get("profile", "full") != expected:
        raise ValueError("installed helper profile differs from the required profile")


class HelperDowngrade(ValueError):
    pass


def release_version(home: Path, selected: str, explicit: str) -> None:
    chosen = version_number(selected)
    if selected != "v" + ".".join(map(str, chosen)):
        raise ValueError("invalid helper release version")
    if explicit and explicit != selected:
        raise ValueError("explicit helper release differs from the selected release")
    try:
        with helper_home(home) as fd:
            try:
                body = read_safe(footprint.HOOK)
            except FileNotFoundError:
                if {"helper.pyz", "helper.pyz.prev", hooktrust.GENERATION_ROOT}.intersection(os.listdir(fd)):
                    raise
                return
            trust = installed_trust(home, fd, body)
            data = installed_archive(fd, trust)
    except FileNotFoundError:
        if not home.exists():
            return
        raise
    with zipfile.ZipFile(io.BytesIO(data)) as archive, archive.open("VERSION") as stream:
        raw = stream.read(33)
    installed = raw.decode("ascii").strip()
    if len(raw) > 32 or installed != ".".join(map(str, version_number(installed))):
        raise ValueError("invalid installed helper version")
    if not explicit and chosen < version_number(installed):
        raise HelperDowngrade("selected helper release is older than installed")


def installed_archive(fd: int, trust: dict) -> bytes:
    version = trust["TRUST_FORMAT"]
    if version == 2:
        return generations.select(fd, trust["ACTIVE"])[0]
    for name in ("helper.pyz", "helper.pyz.prev"):
        try:
            raw = footprint.read_at(fd, name)
            hooktrust.trust_archive(raw, trust["PINS"], expected_format=version)
        except (FileNotFoundError, ValueError):
            continue
        return raw
    raise ValueError("no flash-pinned installed helper version is available")


def installed_format(home: Path, hook: Path) -> str:
    if preflight(home)["fresh"]:
        return "none"
    with helper_home(home) as fd:
        try:
            body = footprint.read_hook(hook)
        except FileNotFoundError:
            identity = footprint.identity(fd)
            if identity["active"] or identity["hook_sha256"]:
                raise
            return "none"
        version = installed_trust(home, fd, body, hook=hook)["TRUST_FORMAT"]
    LOG.debug("installed helper trust format %s", version)
    return str(version)


def installed(home: Path) -> bool:
    home = footprint.resolve_home(home)
    if preflight(home)["fresh"]:
        try:
            footprint.read_hook(footprint.HOOK)
        except FileNotFoundError:
            return False
        raise ValueError("startup hook has no verified helper home")
    with helper_home(home) as fd:
        identity = footprint.identity(fd)
        try:
            body = footprint.read_hook(footprint.HOOK)
        except FileNotFoundError:
            if identity["active"] or identity["hook_sha256"]:
                raise
            return False
        trust = installed_trust(home, fd, body)
        if trust["TRUST_FORMAT"] == 2:
            if trust["PENDING"] or hooktrust.generation_pending(fd, selector=trust.get(hooktrust.RECOVERY_FIELD)):
                raise ValueError("helper generation needs recovery")
            hooktrust.read_generation_entry(fd, trust, footprint.read_at)
        installed_archive(fd, trust)
        return True


def _display(value: Any, changed: list[str], path: str = "") -> Any:
    if path == ".scripts":
        changed.append(path)
        return "[redacted change]"
    if isinstance(value, dict):
        return {key: _display(item, changed, path + "." + key) for key, item in value.items()}
    if isinstance(value, list):
        return [_display(item, changed, path) for item in value]
    if isinstance(value, str) and "://" in value and any(char in value for char in "@?#"):
        changed.append(path)
        return "[redacted change]"
    return value


def _show(raw: bytes, baseline: bytes | None) -> None:
    candidate = json.loads(raw)
    previous = json.loads(baseline) if baseline is not None else {}
    if not isinstance(candidate, dict) or not isinstance(previous, dict):
        raise TypeError("helper config must be an object")
    hidden: list[str] = []
    if baseline is None:
        print("WARNING: no verified config baseline; complete candidate follows")
        print(json.dumps(_display(candidate, hidden), ensure_ascii=True, indent=2))
    else:
        print("--- pinned\n+++ candidate")
        for key in dict.fromkeys([*previous, *candidate]):
            if key in previous and key in candidate and previous[key] == candidate[key]:
                continue
            for marker, values in (("-", previous), ("+", candidate)):
                if key in values:
                    safe = {key: _display(values[key], hidden, "." + key)}
                    print(marker + " " + json.dumps(safe, ensure_ascii=True))
    if hidden:
        fields = json.dumps(list(dict.fromkeys(hidden)), ensure_ascii=True)
        print("WARNING: redacted fields may have changed: " + fields)
    print("Candidate SHA-256: " + hashlib.sha256(raw).hexdigest())


def _bundle_inputs(stage: Path) -> dict[str, bytes]:
    files = {}
    for name in BUNDLE_INPUTS:
        try:
            files[name] = read_safe(stage / name, private=True)
        except FileNotFoundError:
            continue
    return files


def _bundle_pins(files: dict[str, bytes]) -> dict[str, str]:
    return {name: hashlib.sha256(raw).hexdigest() for name, raw in files.items()}


def _signed_bundle(files: dict[str, bytes]) -> bool:
    if RELEASE_PROOF not in files:
        return False
    from tools.setup_artifacts import platform_document, release_bytes

    raw = files[RELEASE_PROOF]
    release = release_bytes(raw, json.loads(raw)["version"])
    entry_name, manifest_name = footprint.BUNDLE_FILES
    manifest = files[manifest_name]
    pins = _bundle_pins(files)
    if pins[manifest_name] != release["platforms"]["unraid"]:
        raise ValueError("helper platform manifest changed after release verification")
    value = platform_document(manifest, "unraid")
    if (value["version"], value["revision"]) != (release["version"], release["revision"]) \
            or release["helper_sha256"] != pins["helper.pyz"]:
        raise ValueError("helper bundle changed after release verification")
    for name in ("helper.pyz", entry_name):
        if value["files"][name] != {"sha256": pins[name], "size": len(files[name])}:
            raise ValueError("helper bundle file changed after release verification")
    return True


def _known_policy(data: bytes, *, current_version: bool = False) -> bool:
    source = Path(footprint.__file__).resolve().parent
    expected = {"helper/" + path.relative_to(source).as_posix(): path for path in source.rglob("*.py")}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
            if not current_version and "helper/config_migrate.py" not in names:
                expected.pop("helper/config_migrate.py", None)
            if set(names) != set(expected) | {"VERSION", "TRUST_FORMAT", "__main__.py"} \
                    or len(names) != len(set(names)):
                return False
            main = b"from helper.cli import main\n\nmain()\n"
            markers = {"__main__.py": main}
            if current_version:
                markers.update(VERSION=(VERSION + "\n").encode(), TRUST_FORMAT=b"2\n")
            for name, marker in markers.items():
                with archive.open(name) as stream:
                    if stream.read(len(marker) + 1) != marker:
                        return False
            for name, path in expected.items():
                content = path.read_bytes()
                with archive.open(name) as stream:
                    if stream.read(len(content) + 1) != content:
                        return False
    except (KeyError, ValueError, zipfile.BadZipFile):
        return False
    return True


def _migrated_candidate(home: Path, fd: int, trust: dict, baseline: bytes,
                        archive: bytes) -> tuple[bytes, bool]:
    from shazzzbot.helper import config_migrate

    legacy = trust["TRUST_FORMAT"] == 0
    if not _known_policy(archive, current_version=True):
        LOG.debug("Helper re-pin requires approval: candidate policy is not the audited policy")
        return baseline, False
    if trust["TRUST_FORMAT"] == 2:
        LOG.debug("Helper upgrade keeps the verified generation config unchanged")
        return baseline, True
    if (legacy and trust["VERSION"] != "v1.0.0") or (not legacy and not _known_policy(installed_archive(fd, trust))):
        LOG.debug("Helper re-pin requires approval: previous policy is not the audited policy")
        return baseline, False
    try:
        proposed = config_migrate.migrate(baseline, legacy=legacy)
        unchanged = (config_migrate.authority(home, baseline, legacy=legacy)
                     == config_migrate.authority(home, proposed, legacy=False))
    except (ValueError, TypeError, RecursionError):
        LOG.debug("Helper re-pin requires approval: could not compare effective authority")
        return baseline, False
    LOG.debug("Helper migration %s", "keeps effective authority" if unchanged else "changes effective authority")
    return proposed, unchanged


def capture(home: Path, stage: Path, *, unattended: bool = False) -> bool:
    files = _bundle_inputs(stage)
    signed = _signed_bundle(files)
    with helper_home(home) as fd:
        item = os.fstat(fd)
        identity = footprint.identity(fd)
        raw = hooktrust.read_live_config(fd, footprint.read_at)
        try:
            body = read_safe(footprint.HOOK)
        except FileNotFoundError:
            if identity["active"] or identity["hook_sha256"]:
                raise
            if raw is not None:
                raise ValueError("helper config has no verified startup hook") from None
            body = None
        baseline = None
        if body is not None:
            trust = installed_trust(home, fd, body)
            baseline = approval_baseline(fd, trust, raw)
        candidate = raw if raw is not None else baseline
        changed = raw is not None and raw != baseline
        automatic = False
        if body is not None and signed and baseline is not None and (unattended or not changed):
            candidate, automatic = _migrated_candidate(home, fd, trust, baseline, files["helper.pyz"])
            if changed and unattended:
                LOG.debug("Leaving the live helper config draft inactive during unattended upgrade")
            changed = not automatic
            if changed:
                print("Helper authority could not be verified as unchanged. "
                      "Review the selected release before approval.")
        elif changed:
            LOG.debug("Helper re-pin requires exact-digest approval of a draft")
        elif not signed:
            LOG.debug("No verified release proof; leaving the helper config pin unchanged")
        record = {"home": str(home), "inode": [item.st_dev, item.st_ino], "identity": identity,
                  "hook": hashlib.sha256(body).hexdigest() if body is not None else None,
                  "config": hashlib.sha256(raw).hexdigest() if raw is not None else None,
                  "baseline": hashlib.sha256(baseline).hexdigest() if baseline is not None else None,
                  "candidate": hashlib.sha256(candidate).hexdigest() if candidate is not None else None,
                  "changed": changed, "automatic": automatic, "bundle": _bundle_pins(files)}
    if baseline is not None:
        write_safe(stage / "config.previous.json", baseline)
    if changed and candidate is not None:
        try:
            _show(candidate, baseline)
        except (ValueError, TypeError, RecursionError):
            LOG.debug("config.json failed JSON validation for re-pin approval")
            raise ValueError("unapproved helper config is invalid; the verified baseline is unchanged") from None
    if candidate is not None:
        write_safe(stage / "config.approved.json", candidate)
    write_safe(stage / "config.capture.json", json.dumps(formats.dump(record, 1)).encode())
    return changed


def captured(stage: Path) -> dict:
    return formats.load(json.loads(read_safe(stage / "config.capture.json", private=True)), "config capture", 1)


def approved(home: Path, stage: Path) -> bytes:
    record = captured(stage)
    if record["home"] != str(home):
        raise ValueError("helper config capture belongs to another home")
    if record["candidate"] is not None:
        raw = read_safe(stage / "config.approved.json", private=True)
        if hashlib.sha256(raw).hexdigest() != record["candidate"]:
            raise ValueError("approved helper config changed")
        return raw
    with helper_home(home, record["inode"]) as fd:
        if footprint.identity(fd)["install_id"] != record["identity"]["install_id"]:
            raise ValueError("helper installation identity changed")
        return footprint.read_at(fd, "config.json")


def _captured_bundle(stage: Path, record: dict) -> dict[str, bytes]:
    files = _bundle_inputs(stage)
    if _bundle_pins(files) != record["bundle"]:
        raise ValueError("staged helper bundle changed during approval")
    return files


def approved_bundle(stage: Path) -> tuple[bytes, bytes, bytes]:
    files = _captured_bundle(stage, captured(stage))
    return files["helper.pyz"], files[footprint.BUNDLE_FILES[0]], files[footprint.BUNDLE_FILES[1]]


def revalidate(home: Path, stage: Path, confirmation: str | None = None) -> None:
    record = captured(stage)
    if record["home"] != str(home):
        raise ValueError("helper config capture belongs to another home")
    if confirmation is not None and confirmation != record["candidate"]:
        raise ValueError("displayed helper config digest changed during approval")
    files = _captured_bundle(stage, record)
    with helper_home(home, record["inode"]) as fd:
        if footprint.identity(fd) != record["identity"]:
            raise ValueError("helper identity changed during config approval")
        try:
            body = read_safe(footprint.HOOK)
        except FileNotFoundError:
            body = None
        if (hashlib.sha256(body).hexdigest() if body is not None else None) != record["hook"]:
            raise ValueError("helper hook changed during config approval")
        if body is not None:
            live = hooktrust.read_live_config(fd, footprint.read_at)
            if (hashlib.sha256(live).hexdigest() if live is not None else None) != record["config"]:
                raise ValueError("helper config changed during approval")
            trust = installed_trust(home, fd, body)
            baseline = approval_baseline(fd, trust, live)
            digest = hashlib.sha256(baseline).hexdigest() if baseline is not None else None
            if digest != record["baseline"] or (baseline is not None and baseline != read_safe(
                    stage / "config.previous.json", private=True)):
                raise ValueError("helper config baseline changed during approval")
            candidate = approved(home, stage)
            if record["automatic"]:
                if baseline is None or not _signed_bundle(files):
                    raise ValueError("automatic helper approval lost its release or baseline")
                migrated, unchanged = _migrated_candidate(home, fd, trust, baseline, files["helper.pyz"])
                if not unchanged or migrated != candidate:
                    raise ValueError("automatic helper approval no longer matches the signed migration")
                LOG.debug("Revalidated automatic helper approval against release, baseline and candidate digests")


def backup_config(home: Path, stage: Path, folder: Path) -> None:
    from tools import setup_transaction as transaction
    from tools.setup_files import write_at

    record = captured(stage)
    if not record["changed"]:
        return
    try:
        previous = read_safe(stage / "config.previous.json", private=True)
    except FileNotFoundError:
        return
    revalidate(home, stage)
    with helper_home(home, record["inode"]) as fd:
        trust = installed_trust(home, fd, read_safe(footprint.HOOK))
        if trust["TRUST_FORMAT"] == 2:
            return
        if hashlib.sha256(previous).hexdigest() != config_pin(trust):
            raise ValueError("helper config baseline changed")
    transaction.watch(folder, "helper", "config.json")
    state = transaction.manifest(folder)
    if state["helper"] != str(home) or state["helper_inode"] != record["inode"]:
        raise ValueError("helper config backup belongs to another home")
    with transaction.lease(state, True) as fd:
        write_at(transaction.require_home(fd), "backups/" + folder.name + "/helper/config.json", previous)
    state["files"]["helper/config.json"]["before"]["sha256"] = hashlib.sha256(previous).hexdigest()
    transaction.save(folder, state)


def publish_hook(home: Path, stage: Path, folder: Path, data: bytes) -> None:
    from tools import setup_transaction as transaction

    record = captured(stage)
    if record["home"] != str(home):
        raise ValueError("helper hook capture belongs to another home")
    with helper_home(home, record["inode"]) as fd:
        if footprint.identity(fd)["install_id"] != record["identity"]["install_id"]:
            raise ValueError("helper installation identity changed")
    trust = hooktrust.parse_hook(data, str(home), str(footprint.HOOK))
    if trust["CONFIG_SHA256"] != hashlib.sha256(approved(home, stage)).hexdigest():
        raise ValueError("helper hook no longer matches its approved config")
    state = transaction.manifest(folder)
    if state["helper"] != str(home) or state["helper_inode"] != record["inode"] \
            or state["hook"] != str(footprint.HOOK.parent):
        raise ValueError("helper hook transaction belongs to another installation")
    transaction.replace(folder, "hook", "script", data, expected_hook=record["hook"])


def main(argv: list[str]) -> None:
    action, home, *rest = argv
    if os.environ.get("SHAZZZBOT_SETUP_DEBUG") == "1":
        logging.basicConfig(level=logging.DEBUG, format="%(levelname)s: %(message)s")
    if action == "preflight":
        print(json.dumps(preflight(Path(home))))
    elif action == "update-lock":
        from shazzzbot.helper import files

        directory = footprint.WORK / "socket"
        if Path(home) != directory:
            raise ValueError("helper update lock leaves its work directory")
        try:
            with files.trusted_open(directory, directory=True):
                pass
        except FileNotFoundError:
            footprint.ensure_socket()
        lock = hooktrust.update_lock(str(directory), os.environ.get("SHAZZZBOT_HELPER_UPDATE_LOCK_FD"))
        os.close(lock)
    elif action == "current":
        if rest[1:] not in ([], ["baseline-only"]):
            raise ValueError("invalid helper current check mode")
        print(int(current(Path(home), Path(rest[0]), unattended=rest[1:] == ["baseline-only"])))
    elif action == "installed":
        print(int(installed(Path(home))))
    elif action == "installed-trust-format":
        print(installed_format(Path(home), Path(rest[0])))
    elif action.startswith("generation-"):
        from tools import setup_helper_generation as gen

        logging.basicConfig(level=logging.DEBUG if os.environ.get("SHAZZZBOT_SETUP_DEBUG") == "1" else logging.INFO,
                            format="%(levelname)s: %(message)s")
        if action == "generation-format":
            print(gen.candidate_format(Path(home)))
        elif action == "generation-timeout":
            from tools import setup_helper

            running, start = rest
            print(setup_helper.cutover_timeout(Path(home), was_running=running == "1", start_now=start == "1"))
        elif action == "generation-install":
            hook, snapshot, app, stage, owner, only, running, schedule, start = rest
            gen.install(Path(home), Path(hook), Path(snapshot), Path(app) if app else None, Path(stage), owner,
                        helper_only=only == "1", was_running=running == "1", enable=schedule == "1",
                        start_now=start == "1")
        elif action == "generation-recovery-process":
            snapshot, app, operation = rest
            gen.recovery_process(Path(home), Path(snapshot), Path(app) if app else None, operation)
        elif action == "generation-finish":
            try:
                gen.finish(Path(home), Path(rest[0]))
            except (OSError, ValueError, TypeError, KeyError, RecursionError) as error:
                raise SystemExit(f"Cannot verify the committed helper handoff ({type(error).__name__}).") from None
        elif action == "generation-rollback":
            gen.clear_rollback(Path(home), Path(rest[0]))
        elif action == "generation-uninstall":
            print("\n".join(gen.prune(Path(home), uninstall=True)))
        elif action == "generation-retain":
            gen.prune(Path(home))
        else:
            raise ValueError("unknown helper generation inspection")
    elif action == "profile":
        expected, *inspection = rest
        try:
            require_profile(Path(home), expected, stage=Path(inspection[0]) if inspection and inspection[0] != "pinned"
                            else None, pinned=inspection == ["pinned"])
        except (UnicodeError, RecursionError):
            raise SystemExit("invalid verified helper configuration") from None
        except (OSError, ValueError, TypeError) as error:
            raise SystemExit(str(error)) from None
    elif action == "release-version":
        try:
            release_version(Path(home), *rest)
        except HelperDowngrade:
            raise SystemExit(2) from None
        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
            raise SystemExit(1) from None
    elif action == "capture":
        try:
            if rest[1:] == ["baseline-only"]:
                capture(Path(home), Path(rest[0]), unattended=True)
            elif len(rest) == 1:
                capture(Path(home), Path(rest[0]))
            else:
                raise ValueError("invalid helper capture mode")
        except (OSError, ValueError, TypeError, KeyError, RecursionError) as error:
            raise SystemExit(f"Cannot verify the helper config capture ({type(error).__name__}).") from None
    elif action == "repin-needed":
        print(int(captured(Path(home))["changed"]))
    elif action == "candidate-digest":
        print(hooktrust.trust_digest(captured(Path(home))["candidate"]))
    elif action == "revalidate":
        revalidate(Path(home), Path(rest[0]), *rest[1:])
    elif action == "backup-config":
        backup_config(Path(home), *map(Path, rest))
    elif action == "approved-data":
        import sys

        sys.stdout.buffer.write(approved(Path(home), Path(rest[0])))
    elif action == "publish-hook":
        import sys

        publish_hook(Path(home), *map(Path, rest), sys.stdin.buffer.read(hooktrust.HOOK_LIMIT + 1))
    elif action == "managed":
        from tools.setup_files import host_identity, install_identity
        from tools.setup_helper_env import managed_env

        app = Path(home)
        machine = Path(os.environ.get("SHAZZZBOT_MACHINE_ID", "/etc/machine-id"))
        print(install_identity(host_identity(machine), app) if managed_env(app) else "")
    elif action == "env-needed":
        from tools.setup_helper_env import needs_sync

        print(int(needs_sync(Path(home), Path(rest[0]))))
    elif action == "stage-env":
        from tools.setup_helper_env import stage_env

        try:
            stage_env(Path(rest[0]), Path(home), attach=rest[1] == "attach")
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise SystemExit(str(error)) from None
    else:
        raise ValueError("unknown helper-only inspection")


if __name__ == "__main__":
    import sys

    main(sys.argv[1:])
