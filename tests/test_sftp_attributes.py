import stat

import pytest
from asyncssh.packet import SSHPacket
from asyncssh.sftp import (
    FILEXFER_TYPE_DIRECTORY,
    FILEXFER_TYPE_REGULAR,
    FILEXFER_TYPE_SYMLINK,
    FILEXFER_TYPE_UNKNOWN,
    SFTPAttrs,
)

from sshfs import SSHFileSystem


@pytest.mark.parametrize("version", [3, 4, 5, 6])
@pytest.mark.parametrize("include_permissions", [True, False])
@pytest.mark.parametrize(
    "file_type, mode, kind",
    [
        (FILEXFER_TYPE_DIRECTORY, stat.S_IFDIR, "directory"),
        (FILEXFER_TYPE_REGULAR, stat.S_IFREG, "file"),
        (FILEXFER_TYPE_SYMLINK, stat.S_IFLNK, "link"),
        (FILEXFER_TYPE_UNKNOWN, stat.S_IFIFO, "unknown"),
    ],
)
def test_decode_sftp_attributes(
    version, include_permissions, file_type, mode, kind
):
    attrs = SFTPAttrs(
        type=file_type,
        permissions=(mode | 0o640) if include_permissions else None,
        size=42,
        atime=0,
        mtime=1,
    )
    decoded = SFTPAttrs.decode(SSHPacket(attrs.encode(version)), version)
    expected_kind = (
        "unknown" if version == 3 and not include_permissions else kind
    )

    info = SSHFileSystem._decode_attributes(None, decoded)

    assert info["type"] == expected_kind
    assert info["size"] == 42
    assert info["permissions"] == decoded.permissions
    assert info["time"].timestamp() == 0
    assert info["mtime"].timestamp() == 1


@pytest.mark.parametrize(
    "mode, kind",
    [
        (stat.S_IFDIR, "directory"),
        (stat.S_IFREG, "file"),
        (stat.S_IFLNK, "link"),
    ],
)
def test_decode_legacy_attributes_without_explicit_type(mode, kind):
    attrs = SFTPAttrs(permissions=mode | 0o640)
    assert SSHFileSystem._decode_attributes(None, attrs)["type"] == kind
