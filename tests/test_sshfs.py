import hashlib
import io
import os
import posixpath
import secrets
import shutil
import stat
import warnings
from concurrent import futures
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from types import SimpleNamespace

import asyncssh
import fsspec
import mockssh.sftp
import pytest
from asyncssh import OPEN_REQUEST_SESSION_FAILED, ChannelOpenError
from asyncssh.sftp import (
    SFTPAttrs,
    SFTPClient,
    SFTPClientFile,
    SFTPFailure,
    SFTPFileAlreadyExists,
    SFTPNoSuchFile,
    SFTPNoSuchPath,
    SFTPOpUnsupported,
)
from fsspec.asyn import get_loop, sync

from sshfs import SSHFileSystem
from sshfs.file import SSHFile
from sshfs.utils import READ_BLOCK_SIZE, WRITE_BLOCK_SIZE

_STATIC = (Path(__file__).parent / "static").resolve()
USERS = {"user": _STATIC / "user.key"}

DEVIATION = 5


@pytest.fixture(scope="session")
def ssh_server():
    with warnings.catch_warnings():
        # Somewhere in the 'invoke' library, there is an import of
        # deprecated 'imp' module so we simply ignore that warning.
        warnings.simplefilter("ignore", category=DeprecationWarning)
        import mockssh

    with mockssh.Server(USERS) as server:
        yield server


@pytest.fixture
def plain_remote_dir(tmp_path):
    directory = tmp_path / "remote"
    directory.mkdir()
    return str(directory)


@pytest.fixture(params=["plain", "ssh", "sftp"])
def remote_dir(plain_remote_dir, ssh_server, request):
    if request.param == "plain":
        return plain_remote_dir

    return (
        f"{request.param}://user@"
        f"{ssh_server.host}:{ssh_server.port}{plain_remote_dir}"
    )


@pytest.fixture
def fs(ssh_server, user="user"):
    yield SSHFileSystem(
        host=ssh_server.host,
        port=ssh_server.port,
        username=user,
        client_keys=[USERS[user]],
    )


@pytest.fixture
def fs_hard_queue(ssh_server, user="user"):
    from sshfs import SFTPHardChannelPool

    yield SSHFileSystem(
        host=ssh_server.host,
        port=ssh_server.port,
        username=user,
        client_keys=[USERS[user]],
        pool_type=SFTPHardChannelPool,
    )


@pytest.fixture
def asyncssh_fs(request):
    # mockssh only supports SFTP v3
    server = sync(
        get_loop(),
        asyncssh.listen,
        "127.0.0.1",
        port=0,
        server_host_keys=[USERS["user"]],
        authorized_client_keys=f"{USERS['user']}.pub",
        sftp_factory=True,
        sftp_version=request.param,
    )
    host, port = server.sockets[0].getsockname()
    yield SSHFileSystem(
        host=host,
        port=port,
        username="user",
        client_keys=[USERS["user"]],
        sftp_client_kwargs={"sftp_version": request.param},
    )
    get_loop().call_soon_threadsafe(server.close)


@pytest.fixture
def non_utf8_file(tmp_path):
    # The mock server encodes SFTP names as strict UTF-8, so only the methods
    # that run shell commands can be tested with names that aren't valid UTF-8
    path = os.fsencode(tmp_path) + b"/name-\xff"
    try:
        with open(path, "wb") as file:
            file.write(b"data")
    except OSError:
        pytest.skip("the filesystem rejects names that aren't valid UTF-8")
    return os.fsdecode(path)


def strip_keys(info):
    for key in ["name", "time", "mtime", "atime"]:
        info.pop(key, None)


def test_fsspec_registration(ssh_server):
    for ep in list(entry_points(group="fsspec.specs")):
        fs = fsspec.filesystem(
            ep.name,
            host=ssh_server.host,
            port=ssh_server.port,
            username="user",
            client_keys=[USERS["user"]],
        )
        assert isinstance(fs, SSHFileSystem)


def test_fsspec_url_parsing(ssh_server, plain_remote_dir, user="user"):
    for ep in list(entry_points(group="fsspec.specs")):
        url = f"{ep.name}://{user}@{ssh_server.host}:{ssh_server.port}/{plain_remote_dir}/file"
        with fsspec.open(url, "w", client_keys=[USERS[user]]) as file:
            # Check the underlying file system.
            file_fs = file.buffer.fs
            assert isinstance(file_fs, SSHFileSystem)
            assert file_fs.storage_options == {
                "host": ssh_server.host,
                "port": ssh_server.port,
                "username": user,
                "client_keys": [USERS[user]],
            }


@pytest.mark.parametrize("protocol", ["ssh", "sftp"])
def test_url_host_is_ignored(fs, plain_remote_dir, protocol):
    path = plain_remote_dir + "/a.txt"
    with fs.open(path, "wb") as stream:
        stream.write(b"data")

    url = f"{protocol}://other-host:12345{path}"
    assert fs.cat_file(url) == b"data"

    fs.rm(url)
    assert not fs.exists(path)


def test_sftp_client_kwargs(ssh_server, tmp_path, user="user"):
    fs = SSHFileSystem(
        host=ssh_server.host,
        port=ssh_server.port,
        username=user,
        client_keys=[USERS[user]],
        sftp_client_kwargs={"sftp_version": 3},
    )
    assert fs._pool.sftp_client_kwargs == {
        "path_errors": "surrogateescape",
        "sftp_version": 3,
    }

    file = posixpath.join(tmp_path, "sftp_client_kwargs_probe")
    fs.touch(file)
    assert fs.exists(file)


def test_sftp_client_kwargs_path_errors(ssh_server, user="user"):
    fs = SSHFileSystem(
        host=ssh_server.host,
        port=ssh_server.port,
        username=user,
        client_keys=[USERS[user]],
        sftp_client_kwargs={"path_errors": "strict"},
    )
    assert fs._pool.sftp_client_kwargs == {"path_errors": "strict"}


def test_sftp_client_kwargs_path_encoding(ssh_server, tmp_path, user="user"):
    # path_encoding=None makes asyncssh deliver remote paths as raw
    # bytes instead of str, for servers with non-UTF-8 file names (#39).
    fs = SSHFileSystem(
        host=ssh_server.host,
        port=ssh_server.port,
        username=user,
        client_keys=[USERS[user]],
        sftp_client_kwargs={"path_encoding": None},
    )

    directory = tmp_path / "path_encoding_probe"
    directory.mkdir()
    (directory / "data.txt").write_bytes(b"data")

    encoded = str(directory).encode()
    assert fs.ls(encoded, detail=False) == [encoded + b"/data.txt"]
    assert fs.cat_file(encoded + b"/data.txt") == b"data"


