import io

from asyncssh.sftp import _MAX_SFTP_REQUESTS
from fsspec.asyn import sync

from sshfs.utils import (
    READ_BLOCK_SIZE,
    WRITE_BLOCK_SIZE,
    _mirror_method,
    wrap_exceptions,
)


class SSHFile(io.IOBase):
    def __init__(
        self, fs, path, mode="rb", block_size=None, max_requests=None, **kwargs
    ):
        self.fs = fs
        self.loop = fs.loop

        if "t" in mode or "b" not in mode:
            raise ValueError(f"Unsupported file mode: {mode}")

        self.path = path
        self.mode = mode
        self.max_requests = max_requests or _MAX_SFTP_REQUESTS

        # The blocksize is often used with constructs like
        # shutil.copyfileobj(src, dst, length=file.blocksize) and since we are
        # using pipelining, we are going to reflect the total size rather than
        # a size of chunk to our limits.
        self.blocksize = (
            None if block_size is None else block_size * self.max_requests
        )

        self.kwargs = kwargs

        self._file = sync(self.loop, self._open_file)
        self._closed = False

        # What readline() has read ahead of the position of this file
        self._ahead = io.BytesIO()
        self._ahead_len = 0

    def _determine_block_size(self, channel):
        # Use the limits reported by the server (limits@openssh.com) to
        # get the best performance. A zero max_packet_len means the
        # server never reported limits and the read/write lengths are
        # asyncssh's synthesized 16 KiB floors -- fall through to the
        # larger defaults below instead of degrading to them.
        limits = getattr(channel, "limits", None)
        if limits and limits.max_packet_len:
            if self.readable():
                return limits.max_read_len
            return limits.max_write_len

        # "The OpenSSH SFTP server will close the connection
        # if it receives a message larger than 256 KB, and
        # limits read requests to returning no more than
        # 64 KB."
        #
        # We are going to use the maximum block_size possible
        # with a 16KB margin (so instead of sending 256 KB data,
        # we'll send 240 KB + headers for write requests)
        return READ_BLOCK_SIZE if self.readable() else WRITE_BLOCK_SIZE

    @wrap_exceptions
    async def _open_file(self):
        # TODO: this needs to keep a reference to the
        # pool as well, otherwise we might broke our
        # guarantee for the hard pool since the file
        # will still be using that channel to perform
        # it's operations but the pool it thinking this
        # channel is freed.
        async with self.fs._pool.get() as channel:
            if self.blocksize is None:
                self.blocksize = (
                    self._determine_block_size(channel) * self.max_requests
                )
            return await channel.open(
                self.path,
                self.mode,
                block_size=self.blocksize // self.max_requests,
                max_requests=self.max_requests,
            )

    _read = _mirror_method("read")
    _seek = _mirror_method("seek")
    _tell = _mirror_method("tell")

    _write = _mirror_method("write")
    fsync = _mirror_method("fsync")
    _truncate = _mirror_method("truncate")

    _close = _mirror_method("close")

    def _drop_ahead(self):
        # Put the remote file back to the position of this one
        ahead = self._ahead_len - self._ahead.tell()
        if ahead:
            self._seek(-ahead, io.SEEK_CUR)
        self._ahead = io.BytesIO()
        self._ahead_len = 0

    def readline(self, size=-1):
        # io.IOBase.readline() sends a request for every byte
        size = -1 if size is None else size
        line = self._ahead.readline(size)
        while len(line) != size and not line.endswith(b"\n"):
            # One request at first, then twice as much as last time, up to what
            # read() sends at once. Parallel requests stay before the end: in
            # a file that is growing, those after it leave gaps of zeros.
            block = self.blocksize // self.max_requests or READ_BLOCK_SIZE
            block = min(block, READ_BLOCK_SIZE)
            ahead = min(2 * self._ahead_len, self.blocksize)
            if ahead > block:
                ahead = min(ahead, (self.size or 0) - self._tell())
            data = self._read(max(ahead, block))
            if not data:
                break
            self._ahead = io.BytesIO(data)
            self._ahead_len = len(data)
            line += self._ahead.readline(size - len(line))
        return line

    def read(self, size=-1):
        ahead = self._ahead_len - self._ahead.tell()
        rest = b""
        if size is None or size < 0:
            rest = self._read()
        elif size > ahead:
            rest = self._read(size - ahead)
        return self._ahead.read(size) + rest

    def seek(self, offset, whence=io.SEEK_SET):
        self._drop_ahead()
        return self._seek(offset, whence)

    def tell(self):
        return self._tell() - self._ahead_len + self._ahead.tell()

    def write(self, data):
        self._drop_ahead()
        return self._write(data)

    def truncate(self, size=None):
        self._drop_ahead()
        return self._truncate(size)

    def readable(self):
        return "r" in self.mode or "+" in self.mode

    def seekable(self):
        return True

    def writable(self):
        return any(x in self.mode for x in ["a", "w", "x", "+"])

    _stat = _mirror_method("stat")

    @property
    def size(self):
        return self._stat().size

    def readinto(self, buffer):
        with memoryview(buffer).cast("B") as view:
            data = self.read(len(view))
            view[: len(data)] = data
            return len(data)

    def close(self):
        if self._closed:
            return None

        self._close()
        self._closed = True
        self._ahead.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()

    @property
    def closed(self):
        return self._closed
