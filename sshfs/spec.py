import asyncio
import errno
import os
import posixpath
import stat
import weakref
from contextlib import AsyncExitStack, suppress
from datetime import UTC, datetime
from functools import partial
from glob import has_magic

import asyncssh
from asyncssh.sftp import (
    SFTPFailure,
    SFTPFileAlreadyExists,
    SFTPFileIsADirectory,
    SFTPOpUnsupported,
)
from fsspec.asyn import (
    AsyncFileSystem,
    FSTimeoutError,
    async_methods,
    sync,
    sync_wrapper,
)
from fsspec.utils import infer_storage_options, stringify_path

from sshfs.file import SSHFile
from sshfs.pools import SFTPSoftChannelPool
from sshfs.utils import (
    READ_BLOCK_SIZE,
    WRITE_BLOCK_SIZE,
    as_progress_handler,
    open_on_channel,
    wrap_exceptions,
)

async_methods.append("_mv")

# Always allocate 2 channels for shell operations
# and the rest (generally 8) for SFTP.
_SHELL_CHANNELS = 2
_DEFAULT_MAX_SESSIONS = 10


def _quote(path):
    """Quote an encoded path as a shell command's file argument."""
    # Without "./", commands read "-r" as an option and "-" as stdin
    if path.startswith(b"-"):
        path = b"./" + path
    return b"'" + path.replace(b"'", b"'\\''") + b"'"


def _escape_tilde(path):
    """Keep a relative path whose first element is a file named "~", as in a
    listing of "", from meaning the home directory."""
    if isinstance(path, str) and (path == "~" or path.startswith("~/")):
        return "./" + path
    return path