def test_info(fs, remote_dir, plain_remote_dir):
    fs.touch(remote_dir + "/a.txt")
    details = fs.info(remote_dir + "/a.txt")
    assert details["type"] == "file"
    assert details["name"] == plain_remote_dir + "/a.txt"
    assert details["size"] == 0

    fs.mkdir(remote_dir + "/dir")
    details = fs.info(remote_dir + "/dir")
    assert details["type"] == "directory"
    assert details["name"] == plain_remote_dir + "/dir/"

    details = fs.info(remote_dir + "/dir/")
    assert details["name"] == plain_remote_dir + "/dir/"


def test_info_timestamps_are_tz_aware_utc(fs, remote_dir):
    fs.touch(remote_dir + "/a.txt")
    details = fs.info(remote_dir + "/a.txt")
    for key in ["time", "mtime"]:
        assert details[key].tzinfo == UTC


def test_decode_attributes_missing_fields(fs):
    attrs = SFTPAttrs(type=asyncssh.FILEXFER_TYPE_DIRECTORY)
    details = fs._decode_attributes(attrs)
    assert details["type"] == "directory"
    assert details["time"] is None
    assert details["mtime"] is None


@pytest.mark.parametrize("asyncssh_fs", [3, 4, 5, 6], indirect=True)
def test_find_returns_file_types(asyncssh_fs, tmp_path):
    (tmp_path / "dir").mkdir()
    (tmp_path / "dir" / "file").touch()
    (tmp_path / "link").symlink_to("dir")
    os.mkfifo(tmp_path / "fifo")

    found = asyncssh_fs.find(str(tmp_path), withdirs=True, detail=True)
    types = {os.path.relpath(k, tmp_path): v["type"] for k, v in found.items()}
    assert types == {
        ".": "directory",
        "dir": "directory",
        "dir/file": "file",
        "link": "link",
        "fifo": "unknown",
    }


@pytest.fixture
def no_posix_rename(monkeypatch):
    # A server without the posix-rename extension
    async def posix_rename(*args, **kwargs):
        raise SFTPOpUnsupported("posix_rename is unsupported")

    monkeypatch.setattr(SFTPClient, "posix_rename", posix_rename)


def test_move_posix_rename(fs, remote_dir, monkeypatch):
    # The mock server doesn't advertise posix-rename, so without this
    # patch mv would always take the copy fallback.
    async def posix_rename(self, oldpath, newpath):
        await self.rename(oldpath, newpath)

    async def cp_file(*args, **kwargs):
        pytest.fail("mv must not fall back to copying")

    monkeypatch.setattr(SFTPClient, "posix_rename", posix_rename)
    monkeypatch.setattr(fs, "_cp_file", cp_file)

    fs.touch(remote_dir + "/a.txt")
    initial_info = fs.info(remote_dir + "/a.txt")

    fs.mv(remote_dir + "/a.txt", remote_dir + "/b.txt")

    assert not fs.exists(remote_dir + "/a.txt")
    secondary_info = fs.info(remote_dir + "/b.txt")
    initial_info.pop("name")
    secondary_info.pop("name")
    assert initial_info == secondary_info


def test_move_sftp_rename_fallback(
    fs, remote_dir, no_posix_rename, monkeypatch
):
    # A server that only allows SFTP refuses shell commands such as cp
    async def run(*args, **kwargs):
        raise ChannelOpenError(OPEN_REQUEST_SESSION_FAILED, "Session refused")

    monkeypatch.setattr(type(fs.client), "run", run)
    fs.pipe_file(remote_dir + "/a.txt", b"data")

    fs.mv(remote_dir + "/a.txt", remote_dir + "/b.txt")

    assert not fs.exists(remote_dir + "/a.txt")
    assert fs.cat_file(remote_dir + "/b.txt") == b"data"


@pytest.fixture(params=[SFTPFailure, SFTPFileAlreadyExists])
def no_sftp_rename(request, monkeypatch, no_posix_rename):
    # Plain SFTP rename refuses an existing target, with a generic failure in
    # SFTP v3 and SFTPFileAlreadyExists in later versions
    async def rename(*args, **kwargs):
        raise request.param("target exists")

    monkeypatch.setattr(SFTPClient, "rename", rename)


def test_move_copy_fallback(fs, remote_dir, no_sftp_rename):
    fs.pipe_file(remote_dir + "/a.txt", b"data")

    fs.mv(remote_dir + "/a.txt", remote_dir + "/b.txt")

    assert not fs.exists(remote_dir + "/a.txt")
    assert fs.cat_file(remote_dir + "/b.txt") == b"data"


def test_move_copy_fallback_failure_keeps_source(
    fs, remote_dir, no_sftp_rename
):
    fs.pipe_file(remote_dir + "/a.txt", b"data")

    with pytest.raises(FileNotFoundError):
        fs.mv(remote_dir + "/a.txt", remote_dir + "/missing/b.txt")

    assert fs.cat_file(remote_dir + "/a.txt") == b"data"


def test_move_sftp_rename_error(fs, remote_dir, no_posix_rename, monkeypatch):
    # Other rename errors reach the caller instead of falling back to the copy
    async def rename(*args, **kwargs):
        raise SFTPNoSuchFile("No such file")

    monkeypatch.setattr(SFTPClient, "rename", rename)
    fs.pipe_file(remote_dir + "/a.txt", b"data")

    with pytest.raises(FileNotFoundError):
        fs.mv(remote_dir + "/a.txt", remote_dir + "/b.txt")

    assert fs.cat_file(remote_dir + "/a.txt") == b"data"
    assert not fs.exists(remote_dir + "/b.txt")


def test_copy(fs, remote_dir):
    fs.touch(remote_dir + "/a.txt")
    initial_info = fs.info(remote_dir + "/a.txt")

    fs.copy(remote_dir + "/a.txt", remote_dir + "/b.txt")
    secondary_info = fs.info(remote_dir + "/b.txt")

    assert fs.exists(remote_dir + "/a.txt")
    assert fs.exists(remote_dir + "/b.txt")

    assert strip_keys(initial_info) == strip_keys(secondary_info)


def test_cp_file_leading_dash(fs, tmp_path, monkeypatch):
    # A relative path is the only way to start a name with "-". The mock
    # server resolves it against the current directory.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "-r").write_bytes(b"data")
    fs.cp_file("-r", "-r-copy")
    assert (tmp_path / "-r-copy").read_bytes() == b"data"


def test_cp_file_non_utf8_name(fs, non_utf8_file):
    fs.cp_file(non_utf8_file, non_utf8_file + "-copy")
    with open(non_utf8_file + "-copy", "rb") as file:
        assert file.read() == b"data"


def test_cp_file_missing_non_utf8_name(fs, tmp_path):
    path = str(tmp_path) + "/missing-\udcff"
    with pytest.raises(FileNotFoundError):
        fs.cp_file(path, path + "-copy")
    # The error output must not close the connection
    assert fs.ls(str(tmp_path)) == []


