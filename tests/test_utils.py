import asyncio

import pytest
from asyncssh.sftp import (
    SFTPFileAlreadyExists,
    SFTPFileIsADirectory,
    SFTPNoSuchPath,
    SFTPNotADirectory,
    SFTPPermissionDenied,
)

from sshfs.utils import wrap_exceptions


@pytest.mark.parametrize(
    "error, expected",
    [
        (SFTPPermissionDenied("Permission denied"), PermissionError),
        # SFTP v4 and later
        (SFTPNoSuchPath("No such path"), FileNotFoundError),
        (SFTPFileAlreadyExists("File already exists"), FileExistsError),
        (SFTPNotADirectory("Not a directory"), NotADirectoryError),
        (SFTPFileIsADirectory("Is a directory"), IsADirectoryError),
    ],
)
def test_wrap_exceptions(error, expected):
    @wrap_exceptions
    async def fail():
        raise error

    with pytest.raises(expected) as info:
        asyncio.run(fail())
    assert info.value.__cause__ is error