class SSHFileSystem(AsyncFileSystem):
    def __init__(
        self,
        host,
        *,
        pool_type=SFTPSoftChannelPool,
        sftp_client_kwargs: dict | None = None,
        **kwargs,
    ):
        """
        Implementation of the SFTP/SSH protocols for the fsspec.

        Parameters
        ----------
        host: str
            SSH host to connect.
        **kwargs: Any
            Any option that will be passed to either the top level
            `AsyncFileSystem` or the `asyncssh.connect`. `timeout`
            limits the initial connection setup.
        pool_type: sshfs.pools.base.BaseSFTPChannelPool
            Pool manager to use (when doing concurrent operations together,
            pool managers offer the flexibility of prioritizing channels
            and deciding which to use).
        sftp_client_kwargs: dict | None
            Options passed to `SSHClientConnection.start_sftp_client`
            (e.g. env, send_env, path_encoding, path_errors,
            sftp_version). path_errors defaults to "surrogateescape".

        Notes
        -----
        Methods called on an existing filesystem instance use its current
        SSH connection. The host, username, and port in string URLs are
        ignored; operations use only the path on the connected server.

        The path in a URL is absolute, as in curl's sftp URLs:
        ``ssh://host/data/file`` is ``/data/file``. A leading ``~`` means the
        home directory, both in URLs (``ssh://host/~/file``) and in relative
        paths (``~/file``), while ``/~/file`` is a file in a directory named
        ``~`` at the root. OpenSSH's sftp and scp resolve URL paths against
        the home directory instead.

        File names that aren't valid UTF-8 are returned as str with
        surrogate escapes, the way ``os.listdir`` returns them, and such a
        str names the same file when it is passed back. For a server whose
        names use another encoding, set ``path_encoding``.

        Bytes paths (and path-likes whose ``__fspath__`` returns bytes) are sent
        to the server unchanged: protocol prefixes are not stripped and trailing
        slashes are kept. With ``sftp_client_kwargs={"path_encoding": None}``,
        paths must be bytes, and only some methods support them.
        """

        super().__init__(self, **kwargs)

        _timeout = kwargs.pop("timeout", None)
        max_sessions = kwargs.pop("max_sessions", _DEFAULT_MAX_SESSIONS)
        if max_sessions <= _SHELL_CHANNELS:
            raise ValueError(
                f"max_sessions must be greater than {_SHELL_CHANNELS}"
            )
        _client_args = kwargs.copy()
        _client_args.setdefault("known_hosts", None)
        sftp_client_kwargs = {
            "path_errors": "surrogateescape",
            **(sftp_client_kwargs or {}),
        }
        # Shell commands encode paths the same way as the SFTP client
        self._path_encoding = (
            sftp_client_kwargs.get("path_encoding") or "utf-8"
        )
        self._path_errors = sftp_client_kwargs["path_errors"]

        self._stack = AsyncExitStack()
        self.active_executors = 0
        self._system = None
        self._client, self._pool = self.connect(
            host,
            pool_type,
            max_sftp_channels=max_sessions - _SHELL_CHANNELS,
            # timeout is consumed by the sync() machinery underneath
            # sync_wrapper, it never reaches _connect
            timeout=_timeout,
            connect_args=_client_args,
            sftp_client_kwargs=sftp_client_kwargs,
        )
        weakref.finalize(
            self, self._finalize, self.loop, self._pool, self._stack
        )

    @classmethod
    def _strip_protocol(cls, path):
        if isinstance(path, list):
            return [cls._strip_protocol(p) for p in path]
        path = stringify_path(path)
        if isinstance(path, bytes):
            return path
        # Remove components such as host and username from path.
        inferred_path = infer_storage_options(path)["path"]
        stripped = super()._strip_protocol(inferred_path)
        # super() collapses a bare "/" to the (empty) root_marker. Restore it
        # only when the caller explicitly supplied the absolute root, so that
        # walk("/") lists from the root while relative paths (and "") still
        # resolve against the home directory.
        if not stripped and inferred_path.startswith("/"):
            return "/"
        # "~" as the first element means the home directory, as in curl's
        # sftp URLs (ssh://host/~/file) and fsspec's local paths (~/file).
        # It becomes ".", which servers resolve to the home directory, so a
        # "~" element left after it stays a file named "~". A plain /~ path
        # is a file named "~" at the root: only a URL's path starts with "/"
        # before the "~".
        relative = (
            stripped.removeprefix("/") if inferred_path != path else stripped
        )
        if relative == "~" or relative.startswith("~/"):
            rest = relative[2:].lstrip("/")
            return posixpath.join(".", rest) if rest else "."
        return stripped

    @staticmethod
    def _get_kwargs_from_urls(urlpath):
        out = infer_storage_options(urlpath)
        out.pop("path", None)
        out.pop("protocol", None)
        return out

    @wrap_exceptions
    async def _connect(
        self,
        host,
        pool_type,
        max_sftp_channels,
        connect_args,
        sftp_client_kwargs,
    ):
        self._client_lock = asyncio.Semaphore(_SHELL_CHANNELS)
        self._system_lock = asyncio.Lock()

        _raw_client = asyncssh.connect(host, **connect_args)
        client = await self._stack.enter_async_context(_raw_client)
        pool = pool_type(
            client,
            max_channels=max_sftp_channels,
            sftp_client_kwargs=sftp_client_kwargs,
        )
        return client, pool

    connect = sync_wrapper(_connect)

    @staticmethod
    def _finalize(loop, pool, stack):
        async def close():
            await pool.close()
            # If an error occurs while the SSHFile is trying to
            # open the native file, then the client might get broken
            # due to partial initialization. We are just going to ignore
            # the errors that arises on the finalization layer
            with suppress(BrokenPipeError):
                await stack.aclose()

        if loop is not None and loop.is_running():
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(close())
                return
            except RuntimeError:
                pass

            try:
                sync(loop, close, timeout=0.1)
                return
            except FSTimeoutError:
                pass

    @property
    def client(self):
        assert self._client is not None
        return self._client

    def _decode_attributes(self, attributes):
        if stat.S_ISDIR(attributes.permissions):
            kind = "directory"
        elif stat.S_ISREG(attributes.permissions):
            kind = "file"
        elif stat.S_ISLNK(attributes.permissions):
            kind = "link"
        else:
            kind = "unknown"

        return {
            "size": attributes.size,
            "type": kind,
            "gid": attributes.gid,
            "uid": attributes.uid,
            "time": (
                datetime.fromtimestamp(attributes.atime, tz=UTC)
                if attributes.atime is not None
                else None
            ),
            "mtime": (
                datetime.fromtimestamp(attributes.mtime, tz=UTC)
                if attributes.mtime is not None
                else None
            ),
            "permissions": attributes.permissions,
        }

    @wrap_exceptions
    async def _info(self, path, **kwargs):
        path = self._strip_protocol(path)
        async with self._pool.get() as channel:
            # "" is the home directory, which servers know as "."
            attributes = await channel.stat(path or ".")

        info = self._decode_attributes(attributes)
        name = path.rstrip("/")
        # The home directory keeps the name "", so it isn't confused with "/"
        if info["type"] == "directory" and path:
            name += "/"
        info["name"] = name
        return info

    @wrap_exceptions
    async def _modified(self, path: str, **kwargs) -> datetime:
        path_info = await self._info(path)
        return path_info["mtime"]

    modified = sync_wrapper(_modified)

    @wrap_exceptions
    async def _mv(self, lpath, rpath, **kwargs):
        lpath = self._strip_protocol(lpath)
        rpath = self._strip_protocol(rpath)
        async with self._pool.get() as channel:
            with suppress(SFTPOpUnsupported):
                return await channel.posix_rename(lpath, rpath)

            # posix_rename is an extension to the SFTP protocol, but plain
            # rename is in the base protocol. Servers refuse it when rpath
            # already exists, which SFTP v3 reports as a generic failure, so
            # those failures fall back to the copy below.
            with suppress(SFTPFailure, SFTPFileAlreadyExists):
                return await channel.rename(lpath, rpath)

        # Copy the file and delete the original. This runs `cp` over SSH,
        # which servers that only allow SFTP reject.
        await self._cp_file(lpath, rpath)
        await self._rm_file(lpath)

    @wrap_exceptions
    async def _put_file(
        self,
        lpath,
        rpath,
        block_size=WRITE_BLOCK_SIZE,
        callback=None,
        mode="overwrite",
        follow_symlinks=True,
        **kwargs,
    ):
        """Upload a local file. With follow_symlinks=False, a symlink is
        copied as a symlink, instead of the file that it points to."""
        rpath = self._strip_protocol(rpath)

        async def put(channel):
            await channel.put(
                lpath,
                rpath,
                block_size=block_size,
                progress_handler=as_progress_handler(callback),
                follow_symlinks=follow_symlinks,
            )

        async def create_symlink(channel):
            try:
                await channel.symlink(os.readlink(lpath), rpath)
            except SFTPFailure as exc:
                # SFTP v3 has no error code for a path that exists
                if await channel.lexists(rpath):
                    raise FileExistsError(
                        errno.EEXIST, os.strerror(errno.EEXIST), rpath
                    ) from exc
                raise

        async def write(remote):
            with open(lpath, "rb") as local:
                if callback:
                    callback.set_size(os.fstat(local.fileno()).st_size)
                while data := local.read(16 * 2**20):
                    await remote.write(data)
                    if callback:
                        callback.relative_update(len(data))

        if mode == "create" and not follow_symlinks and os.path.islink(lpath):
            put = create_symlink
        elif mode == "create":
            put = partial(
                self._create_file, rpath, write, block_size=block_size
            )
        await self._upload(rpath, put)

    @wrap_exceptions
    async def _get_file(
        self, lpath, rpath, block_size=READ_BLOCK_SIZE, callback=None, **kwargs
    ):
        lpath = self._strip_protocol(lpath)
        async with self._pool.get() as channel:
            try:
                await channel.get(
                    lpath,
                    rpath,
                    block_size=block_size,
                    progress_handler=as_progress_handler(callback),
                    follow_symlinks=True,
                )
            except (SFTPFailure, SFTPFileIsADirectory):
                # fsspec's recursive get passes directories too
                if not await channel.isdir(lpath):
                    raise
                os.makedirs(rpath, exist_ok=True)

    @wrap_exceptions
    async def _cp_file(self, lpath, rpath, **kwargs):
        lpath = self._strip_protocol(lpath)
        rpath = self._strip_protocol(rpath)
        await self._execute_with_paths(b"cp", lpath, rpath)

    @wrap_exceptions
    async def _ls(self, path, detail=True, **kwargs):
        path = self._strip_protocol(path)
        async with self._pool.get() as channel:
            # "" is the home directory, which servers know as "."
            file_attrs = await channel.readdir(path or ".")

        infos = []
        for file_attr in file_attrs:
            if file_attr.filename in ["", ".", ".."]:
                continue
            info = self._decode_attributes(file_attr.attrs)
            # A file named "~" in the home directory isn't the home directory
            name = posixpath.join(path, file_attr.filename)
            info["name"] = _escape_tilde(name)
            infos.append(info)

        # TODO: listings cache
        if detail:
            return infos
        else:
            return [info["name"] for info in infos]

    @wrap_exceptions
    async def _mkdir(
        self, path, *, create_parents=True, permissions=511, **kwargs
    ):
        path = self._strip_protocol(path)
        if create_parents:
            return await self._makedirs(
                path, exist_ok=True, permissions=permissions
            )

        attrs = asyncssh.SFTPAttrs(permissions=permissions)
        async with self._pool.get() as channel:
            await channel.mkdir(path, attrs=attrs)

    @wrap_exceptions
    async def _makedirs(
        self, path, *, exist_ok=False, permissions=511, **kwargs
    ):
        path = self._strip_protocol(path)
        # The home directory ("" or ".") and the root always exist. asyncssh
        # would send mkdir(""), which the server rejects.
        if exist_ok and path in ("", ".", "/"):
            return
        attrs = asyncssh.SFTPAttrs(permissions=permissions)
        async with self._pool.get() as channel:
            await channel.makedirs(path, exist_ok=exist_ok, attrs=attrs)

    mkdir = sync_wrapper(_mkdir)
    makedirs = sync_wrapper(_makedirs)

    @wrap_exceptions
    async def _rm_file(self, path, **kwargs):
        path = self._strip_protocol(path)
        async with self._pool.get() as channel:
            await channel.unlink(path)

    @wrap_exceptions
    async def _rmdir(
        self,
        path,
        recursive=False,
        ignore_errors=False,
        on_error=None,
        **kwargs,
    ):
        path = self._strip_protocol(path)
        async with self._pool.get() as channel:
            if recursive:
                await channel.rmtree(
                    path, ignore_errors=ignore_errors, onerror=on_error
                )
            else:
                await channel.rmdir(path)

    rmdir = sync_wrapper(_rmdir)

    async def _rm_targets(self, path, recursive):
        """Return {path: is_dir} for everything that rm(path) deletes."""
        # An existing "photo[1].jpg" is a file name, not a pattern
        if (
            isinstance(path, bytes)
            or not has_magic(path)
            or await self._exists(path)
        ):
            return {path: await self._isdir(path)}

        matches = await self._glob(path, detail=True)
        if not matches:
            raise FileNotFoundError(
                errno.ENOENT, os.strerror(errno.ENOENT), path
            )

        targets = {}
        trees = ()
        for name, info in matches.items():
            # rmtree deletes what is inside a matched directory
            if name.startswith(trees):
                continue
            targets[name] = info["type"] == "directory"
            if recursive and targets[name]:
                trees += (name + "/",)
        return targets

    async def _rm(self, path, recursive=False, **kwargs):
        path = self._strip_protocol(path)
        if isinstance(path, (str, bytes)):
            path = [path]

        targets = {}
        for sub_path in path:
            targets.update(await self._rm_targets(sub_path, recursive))

        coros = []
        for sub_path, is_dir in targets.items():
            if is_dir:
                coro = self._rmdir(sub_path, recursive, **kwargs)
            else:
                coro = self._rm_file(sub_path)
            coros.append(coro)

        await asyncio.gather(*coros)

    @wrap_exceptions
    async def _checksum(self, path):
        path = self._strip_protocol(path)
        try:
            system = await self._get_system()
        except (
            asyncssh.ChannelOpenError,
            asyncssh.ProcessError,
            FileNotFoundError,
        ):
            # Servers that allow only some commands can refuse uname and
            # still run md5sum. wrap_exceptions turns a ProcessError that ends
            # in "No such file or directory" into FileNotFoundError. The
            # failure isn't cached, because it can be temporary.
            system = "Linux"
        if system == "Linux":
            program = b"md5sum"
            part = 0
        elif system == "Darwin":
            program = b"md5"
            part = -1
        else:
            raise ValueError(f"{system!r} doesn't support checksum operation")

        result = await self._execute_with_paths(program, path)

        parts = result.stdout.strip().split()
        assert len(parts) >= 1

        # md5sum starts the line with a backslash when it escapes the name
        checksum = parts[part].removeprefix("\\")
        assert len(checksum) == 32
        return checksum

    @wrap_exceptions
    async def _get_system(self):
        # The server's OS can't change while the filesystem is connected.
        # The lock makes concurrent first calls wait for one uname.
        async with self._system_lock:
            if self._system is None:
                result = await self._execute("uname")
                self._system = result.stdout.strip()
        return self._system

    checksum = sync_wrapper(_checksum)
    get_system = sync_wrapper(_get_system)

    async def _execute(self, *args, **kwargs):
        """Execute a shell command on the host system
        and return the result."""
        kwargs.setdefault("check", True)
        async with self._client_lock:
            return await self.client.run(*args, **kwargs)

    execute = sync_wrapper(_execute)

    async def _execute_with_paths(self, program, *paths):
        """Run a program with remote paths as its arguments."""
        # The paths are encoded the same way as for the SFTP client, before
        # quoting, since some encodings produce quote characters. asyncssh
        # would encode a str command as strict UTF-8 instead.
        paths = [
            p.encode(self._path_encoding, self._path_errors) for p in paths
        ]
        command = b" ".join([program, *map(_quote, paths)])
        # The output can include those names, and failing to decode it
        # strictly closes the SSH connection.
        return await self._execute(command, errors="replace")

    def get_mapper(self, root="", *args, **kwargs):
        """Create a key/value store at root, as in fsspec, where a key named
        "~" is a file and not the home directory.

        A mapper of the home directory ("") is rooted at ".", so its keys
        become ./key paths. ``fsspec.get_mapper("ssh://host")`` builds the
        mapper without this method, so a key named "~" there still means the
        home directory.
        """
        if not self._strip_protocol(root):
            root = "."
        return super().get_mapper(root, *args, **kwargs)

    def _open(self, path, *args, **kwargs):
        path = self._strip_protocol(path)
        return SSHFile(self, path, *args, **kwargs)

    @wrap_exceptions
    async def _cat_file(self, path, **kwargs):
        """Asynchronously fetch the contents of a file"""
        path = self._strip_protocol(path)
        async with self._pool.get() as channel:
            async with channel.open(path, "rb") as f:
                return await f.read()

    @wrap_exceptions
    async def _pipe_file(
        self, path, data, chunksize=50 * 2**20, mode="overwrite", **kwargs
    ):
        """Asynchronously writes the given data to a remote file in chunks."""
        path = self._strip_protocol(path)

        async def write(f):
            for i in range(0, len(data), chunksize):
                chunk = data[i : i + chunksize]
                await f.write(chunk)

        async def pipe(channel):
            async with channel.open(path, "wb") as f:
                await write(f)

        if mode == "create":
            pipe = partial(self._create_file, path, write)
        await self._upload(path, pipe)
        self.invalidate_cache(path)

    async def _create_file(self, path, write, channel, **kwargs):
        """Run write(file) on a new file. If it fails, path is deleted, even
        if another program has replaced the file since."""
        # Shielded, because the server can create the file even if the
        # request is cancelled
        opening = asyncio.ensure_future(
            open_on_channel(channel, path, "xb", **kwargs)
        )
        try:
            # Some servers refuse to open an existing file for writing, so
            # write to the file that is already open
            async with await asyncio.shield(opening) as file:
                await write(file)
        except BaseException:
            with suppress(Exception):
                # Raises if the file isn't ours to delete
                file = await opening
                with suppress(asyncssh.SFTPError):
                    await file.close()
                await channel.unlink(path)
            raise

    async def _upload(self, path, upload):
        """Run upload(channel), creating the parent directories of path
        only if it fails because they're missing."""
        try:
            async with self._pool.get() as channel:
                return await upload(channel)
        except (asyncssh.SFTPNoSuchFile, asyncssh.SFTPNoSuchPath):
            # Servers report a missing parent as either, depending on the
            # SFTP version. "" and "." mean the parent is the root or the home
            # directory, which exist, so a missing parent isn't the problem.
            if (parent := self._parent(path)) in ("", "."):
                raise
        await self._makedirs(parent, exist_ok=True)
        async with self._pool.get() as channel:
            return await upload(channel)