def test_rm(fs, remote_dir):
    fs.touch(remote_dir + "/a.txt")
    fs.rm(remote_dir + "/a.txt")
    assert not fs.exists(remote_dir + "/a.txt")

    fs.mkdir(remote_dir + "/dir")
    fs.rm(remote_dir + "/dir")
    assert not fs.exists(remote_dir + "/dir")

    fs.mkdir(remote_dir + "/dir")
    fs.touch(remote_dir + "/dir/a")
    fs.touch(remote_dir + "/dir/b")
    fs.mkdir(remote_dir + "/dir/c/")
    fs.touch(remote_dir + "/dir/c/a/")
    fs.rm(remote_dir + "/dir", recursive=True)
    assert not fs.exists(remote_dir + "/dir")


def test_rm_glob(fs, remote_dir, plain_remote_dir):
    for name in ["a.txt", "b.txt", "c.csv"]:
        fs.touch(remote_dir + "/" + name)
    fs.mkdir(remote_dir + "/dir.txt")
    fs.touch(remote_dir + "/dir.txt/d")

    fs.rm(remote_dir + "/*.txt", recursive=True)
    assert os.listdir(plain_remote_dir) == ["c.csv"]

    with pytest.raises(FileNotFoundError):
        fs.rm(remote_dir + "/*.txt")


def test_rm_existing_name_with_glob_characters(
    fs, remote_dir, plain_remote_dir
):
    fs.touch(remote_dir + "/photo[1].jpg")
    fs.touch(remote_dir + "/photo1.jpg")

    fs.rm(remote_dir + "/photo[1].jpg")
    assert os.listdir(plain_remote_dir) == ["photo1.jpg"]


def test_rm_recursive_glob_with_nested_matches(
    fs, remote_dir, plain_remote_dir
):
    fs.makedirs(remote_dir + "/dir/sub")
    fs.touch(remote_dir + "/dir/a")
    fs.touch(remote_dir + "/dir/sub/b")

    fs.rm(remote_dir + "/dir/**", recursive=True)
    assert os.listdir(plain_remote_dir) == []


def test_rm_overlapping_paths(fs, remote_dir, plain_remote_dir):
    fs.touch(remote_dir + "/a.txt")

    fs.rm([remote_dir + "/*.txt", remote_dir + "/a.txt"])
    assert os.listdir(plain_remote_dir) == []


def test_rmdir_removes_directory(fs, remote_dir):
    path = remote_dir + "/empty"
    fs.mkdir(path)
    assert fs.isdir(path)

    fs.rmdir(path)
    assert not fs.exists(path)

    with pytest.raises(FileNotFoundError):
        fs.rmdir(path)

    fs.makedirs(path + "/child")
    fs.touch(path + "/child/file")
    fs.rmdir(path, recursive=True)
    assert not fs.exists(path)


@pytest.mark.parametrize("name", ["back\\slash", "new\nline"])
def test_checksum_escaped_name(fs, plain_remote_dir, name):
    # GNU md5sum escapes these names in its output
    (Path(plain_remote_dir) / name).write_bytes(b"data")
    checksum = fs.checksum(plain_remote_dir + "/" + name)
    assert checksum == hashlib.md5(b"data").hexdigest()


def test_checksum(fs, remote_dir):
    data = b"iterative.ai"

    with fs.open(remote_dir + "/a.txt", "wb") as stream:
        stream.write(data)

    checksum = hashlib.md5(data).hexdigest()
    assert fs.checksum(remote_dir + "/a.txt") == checksum


def test_checksum_runs_uname_once(
    ssh_server, plain_remote_dir, monkeypatch, user="user"
):
    # A new instance, which hasn't run uname yet
    fs = SSHFileSystem(
        host=ssh_server.host,
        port=ssh_server.port,
        username=user,
        client_keys=[USERS[user]],
        skip_instance_cache=True,
    )
    (Path(plain_remote_dir) / "a.txt").write_bytes(b"data")
    commands = []
    # The asyncssh connection class, SSHClientConnection
    connection = type(fs.client)
    run = connection.run

    async def record(self, command, **kwargs):
        commands.append(command)
        return await run(self, command, **kwargs)

    monkeypatch.setattr(connection, "run", record)
    path = plain_remote_dir + "/a.txt"
    # Concurrent first calls, then a later one
    with futures.ThreadPoolExecutor() as executor:
        calls = [executor.submit(fs.checksum, path) for _ in range(3)]
    for call in calls:
        call.result()
    fs.checksum(path)

    assert commands.count("uname") == 1


@pytest.mark.parametrize(
    "error",
    [
        # The server refuses to run uname
        asyncssh.ChannelOpenError(
            asyncssh.OPEN_REQUEST_SESSION_FAILED, "Session request failed"
        ),
        # uname runs and fails
        asyncssh.ProcessError(
            None, "uname", None, 127, None, 127, "", "uname: not found"
        ),
        # wrap_exceptions turns this message into FileNotFoundError
        asyncssh.ProcessError(
            None,
            "uname",
            None,
            127,
            None,
            127,
            "",
            "uname: No such file or directory",
        ),
    ],
    ids=["refused", "fails", "missing"],
)
# The fallback runs md5sum on the machine that runs the mock server
@pytest.mark.skipif(not shutil.which("md5sum"), reason="needs md5sum")
def test_checksum_without_uname(
    ssh_server, plain_remote_dir, monkeypatch, error, user="user"
):
    # A new instance, which hasn't run uname yet
    fs = SSHFileSystem(
        host=ssh_server.host,
        port=ssh_server.port,
        username=user,
        client_keys=[USERS[user]],
        skip_instance_cache=True,
    )
    connection = type(fs.client)
    run = connection.run

    async def refuse_uname(self, command, **kwargs):
        if command == "uname":
            raise error
        return await run(self, command, **kwargs)

    monkeypatch.setattr(connection, "run", refuse_uname)
    (Path(plain_remote_dir) / "a file.txt").write_bytes(b"data")

    checksum = fs.checksum(plain_remote_dir + "/a file.txt")
    assert checksum == hashlib.md5(b"data").hexdigest()
    with pytest.raises(FileNotFoundError):
        fs.checksum(plain_remote_dir + "/missing")


@pytest.mark.parametrize("name", ["-", "-r"])
def test_checksum_leading_dash(fs, tmp_path, monkeypatch, name):
    # A relative path is the only way to start a name with "-". The mock
    # server resolves it against the current directory.
    monkeypatch.chdir(tmp_path)
    (tmp_path / name).write_bytes(b"data")
    # md5sum and md5 read stdin when they get "-" or no file, and the
    # command's stdin is never closed, so a regression hangs without timeout
    checksum = fs.checksum(name, timeout=10)
    assert checksum == hashlib.md5(b"data").hexdigest()


def test_checksum_non_utf8_name(fs, non_utf8_file):
    checksum = hashlib.md5(b"data").hexdigest()
    assert fs.checksum(non_utf8_file) == checksum


def test_checksum_missing_non_utf8_name(fs, tmp_path):
    with pytest.raises(FileNotFoundError):
        fs.checksum(str(tmp_path) + "/missing-\udcff")
    # The error output must not close the connection
    assert fs.ls(str(tmp_path)) == []


def test_checksum_path_encoding(ssh_server, non_utf8_file, user="user"):
    fs = SSHFileSystem(
        host=ssh_server.host,
        port=ssh_server.port,
        username=user,
        client_keys=[USERS[user]],
        sftp_client_kwargs={"path_encoding": "latin-1"},
    )
    # Latin-1 decodes the file name b"name-\xff" as "name-ÿ"
    path = os.fsencode(non_utf8_file).decode("latin-1")
    assert fs.checksum(path) == hashlib.md5(b"data").hexdigest()


def test_checksum_path_encoding_quoting(
    ssh_server, tmp_path, monkeypatch, user="user"
):
    # HZ encodes "А" as b"~{'!~}", so quoting the path before encoding it
    # would end the shell argument early and run the rest as a command
    monkeypatch.chdir(tmp_path)
    fs = SSHFileSystem(
        host=ssh_server.host,
        port=ssh_server.port,
        username=user,
        client_keys=[USERS[user]],
        sftp_client_kwargs={"path_encoding": "hz"},
    )
    with pytest.raises(FileNotFoundError):
        fs.checksum("А;touch injected;#")
    assert not (tmp_path / "injected").exists()


def test_ls(fs, remote_dir, plain_remote_dir):
    fs.mkdir(remote_dir + "dir/")
    files = set()
    plain_files = set()
    for no in range(8):
        file = remote_dir + f"dir/test_{no}"
        plain_file = plain_remote_dir + f"dir/test_{no}"
        fs.touch(file)
        files.add(file)
        plain_files.add(plain_file)

    assert set(fs.ls(remote_dir + "dir/", detail=False)) == plain_files

    dirs = fs.ls(remote_dir + "dir/")
    expected = [fs.info(file) for file in files]

    by_name = lambda details: details["name"]
    dirs.sort(key=by_name)
    expected.sort(key=by_name)

    assert dirs == expected


def test_walk(fs, remote_dir, plain_remote_dir):
    fs.mkdir(remote_dir + "/a")
    fs.mkdir(remote_dir + "/a/b")
    fs.touch(remote_dir + "/a/f1")
    fs.touch(remote_dir + "/a/b/f2")

    result = {
        root: (sorted(dirs), sorted(files))
        for root, dirs, files in fs.walk(remote_dir + "/a")
    }
    assert result == {
        plain_remote_dir + "/a": (["b"], ["f1"]),
        plain_remote_dir + "/a/b": ([], ["f2"]),
    }


def test_root(fs):
    # An explicit "/" must resolve to the filesystem root, not the
    # user's home directory.
    assert fs.exists("/")
    assert fs.isdir("/")
    assert fs.info("/")["name"] == "/"


def test_home_directory(fs, ssh_server, tmp_path, monkeypatch):
    # "" is the home directory. The mock server resolves relative paths
    # against the current directory.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"data")
    url = f"ssh://user@{ssh_server.host}:{ssh_server.port}"

    assert fs.ls("", detail=False) == ["a.txt"]
    assert fs.ls(url, detail=False) == ["a.txt"]
    assert fs.find("") == ["a.txt"]
    details = fs.info("")
    assert details["type"] == "directory"
    assert details["name"] == ""


def test_strip_protocol():
    strip = SSHFileSystem._strip_protocol
    # An explicit absolute root is preserved so walk("/") lists from the root.
    assert strip("/") == "/"
    assert strip("ssh://host/") == "/"
    assert strip("sftp://host/") == "/"
    # Empty and relative paths still resolve against the home directory
    # instead of being redirected to the root.
    assert strip("") == ""
    assert strip("ssh://host") == ""
    assert strip("foo/bar") == "foo/bar"
    # A leading "~" means the home directory, so it becomes ".".
    assert strip("ssh://host/~/foo/bar") == "./foo/bar"
    assert strip("ssh://host/~") == "."
    assert strip("~/foo/bar") == "./foo/bar"
    assert strip("~") == "."
    # A plain absolute path keeps a "~" at the root, such as one from ls("/")
    assert strip("/~") == "/~"
    assert strip("/~/foo/bar") == "/~/foo/bar"
    # Only a whole "~" element counts.
    assert strip("~foo/bar") == "~foo/bar"
    assert strip("foo/~/bar") == "foo/~/bar"
    # A file named "~" in the home directory keeps its name when stripped
    # again, so ~/~/foo doesn't become ~/foo and then the home's foo.
    assert strip("~/~/foo") == "./~/foo"
    for path in ["~/~/foo", "ssh://host/~/~", "~/foo/~", "./~/foo", "/~/foo"]:
        assert strip(strip(path)) == strip(path)
    # Regular absolute paths are unaffected.
    assert strip("/foo/bar") == "/foo/bar"
    assert strip("ssh://host/foo/bar") == "/foo/bar"
    assert strip("sftp://user:secret@host:2222/foo/bar") == "/foo/bar"
    assert strip(b"/foo/\xff") == b"/foo/\xff"

    # pathlib.Path
    assert strip(Path("/foo/bar")) == "/foo/bar"

    class PathLike(os.PathLike):
        def __init__(self, path):
            self.path = path

        def __fspath__(self):
            return self.path

    assert strip(PathLike("/foo/bar")) == "/foo/bar"
    assert strip(PathLike("ssh://host/foo/bar")) == "/foo/bar"
    assert (
        strip(PathLike("sftp://user:secret@host:2222/foo/bar")) == "/foo/bar"
    )

    # Path-like objects returning bytes must preserve non-UTF-8 paths.
    assert strip(PathLike(b"/foo/\xff")) == b"/foo/\xff"

    # list
    assert strip(["foo/bar/1", "foo/bar/2"]) == ["foo/bar/1", "foo/bar/2"]


def test_home_directory_tilde(fs, ssh_server, tmp_path, monkeypatch):
    # The mock server resolves relative paths against the current directory
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"data")
    url = f"ssh://user@{ssh_server.host}:{ssh_server.port}/~/a.txt"

    assert fs.cat_file(url) == b"data"
    assert fs.cat_file("~/a.txt") == b"data"


def test_directory_named_tilde(fs, tmp_path, monkeypatch):
    # The mock server resolves relative paths against the current directory
    monkeypatch.chdir(tmp_path)
    (tmp_path / "~").mkdir()
    (tmp_path / "~" / "a.txt").write_bytes(b"inner")
    (tmp_path / "a.txt").write_bytes(b"outer")

    assert sorted(fs.ls("~", detail=False)) == ["./a.txt", "./~"]
    assert sorted(fs.find("~")) == ["./a.txt", "./~/a.txt"]
    assert sorted(fs.glob("~/*")) == ["./a.txt", "./~"]
    # Listing "" names the directory "./~" too, so find doesn't recurse
    # into the home directory through it
    assert sorted(fs.find("")) == ["./~/a.txt", "a.txt"]

    fs.rm("~/~/a.txt")
    assert not (tmp_path / "~" / "a.txt").exists()
    assert (tmp_path / "a.txt").read_bytes() == b"outer"


