"""Owner-only files for the relay connector: the agent identity key and the device registry.

Both live in a ``relay`` directory inside the data directory the caller passes in (nothing here reads environment
variables or knows a default location). Rules, applied on every load:

- the directory belongs to the current user and is not writable by group or others (created as 0700);
- each file is a regular file (symlinks are refused), belongs to the current user and has no group/other
  permission bits (0600);
- writes go to a fresh 0600 temporary file in the same directory, are fsynced, then renamed over the target,
  so a crash leaves either the old or the new content, never a torn file.

Errors are :class:`StorageError` with a fixed, user-facing Chinese message plus the path; never file content.
"""

import errno
import os
import stat

RELAY_DIRECTORY = 'relay'


class StorageError(RuntimeError):
    """A relay data file is missing, unreadable, unsafe or malformed. ``path`` names the file."""

    def __init__(self, message, path):
        super().__init__('%s（%s）' % (message, path))
        self.path = str(path)


def relay_directory(data_dir):
    return os.path.join(os.fspath(data_dir), RELAY_DIRECTORY)


def ensure_private_directory(path, uid=None):
    """Create ``path`` as 0700 when missing; refuse one owned by someone else or writable by group/others."""
    uid = os.getuid() if uid is None else uid
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        info = os.lstat(path)
    except OSError:
        raise StorageError('无法创建中继数据目录', path) from None
    if not stat.S_ISDIR(info.st_mode):
        raise StorageError('中继数据目录不是目录', path)
    if info.st_uid != uid:
        raise StorageError('中继数据目录不属于当前用户，已拒绝使用', path)
    if info.st_mode & 0o022:
        raise StorageError('中继数据目录可被其他用户写入，已拒绝使用；请执行 chmod 700', path)
    return path


def read_private_file(path, uid=None, limit=1 << 20):
    """Read an owner-only file. Returns None when it does not exist; raises StorageError when it is unsafe."""
    uid = os.getuid() if uid is None else uid
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise StorageError('中继数据文件是符号链接，已拒绝使用', path) from None
        raise StorageError('无法读取中继数据文件', path) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise StorageError('中继数据文件不是普通文件，已拒绝使用', path)
        if info.st_uid != uid:
            raise StorageError('中继数据文件不属于当前用户，已拒绝使用', path)
        if info.st_mode & 0o077:
            raise StorageError('中继数据文件权限过宽（应为 600），已拒绝使用；请执行 chmod 600', path)
        if info.st_size > limit:
            raise StorageError('中继数据文件过大，已拒绝使用', path)
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b''.join(chunks)
    except OSError:
        raise StorageError('无法读取中继数据文件', path) from None
    finally:
        os.close(fd)


def write_private_file(path, data):
    """Atomically replace ``path`` with ``data`` (mode 0600)."""
    directory = os.path.dirname(path)
    temporary = os.path.join(directory, '.%s.%s.tmp' % (os.path.basename(path), os.urandom(6).hex()))
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
                     | getattr(os, 'O_CLOEXEC', 0), 0o600)
        try:
            os.fchmod(fd, 0o600)          # the umask cannot widen it, but be explicit
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, path)
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise StorageError('无法写入中继数据文件', path) from None
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass
