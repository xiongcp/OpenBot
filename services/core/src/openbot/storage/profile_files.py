"""Owner-only POSIX profile files; these guards do not isolate same-user hostile code."""

import os
import stat
from pathlib import Path


def open_private_file(path: Path, flags: int) -> int:
    if not all(hasattr(os, name) for name in ("O_NOFOLLOW", "O_NONBLOCK", "getuid")):
        raise PermissionError("PROFILE_PLATFORM_GUARDS_UNAVAILABLE")
    # Validate the actual descriptor before any caller truncates or writes the file.
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError:
        raise PermissionError("PROFILE_FILE_UNSAFE") from None
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or info.st_nlink != 1
    ):
        os.close(fd)
        raise PermissionError("PROFILE_FILE_UNSAFE")
    return fd


def write_private_file(path: Path, data: bytes) -> None:
    fd = open_private_file(path, os.O_WRONLY | os.O_CREAT)
    with os.fdopen(fd, "wb") as stream:
        stream.truncate(0)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def prepare_profile_directory(path: Path) -> Path:
    if not all(hasattr(os, name) for name in ("O_DIRECTORY", "O_NOFOLLOW", "getuid")):
        raise PermissionError("PROFILE_PLATFORM_GUARDS_UNAVAILABLE")
    # A writable, non-sticky ancestor would let another user replace the private root.
    parent = path.parent.resolve()
    path = parent / path.name
    for ancestor in reversed((parent, *parent.parents)):
        try:
            ancestor.mkdir(mode=0o700)
        except FileExistsError:
            pass
        except OSError:
            raise PermissionError("PROFILE_DIRECTORY_UNSAFE") from None
        try:
            info = ancestor.lstat()
        except FileNotFoundError:
            raise PermissionError("PROFILE_DIRECTORY_UNSAFE") from None
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid not in {0, os.getuid()}
            or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)
        ):
            raise PermissionError("PROFILE_DIRECTORY_UNSAFE")
    try:
        path.mkdir(exist_ok=True, mode=0o700)
    except OSError:
        raise PermissionError("PROFILE_DIRECTORY_UNSAFE") from None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise PermissionError("PROFILE_DIRECTORY_UNSAFE") from None
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("PROFILE_DIRECTORY_UNSAFE")
    finally:
        os.close(fd)
    for name in (
        "state.sqlite",
        "state.sqlite-wal",
        "state.sqlite-shm",
        "owner_cli.token",
        "daemon_session.json",
        "daemon.lock",
        "challenges.json",
        "challenges.tmp",
        "feishu_gateway.token",
    ):
        file = path / name
        try:
            file.lstat()
        except FileNotFoundError:
            continue
        os.close(open_private_file(file, os.O_RDONLY))
    return path.resolve()