@pytest.mark.parametrize("path", ["~", "~/"])
def test_makedirs_tilde(fs, path, makedirs_calls):
    fs.makedirs(path, exist_ok=True)
    assert makedirs_calls == []


def test_put_file_tilde_missing_error(
    fs, tmp_path, monkeypatch, makedirs_calls
):
    # A missing file in the home directory isn't a missing parent: the
    # error is raised without creating "." and retrying
    async def put(self, *args, **kwargs):
        raise SFTPNoSuchFile("No such file")

    monkeypatch.setattr(SFTPClient, "put", put)
    (tmp_path / "upload.txt").write_bytes(b"data")

    with pytest.raises(FileNotFoundError):
        fs.put_file(str(tmp_path / "upload.txt"), "~/a.txt")
    assert makedirs_calls == []


def test_mkdir(fs, remote_dir):
    fs.mkdir(remote_dir + "dir/")
    assert fs.isdir(remote_dir + "dir/")
    assert len(fs.ls(remote_dir + "dir/")) == 0

    # SFTP server yields a generic error, so we can't
    # cast it anything (it might be a permission error
    # or in this case an identifier that the directory
    # exists).
    with pytest.raises(SFTPFailure):
        fs.mkdir(remote_dir + "dir/", create_parents=False)

    fs.mkdir(remote_dir + "dir/sub", create_parents=False)
    assert fs.isdir(remote_dir + "dir/sub")


@pytest.mark.parametrize("create_parents", [True, False])
def test_mkdir_permissions(fs, remote_dir, create_parents):
    path = remote_dir + "private"
    fs.mkdir(path, create_parents=create_parents, permissions=0o700)
    assert stat.S_IMODE(fs.info(path)["permissions"]) == 0o700


def test_makedirs(fs, remote_dir):
    fs.makedirs(remote_dir + "dir/a/b/c/")
    assert fs.isdir(remote_dir + "dir/a/b/c/")
    assert fs.isdir(remote_dir + "dir/a/b/")
    assert fs.isdir(remote_dir + "dir/a/")

    with pytest.raises(FileExistsError):
        fs.makedirs(remote_dir + "dir/a/b/c/")

    fs.makedirs(remote_dir + "dir/a/b/c/", exist_ok=True)


@pytest.mark.parametrize("path", ["", "/"])
def test_makedirs_home_and_root(fs, path):
    fs.makedirs(path, exist_ok=True)


def test_mapper_top_level_key(fs, tmp_path, monkeypatch):
    # FSMap creates the parent of every key it writes with makedirs. The
    # mock server resolves relative paths against the current directory.
    monkeypatch.chdir(tmp_path)
    fs.get_mapper("")["a"] = b"data"
    assert (tmp_path / "a").read_bytes() == b"data"


@pytest.mark.parametrize("root", ["", "ssh://host"])
def test_mapper_home_directory_tilde_key(fs, tmp_path, monkeypatch, root):
    # A key named "~" in a mapper of the home directory is a file named "~".
    # The mock server resolves relative paths against the current directory.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "~").write_bytes(b"tilde")
    (tmp_path / "a.txt").write_bytes(b"data")
    mapper = fs.get_mapper(root)

    assert sorted(mapper) == ["a.txt", "~"]
    assert mapper["~"] == b"tilde"
    mapper["~"] = b"new"
    assert (tmp_path / "~").read_bytes() == b"new"


def test_get_mapper_positional_arguments(fs, tmp_path):
    # check=False, create=True, as fsspec's get_mapper takes them
    fs.get_mapper(str(tmp_path / "new"), False, True)
    assert (tmp_path / "new").is_dir()


def test_exceptions(fs, remote_dir):
    with pytest.raises(FileNotFoundError):
        with fs.open(remote_dir + "/a.txt"):
            ...

    with pytest.raises(FileNotFoundError):
        fs.copy(remote_dir + "/u.txt", remote_dir + "/y.txt")

    fs.makedirs(remote_dir + "/dir/a/b/c")
    with pytest.raises(FileExistsError):
        fs.makedirs(remote_dir + "/dir/a/b/c")


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any file")
def test_permission_error(fs, plain_remote_dir):
    path = Path(plain_remote_dir) / "a.txt"
    path.write_bytes(b"data")
    path.chmod(0)
    with pytest.raises(PermissionError):
        fs.cat_file(str(path))


def test_open_block_size(fs, remote_dir):
    # mockssh (paramiko) does not implement limits@openssh.com, so the
    # tuned defaults must survive asyncssh's synthesized 16 KiB floors.
    fs.touch(remote_dir + "/a.txt")
    with fs.open(remote_dir + "/a.txt", "rb") as file:
        assert file.blocksize == READ_BLOCK_SIZE * file.max_requests
    with fs.open(remote_dir + "/a.txt", "rb", block_size=0) as file:
        assert file.blocksize == READ_BLOCK_SIZE * file.max_requests
    with fs.open(remote_dir + "/b.txt", "wb") as file:
        assert file.blocksize == WRITE_BLOCK_SIZE * file.max_requests
    # An explicit block_size wins, unless it's 0.
    with fs.open(remote_dir + "/c.txt", "wb", block_size=4096) as file:
        assert file.blocksize == 4096 * file.max_requests


def test_determine_block_size():
    reader = SimpleNamespace(readable=lambda: True)
    writer = SimpleNamespace(readable=lambda: False)
    determine = SSHFile._determine_block_size

    # The server reported its limits: use them.
    reported = SimpleNamespace(
        limits=SimpleNamespace(
            max_packet_len=262144,
            max_read_len=261120,
            max_write_len=131072,
        )
    )
    assert determine(reader, reported) == 261120
    assert determine(writer, reported) == 131072

    # No limits@openssh.com support: asyncssh synthesizes 16 KiB
    # read/write floors with max_packet_len == 0; keep the defaults.
    synthesized = SimpleNamespace(
        limits=SimpleNamespace(
            max_packet_len=0, max_read_len=16384, max_write_len=16384
        )
    )
    assert determine(reader, synthesized) == READ_BLOCK_SIZE
    assert determine(writer, synthesized) == WRITE_BLOCK_SIZE

    # asyncssh without the limits API at all.
    assert determine(reader, SimpleNamespace()) == READ_BLOCK_SIZE
    assert determine(writer, SimpleNamespace()) == WRITE_BLOCK_SIZE


