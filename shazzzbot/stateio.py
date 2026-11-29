"""Bounded private state reads and durable atomic replacements."""
import os
import secrets
import stat


class UncertainSave(OSError):
    """Replacement happened, but its durability could not be confirmed."""


def read(path: str, maximum: int) -> bytes | None:
    fd = parent = None
    try:
        directory, name = os.path.split(path)
        info = os.stat(directory or ".", follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("invalid directory")
        try:
            os.stat(path, follow_symlinks=False)
        except FileNotFoundError:
            return None
        parent = os.open(directory or ".", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > maximum or stat.S_IMODE(info.st_mode) != 0o600 \
                or info.st_uid != os.getuid():
            raise ValueError("untrusted file")
        with os.fdopen(fd, "rb") as stream:
            fd = None
            raw = stream.read(maximum + 1)
        if len(raw) > maximum:
            raise ValueError("oversized file")
        return raw
    finally:
        if fd is not None:
            os.close(fd)
        if parent is not None:
            os.close(parent)


def write(path: str, data: bytes, maximum: int, prefix: str) -> None:
    if len(data) > maximum:
        raise ValueError("oversized state")
    directory, name = os.path.split(path)
    parent = os.open(directory or ".", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temporary = prefix + secrets.token_hex(16)
    replaced = False
    fd = None
    try:
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        stream = os.fdopen(fd, "wb")
        fd = None
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
        replaced = True
        os.fsync(parent)
    except OSError as error:
        if replaced:
            raise UncertainSave("state save durability unknown") from error
        raise
    finally:
        try:
            if fd is not None:
                os.close(fd)
            if not replaced:
                os.unlink(temporary, dir_fd=parent)
        except FileNotFoundError:
            pass
        finally:
            try:
                os.close(parent)
            except OSError as error:
                if replaced:
                    raise UncertainSave("state save durability unknown") from error
                raise
