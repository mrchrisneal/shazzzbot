from __future__ import annotations

import hashlib
import os
import secrets

from . import files, footprint, hooktrust


def stage(home: int, archive: bytes, config: bytes, archive_sha256: str, *, archive_format: int,
          bundle: tuple[bytes, bytes] | None = None) -> dict:
    hooktrust.trust_archive(archive, [archive_sha256], expected_format=archive_format)
    if not 1 <= len(config) <= footprint.MAX_BYTES:
        raise ValueError("invalid helper generation config size")
    identifier = secrets.token_hex(16)
    descriptor = {"id": identifier, "archive_format": archive_format, "archive_sha256": archive_sha256,
                  "config_sha256": hashlib.sha256(config).hexdigest()}
    with hooktrust.generation_dir(home, hooktrust.GENERATION_ROOT, create=True) as root:
        with hooktrust.generation_dir(root, identifier, create=True) as folder:
            path = footprint.fd_path(folder)
            files.write_private(path / "helper.pyz", archive, 0o700)
            files.write_private(path / "config.json", config)
            if bundle is not None:
                entry, manifest = bundle
                files.write_private(path / "shazzzbot-helper-unraid.py", entry)
                files.write_private(path / "helper-unraid.json", manifest)
            os.fsync(folder)
        os.fsync(root)
    os.fsync(home)
    return descriptor


def select(home: int, descriptor: dict) -> tuple[bytes, bytes]:
    return hooktrust.read_generation(home, descriptor, footprint.read_at)