def test_open_size(fs, remote_dir):
    path = remote_dir + "/a.txt"
    with fs.open(path, "wb") as stream:
        stream.write(b"0123456789")
        assert stream.size == 10
    with fs.open(path, "rb") as stream:
        stream.read(4)
        assert stream.size == 10


def test_read_block(fs, remote_dir):
    path = remote_dir + "/a.txt"
    fs.pipe_file(path, b"one\ntwo\nthree\n")
    assert fs.read_block(path, 0, 6, b"\n") == b"one\ntwo\n"
    assert fs.read_block(path, 6, 20, b"\n") == b"three\n"
    assert fs.read_block(path, 4, None) == b"two\nthree\n"


def test_open_readinto(fs, remote_dir):
    path = remote_dir + "/a.txt"
    fs.pipe_file(path, b"0123456789")
    with fs.open(path, "rb") as stream:
        buffer = bytearray(6)
        assert stream.readinto(buffer) == 6
        assert buffer == b"012345"
        assert stream.readinto(buffer) == 4
        assert buffer == b"678945"
        assert stream.readinto(buffer) == 0

    with io.BufferedReader(fs.open(path, "rb")) as stream:
        assert stream.read(3) == b"012"
        assert stream.peek(1).startswith(b"3")
        assert stream.seek(-2, io.SEEK_END) == 8
        assert stream.read() == b"89"


@pytest.mark.parametrize("mode, data", [("x", "data"), ("xb", b"data")])
def test_open_x(fs, remote_dir, mode, data):
    path = remote_dir + "/a.txt"
    with fs.open(path, mode) as stream:
        assert stream.writable()
        assert not stream.readable()
        stream.write(data)
    assert fs.cat_file(path) == b"data"


def test_open_x_existing_file(fs, remote_dir):
    path = remote_dir + "/a.txt"
    fs.pipe_file(path, b"data")
    with pytest.raises(FileExistsError):
        fs.open(path, "xb")
    assert fs.cat_file(path) == b"data"


def test_open_x_broken_link(fs, plain_remote_dir):
    path = Path(plain_remote_dir, "link")
    path.symlink_to("missing")
    with pytest.raises(FileExistsError):
        fs.open(str(path), "xb")


def test_open_x_after_concurrent_delete(fs, plain_remote_dir, monkeypatch):
    path = Path(plain_remote_dir, "a.txt")
    path.touch()
    original_open = SFTPClient.open

    async def open(self, *args, **kwargs):
        try:
            return await original_open(self, *args, **kwargs)
        except SFTPFailure:
            path.unlink()
            raise

    monkeypatch.setattr(SFTPClient, "open", open)
    fs.open(str(path), "xb").close()
    assert path.exists()


def test_open_x_other_failure(fs, remote_dir, monkeypatch):
    # Such as a full disk
    async def open(*args, **kwargs):
        raise SFTPFailure("Failure")

    monkeypatch.setattr(SFTPClient, "open", open)
    with pytest.raises(SFTPFailure):
        fs.open(remote_dir + "/a.txt", "xb")


def test_open_w_directory(fs, remote_dir):
    with pytest.raises(SFTPFailure):
        fs.open(remote_dir, "wb")


def test_open_rw(fs, remote_dir):
    data = b"dvc.org"

    with fs.open(remote_dir + "/a.txt", "wb") as stream:
        stream.write(data)

    with fs.open(remote_dir + "/a.txt") as stream:
        assert stream.read() == data


def test_open_rw_flush(fs, remote_dir):
    data = b"dvc.org"

    with fs.open(remote_dir + "/b.txt", "wb") as stream:
        for _ in range(200):
            stream.write(data)
            stream.write(data)
            stream.flush()

    with fs.open(remote_dir + "/b.txt", "rb") as stream:
        assert stream.read() == data * 400


def test_open_rwa(fs, remote_dir):
    data = b"dvc.org"

    with fs.open(remote_dir + "/c.txt", "wb") as stream:
        for _ in range(200):
            stream.write(data)

    with fs.open(remote_dir + "/c.txt", "ab") as stream:
        for _ in range(200):
            stream.write(data)

    with fs.open(remote_dir + "/c.txt", "rb") as stream:
        assert stream.read() == data * 400


@pytest.fixture
def remote_reads(monkeypatch):
    """The sizes that the files ask the server for"""
    sizes = []
    read = SFTPClientFile.read

    async def spy(self, size=-1, offset=None):
        sizes.append(size)
        return await read(self, size, offset)

    monkeypatch.setattr(SFTPClientFile, "read", spy)
    return sizes


def test_read_lines(fs, remote_dir, remote_reads):
    path = remote_dir + "/a.txt"
    lines = [b"x" * (i % 100) + b"\n" for i in range(2000)]
    fs.pipe_file(path, b"".join(lines))
    with fs.open(path, "rb") as stream:
        assert list(stream) == lines
    # Not a request for every byte
    assert len(remote_reads) < 5


@pytest.mark.parametrize("block_size", [None, 4096, 2**20])
def test_read_lines_while_file_grows(
    fs, plain_remote_dir, monkeypatch, block_size
):
    path = Path(plain_remote_dir, "a.txt")
    line = b"x" * 99 + b"\n"
    path.write_bytes(line * 5_000)
    original_read = mockssh.sftp.SFTPHandle.read

    def read(self, offset, length):
        data = original_read(self, offset, length)
        if offset > 500_000:
            # The file grows right after a read past its end
            path.write_bytes(line * 20_000)
        return data

    monkeypatch.setattr(mockssh.sftp.SFTPHandle, "read", read)
    with fs.open(str(path), "rb", block_size=block_size) as stream:
        # asyncssh fills gaps between parallel reads with zeros
        assert set(stream) == {line}


def test_read_after_readline(fs, remote_dir):
    path = remote_dir + "/a.txt"
    fs.pipe_file(path, b"one\ntwo\n" + b"x" * 200_000)
    with fs.open(path, "rb") as stream:
        assert stream.readline() == b"one\n"
        assert stream.tell() == 4
        assert stream.read(2) == b"tw"
        assert stream.read() == b"o\n" + b"x" * 200_000


def test_read_whole_file_at_once(fs, remote_dir, remote_reads):
    path = remote_dir + "/a.txt"
    fs.pipe_file(path, b"data")
    with fs.open(path, "rb") as stream:
        assert stream.read() == b"data"
    assert len(remote_reads) == 1


def test_open_r_seek(fs, remote_dir):
    data = b"dvc.org"

    with fs.open(remote_dir + "/c.txt", "wb") as stream:
        for _ in range(200):
            stream.write(data)

    with fs.open(remote_dir + "/c.txt", "rb") as stream:
        stream.seek(len(data * 100))
        assert stream.read() == data * 100


