"""Atomic XML persistence shared by the CRM and legacy memory commands."""

import os
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
import stat
import tempfile
from time import monotonic, sleep
import xml.etree.ElementTree as ET

from app_config import validate_production_memory

try:
    import fcntl
except ImportError:
    fcntl = None


LOCK_SUFFIX = '.crm-lock'
LOCK_TIMEOUT_SECONDS = 5.0


class ReplacementDurabilityError(OSError):
    """Replacement succeeded but directory durability could not be verified."""


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def memory_write_transaction(path: Path, *, create_parent=False):
    """Lock an already validated, canonical CRM path until the writer finishes."""
    if fcntl is None or not all(hasattr(os, flag) for flag in ('O_NOFOLLOW', 'O_DIRECTORY')):
        raise RuntimeError('CRM storage locking requires POSIX file locking')

    directory_fd = lock_fd = None
    try:
        try:
            if path.resolve() != path or path.name.endswith(LOCK_SUFFIX):
                raise RuntimeError('CRM storage requires a canonical path outside the lock namespace')
            if create_parent:
                path.parent.mkdir(parents=True, exist_ok=True)
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            lock_name = path.name + LOCK_SUFFIX
            lock_fd = os.open(lock_name, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                              0o600, dir_fd=directory_fd)
            lock = os.fstat(lock_fd)
            if (not stat.S_ISREG(lock.st_mode) or lock.st_uid != os.geteuid()
                    or lock.st_nlink != 1 or lock.st_size or lock.st_mode & 0o077):
                raise RuntimeError('CRM storage lock file is unsafe')

            deadline = monotonic() + LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise TimeoutError('Timed out acquiring the CRM storage lock') from None
                    sleep(min(0.05, remaining))
                    if monotonic() >= deadline:
                        raise TimeoutError('Timed out acquiring the CRM storage lock') from None

            current = os.stat(lock_name, dir_fd=directory_fd, follow_symlinks=False)
            if (not os.path.samestat(lock, current) or current.st_nlink != 1
                    or not os.path.samestat(os.fstat(directory_fd), path.parent.stat())
                    or path.resolve() != path):
                raise RuntimeError('CRM storage path changed while acquiring the lock')
            try:
                target = path.lstat()
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISREG(target.st_mode) or target.st_nlink != 1:
                    raise RuntimeError('CRM storage target must be a regular file with one link')
        except TimeoutError:
            raise
        except OSError:
            raise RuntimeError('Could not acquire the CRM storage lock') from None
        yield
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        if directory_fd is not None:
            os.close(directory_fd)


def create_memory_file(path: Path) -> bool:
    """Initialize an absent store while the caller holds its write lock."""
    root = ET.Element('memory')
    for section in ('properties', 'towns', 'clients'):
        ET.SubElement(root, section)
    ET.indent(root, space='    ')
    return write_memory(path, ET.tostring(root, encoding='utf-8', xml_declaration=True) + b'\n',
                        create=True)


def write_memory(path: Path, content: bytes, *, production=False, create=False, durable=False,
                 before_replace: Callable[[], None] | None = None) -> bool:
    """Atomically persist XML under the caller's lock, with an optional replacement guard."""
    with tempfile.NamedTemporaryFile('wb', delete=False, dir=path.parent) as output:
        temporary = Path(output.name)
        try:
            output.write(content)
            if durable:
                output.flush()
                os.fsync(output.fileno())
            output.close()
            if production:
                validate_production_memory(path)
            if create:
                try:
                    os.link(temporary, path)
                except FileExistsError:
                    return False
            else:
                if before_replace is not None:
                    before_replace()
                os.replace(temporary, path)
            if durable:
                try:
                    sync_directory(path.parent)
                except OSError:
                    raise ReplacementDurabilityError('Could not sync replacement directory') from None
            return True
        finally:
            temporary.unlink(missing_ok=True)
