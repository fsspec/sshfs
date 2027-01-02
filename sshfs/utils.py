import errno
import functools
import os

from asyncssh import ProcessError
from asyncssh.misc import PermissionDenied
from asyncssh.sftp import (
    SFTPFailure,
    SFTPFileAlreadyExists,
    SFTPFileIsADirectory,
    SFTPNoSuchFile,
    SFTPNoSuchPath,
    SFTPNotADirectory,
    SFTPPermissionDenied,
)
from fsspec.asyn import sync_wrapper

_NOT_FOUND = os.strerror(errno.ENOENT)
_FILE_EXISTS = os.strerror(errno.EEXIST)
_PERMISSION_DENIED = os.strerror(errno.EACCES)
_NOT_A_DIRECTORY = os.strerror(errno.ENOTDIR)
_IS_A_DIRECTORY = os.strerror(errno.EISDIR)

# A copy of SFTP_BLOCK_SIZE (16KB)
BASE_BLOCK_SIZE = 2**14

# Most of the SFTP implementations support reading a 64kb
# and writing a 256kb chunk at a single request. We'll set
# these values with a 16kb margin.
READ_BLOCK_SIZE = BASE_BLOCK_SIZE * 3
WRITE_BLOCK_SIZE = BASE_BLOCK_SIZE * 15


def wrap_exceptions(func):
    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        try:
            return await func(*args, **kwargs)
        except PermissionDenied as exc:
            raise PermissionError(exc.reason) from exc
        except SFTPPermissionDenied as exc:
            raise PermissionError(errno.EACCES, _PERMISSION_DENIED) from exc
        # SFTP v4 and later have their own codes for a missing path, an
        # existing file, and the wrong file type
        except (SFTPNoSuchFile, SFTPNoSuchPath) as exc:
            raise FileNotFoundError(errno.ENOENT, _NOT_FOUND) from exc
        except SFTPFileAlreadyExists as exc:
            raise FileExistsError(errno.EEXIST, _FILE_EXISTS) from exc
        except SFTPNotADirectory as exc:
            raise NotADirectoryError(errno.ENOTDIR, _NOT_A_DIRECTORY) from exc
        except SFTPFileIsADirectory as exc:
            raise IsADirectoryError(errno.EISDIR, _IS_A_DIRECTORY) from exc
        except ProcessError as exc:
            message = exc.stderr.strip()
            if message.endswith(_NOT_FOUND):
                raise FileNotFoundError(errno.ENOENT, _NOT_FOUND) from exc
            raise
        except SFTPFailure as exc:
            message = exc.reason
            if message.endswith("already exists"):
                raise FileExistsError(errno.EEXIST, _FILE_EXISTS) from exc
            raise

    return wrapper


async def open_on_channel(channel, path, mode, **kwargs):
    """Open a file, or raise FileExistsError if mode is "x" and it exists."""
    # Mode "x" tries twice, as the file can be deleted before the check
    for last_try in (False, True):
        try:
            return await channel.open(path, mode, **kwargs)
        except SFTPFailure as exc:
            if "x" not in mode:
                raise
            # SFTP v3 has no error code for a file that exists
            if await channel.lexists(path):
                raise FileExistsError(
                    errno.EEXIST, _FILE_EXISTS, path
                ) from exc
            if last_try:
                raise


def _mirror_method(method):
    async def _method(self, *args, **kwargs):
        wrapped_meth = getattr(self._file, method)
        return await wrapped_meth(*args, **kwargs)

    _method.__name__ = method
    return sync_wrapper(_method)


def as_progress_handler(callback):
    if callback is None:
        return None

    sent_total = False

    def progress_handler(src_path, dst_path, absolute_progress, total_size):
        nonlocal sent_total
        if not sent_total:
            callback.set_size(total_size)
            sent_total = True

        callback.absolute_update(absolute_progress)

    return progress_handler