@pytest.mark.parametrize("fs", [fs, fs_hard_queue], indirect=True)
def test_concurrent_operations(fs, remote_dir):
    def create_random_file():
        name = secrets.token_hex(16)
        with fs.open(remote_dir + "/" + name, "w") as stream:
            stream.write(name)
        return name

    def read_random_file(name):
        with fs.open(remote_dir + "/" + name, "r") as stream:
            return stream.read()

    with futures.ThreadPoolExecutor() as executor:
        write_futures, _ = futures.wait(
            [executor.submit(create_random_file) for _ in range(64)],
            return_when=futures.ALL_COMPLETED,
        )
        write_names = {future.result() for future in write_futures}

        read_futures, _ = futures.wait(
            [executor.submit(read_random_file, name) for name in write_names],
            return_when=futures.ALL_COMPLETED,
        )
        read_names = {future.result() for future in read_futures}

        assert write_names == read_names


@pytest.mark.parametrize("file_path", ["a.txt", "dir/a.txt"])
def test_put_file(fs, remote_dir, file_path, tmp_path):
    local_file = tmp_path / "upload.txt"
    local_file.write_bytes(b"data")
    fs.put_file(str(local_file), remote_dir + f"/{file_path}")

    with fs.open(remote_dir + f"/{file_path}") as stream:
        assert stream.read() == b"data"


def test_put_file_from_symlink(fs, plain_remote_dir, tmp_path):
    (tmp_path / "local.txt").write_bytes(b"data")
    link = tmp_path / "link.txt"
    link.symlink_to("local.txt")
    path = Path(plain_remote_dir, "file.txt")
    fs.put_file(str(link), str(path))
    assert not path.is_symlink()
    assert path.read_bytes() == b"data"


def test_put_recursive_without_following_symlinks(
    fs, plain_remote_dir, tmp_path
):
    (tmp_path / "private.txt").write_bytes(b"private")
    (tmp_path / "tree").mkdir()
    (tmp_path / "tree" / "link.txt").symlink_to("../private.txt")
    remote = plain_remote_dir + "/tree/"
    fs.put(f"{tmp_path}/tree/", remote, recursive=True, follow_symlinks=False)
    assert os.readlink(remote + "link.txt") == "../private.txt"


@pytest.fixture
def makedirs_calls(monkeypatch):
    calls = []
    makedirs = SFTPClient.makedirs

    async def record(self, path, *args, **kwargs):
        calls.append(path)
        return await makedirs(self, path, *args, **kwargs)

    monkeypatch.setattr(SFTPClient, "makedirs", record)
    return calls


def test_put_file_existing_directory(
    fs, plain_remote_dir, tmp_path, makedirs_calls
):
    (tmp_path / "upload.txt").write_bytes(b"data")
    fs.put_file(str(tmp_path / "upload.txt"), plain_remote_dir + "/a.txt")
    assert makedirs_calls == []


def test_put_file_missing_local_file(fs, plain_remote_dir, tmp_path):
    with pytest.raises(FileNotFoundError):
        fs.put_file(str(tmp_path / "missing"), plain_remote_dir + "/dir/a")
    assert not (Path(plain_remote_dir) / "dir").exists()


def test_put_file_relative_path(fs, tmp_path, monkeypatch):
    # The mock server resolves relative paths against the current directory
    monkeypatch.chdir(tmp_path)
    (tmp_path / "upload.txt").write_bytes(b"data")
    fs.put_file(str(tmp_path / "upload.txt"), "a.txt")
    assert (tmp_path / "a.txt").read_bytes() == b"data"


def test_put_file_top_level_path(fs, tmp_path, monkeypatch):
    # The tests can't write to "/", so the upload is stubbed out
    uploads = []

    async def put(self, lpath, rpath, **kwargs):
        uploads.append(rpath)

    monkeypatch.setattr(SFTPClient, "put", put)
    (tmp_path / "upload.txt").write_bytes(b"data")
    fs.put_file(str(tmp_path / "upload.txt"), "/a.txt")
    assert uploads == ["/a.txt"]


@pytest.mark.parametrize("file_path", ["a.txt", "dir/a.txt"])
def test_get_file(fs, remote_dir, file_path, tmp_path):
    remote_file = remote_dir + f"/{file_path}"
    fs.makedirs(posixpath.dirname(remote_file), exist_ok=True)

    with fs.open(remote_file, "wb") as stream:
        stream.write(b"data")

    local_file = tmp_path / "downloaded.txt"
    fs.get_file(remote_file, str(local_file))
    assert local_file.read_bytes() == b"data"


def test_get_recursive(fs, remote_dir, plain_remote_dir, tmp_path):
    remote = Path(plain_remote_dir)
    (remote / "dir").mkdir()
    (remote / "empty").mkdir()
    (remote / "a.txt").write_bytes(b"a")
    (remote / "dir" / "b.txt").write_bytes(b"b")
    (remote / "link.txt").symlink_to("a.txt")
    local = tmp_path / "local"

    fs.get(remote_dir + "/", str(local) + "/", recursive=True)

    assert (local / "a.txt").read_bytes() == b"a"
    assert (local / "dir" / "b.txt").read_bytes() == b"b"
    assert (local / "empty").is_dir()
    assert not (local / "link.txt").is_symlink()
    assert (local / "link.txt").read_bytes() == b"a"


def test_concurrency_for_raw_commands(fs, remote_dir):
    with fs.open(remote_dir + "/cp_data", "wb") as stream:
        stream.write(b"hello!")

    with futures.ThreadPoolExecutor() as executor:
        cp_futures = [
            executor.submit(
                fs.cp_file,
                remote_dir + "/cp_data",
                remote_dir + f"/cp_data_{index}_{secrets.token_hex(16)}",
            )
            for index in range(16)
        ]
        for future in futures.as_completed(cp_futures):
            future.result()


def test_modified(fs, remote_dir):
    modified = fs.modified(remote_dir)
    assert isinstance(modified, datetime)


def test_cat_file_sync(fs, remote_dir, plain_remote_dir):
    # Define the content to write to the test file
    test_content = b"Test content for cat_file"
    test_file_path = remote_dir + "/test_file.txt"
    test_plain_file_path = plain_remote_dir + "/test_file.txt"

    # Write content to the file synchronously
    with open(test_plain_file_path, "wb") as f:
        f.write(test_content)

    # Use the cat_file method to read the content back synchronously
    read_content = fs.cat_file(test_file_path)

    # Verify the content read is the same as the content written
    assert (
        read_content == test_content
    ), "The content read from the file does not match the content written."


@pytest.mark.parametrize(
    "start, end",
    [
        (3, 10),
        (3, None),
        (None, 5),
        (3, 0),
        (-6, -1),
        (-100, None),
        (15, 100),
        (100, None),
    ],
)
def test_cat_file_range(fs, plain_remote_dir, start, end):
    content = b"0123456789abcdefghij"
    path = Path(plain_remote_dir) / "a.txt"
    path.write_bytes(content)
    assert fs.cat_file(str(path), start=start, end=end) == content[start:end]


def test_cat_file_range_reads_only_the_range(
    fs, plain_remote_dir, monkeypatch
):
    # Larger than one SFTP read, so the range takes several requests
    content = secrets.token_bytes(500_000)
    path = Path(plain_remote_dir) / "a.bin"
    path.write_bytes(content)

    lengths = []
    original_read = mockssh.sftp.SFTPHandle.read

    def read(self, offset, length):
        lengths.append(length)
        return original_read(self, offset, length)

    monkeypatch.setattr(mockssh.sftp.SFTPHandle, "read", read)

    # Compared outside the assert, since pytest's diff of them is huge
    data = fs.cat_file(str(path), start=1000, end=301_000)
    matches = data == content[1000:301_000]
    assert matches
    assert sum(lengths) == 300_000


def test_cat_file_range_past_end_of_growing_file(
    fs, plain_remote_dir, monkeypatch
):
    path = Path(plain_remote_dir) / "a.log"
    path.write_bytes(b"x" * 1000)
    original_read = mockssh.sftp.SFTPHandle.read

    def read(self, offset, length):
        data = original_read(self, offset, length)
        if offset > 1000:
            # The file grows right after a read past its end
            path.write_bytes(b"x" * 100_000)
        return data

    monkeypatch.setattr(mockssh.sftp.SFTPHandle, "read", read)
    assert b"\0" not in fs.cat_file(str(path), start=0, end=100_000)


def test_cat_ranges(fs, plain_remote_dir):
    path = Path(plain_remote_dir) / "a.txt"
    path.write_bytes(b"0123456789")
    ranges = fs.cat_ranges([str(path)] * 2, [0, -4], [5, None])
    assert ranges == [b"01234", b"6789"]


def test_pipe_file(fs, remote_dir):
    test_data = b"Test data for pipe_file" * (2**20)  # 1 MB of test data
    test_file_path = remote_dir + "/test_pipe_file.txt"

    fs.pipe_file(test_file_path, test_data)

    with fs.open(test_file_path, "rb") as f:
        assert (
            f.read() == test_data
        ), "The data read from the file does not match the data written."


def pipe_file(fs, tmp_path, path, data, **kwargs):
    fs.pipe_file(path, data, **kwargs)


def put_file(fs, tmp_path, path, data, **kwargs):
    local = tmp_path / "local.txt"
    local.write_bytes(data)
    fs.put_file(str(local), path, **kwargs)


@pytest.mark.parametrize("upload", [pipe_file, put_file])
def test_create_after_file_exists_keeps_it(fs, remote_dir, tmp_path, upload):
    path = remote_dir + "/new/file.txt"
    upload(fs, tmp_path, path, b"first", mode="create")
    with pytest.raises(FileExistsError):
        upload(fs, tmp_path, path, b"second", mode="create")
    assert fs.cat_file(path) == b"first"

    upload(fs, tmp_path, path, b"third")
    assert fs.cat_file(path) == b"third"


@pytest.mark.parametrize("upload", [pipe_file, put_file])
def test_create_existing_directory(fs, plain_remote_dir, tmp_path, upload):
    with pytest.raises(FileExistsError):
        upload(fs, tmp_path, plain_remote_dir, b"data", mode="create")


@pytest.mark.parametrize("upload", [pipe_file, put_file])
def test_create_without_overwriting(fs, plain_remote_dir, tmp_path, upload):
    # New files are read-only, so they can't be opened again for writing
    umask = os.umask(0o222)
    try:
        path = plain_remote_dir + "/file.txt"
        upload(fs, tmp_path, path, b"data", mode="create")
    finally:
        os.umask(umask)
    assert fs.cat_file(path) == b"data"


def test_create_without_following_symlinks(fs, plain_remote_dir, tmp_path):
    link = tmp_path / "link.txt"
    link.symlink_to("local.txt")
    path = plain_remote_dir + "/new/link.txt"
    options = {"mode": "create", "follow_symlinks": False}
    fs.put_file(str(link), path, **options)
    assert os.readlink(path) == "local.txt"

    existing = plain_remote_dir + "/file.txt"
    fs.pipe_file(existing, b"data")
    with pytest.raises(asyncssh.SFTPFailure):
        fs.put_file(str(link), existing, **options)
    assert fs.cat_file(existing) == b"data"


def test_put_file_create_progress(fs, remote_dir, tmp_path):
    local = tmp_path / "local.txt"
    local.write_bytes(b"data")
    callback = fsspec.Callback()
    path = remote_dir + "/file.txt"
    fs.put_file(str(local), path, callback=callback, mode="create")
    assert (callback.size, callback.value) == (4, 4)


def test_create_from_directory_leaves_no_file(fs, plain_remote_dir, tmp_path):
    path = plain_remote_dir + "/file.txt"
    with pytest.raises(IsADirectoryError):
        fs.put_file(str(tmp_path), path, mode="create")
    assert not fs.exists(path)


def test_pipe_file_existing_directory(fs, plain_remote_dir, makedirs_calls):
    fs.pipe_file(plain_remote_dir + "/a.txt", b"data")
    assert makedirs_calls == []


def test_pipe_file_missing_directory(fs, plain_remote_dir, makedirs_calls):
    fs.pipe_file(plain_remote_dir + "/dir/sub/a.txt", b"data")
    assert (Path(plain_remote_dir) / "dir/sub/a.txt").read_bytes() == b"data"
    assert makedirs_calls == [plain_remote_dir + "/dir/sub"]


def test_pipe_file_missing_path_error(
    fs, plain_remote_dir, makedirs_calls, monkeypatch
):
    # With SFTP v4 and later, servers can report a missing parent as
    # SFTPNoSuchPath, which the mock server doesn't send
    open_file = SFTPClient.open

    def open(self, path, *args, **kwargs):
        if not makedirs_calls:
            raise SFTPNoSuchPath("No such path")
        return open_file(self, path, *args, **kwargs)

    monkeypatch.setattr(SFTPClient, "open", open)
    fs.pipe_file(plain_remote_dir + "/dir/a.txt", b"data")
    assert (Path(plain_remote_dir) / "dir/a.txt").read_bytes() == b"data"


def test_pipe_file_relative_path(fs, tmp_path, monkeypatch):
    # The mock server resolves relative paths against the current directory
    monkeypatch.chdir(tmp_path)
    fs.pipe_file("a.txt", b"data")
    assert (tmp_path / "a.txt").read_bytes() == b"data"


def test_pipe_file_top_level_path(fs, monkeypatch):
    # The tests can't write to "/", so the file is written to memory
    written = {}

    class File:
        def __init__(self, path):
            self.path = path

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            pass

        async def write(self, data):
            written[self.path] = data

    async def open(self, path, mode):
        return File(path)

    monkeypatch.setattr(SFTPClient, "open", open)
    fs.pipe_file("/a.txt", b"data")
    assert written == {"/a.txt": b"data"}
