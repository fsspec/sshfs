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

        # What readline() has read and not returned yet is _ahead[_ahead_pos:]:
        # the position of the remote file is at its end
        self._ahead = b""
        self._ahead_pos = 0
        self._ahead_size = self.blocksize // self.max_requests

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
        ahead = len(self._ahead) - self._ahead_pos
        if ahead:
            self._seek(-ahead, io.SEEK_CUR)
        self._ahead = b""
        self._ahead_pos = 0

    def read(self, size=-1):
        ahead = len(self._ahead) - self._ahead_pos
        if not ahead:
            return self._read(size)

        if size is None or size < 0:
            end = len(self._ahead)
            rest = self._read()
        else:
            end = self._ahead_pos + min(size, ahead)
            rest = self._read(size - ahead) if size > ahead else b""

        data = self._ahead[self._ahead_pos : end] + rest
        self._ahead_pos = end
        return data

    def readline(self, size=-1):
        # io.IOBase.readline() sends a request for every byte
        left = None if size is None or size < 0 else size
        parts = []
        while left != 0:
            if self._ahead_pos == len(self._ahead):
                self._ahead = self._read(self._ahead_size)
                self._ahead_pos = 0
                if not self._ahead:
                    break

                # A single request for the first lines, and as many at once
                # as read() sends for a long file
                self._ahead_size = min(2 * self._ahead_size, self.blocksize)

            start = self._ahead_pos
            end = self._ahead.find(b"\n", start) + 1 or len(self._ahead)
            if left is not None:
                end = min(end, start + left)
                left -= end - start

            self._ahead_pos = end
            parts.append(self._ahead[start:end])
            if parts[-1].endswith(b"\n"):
                break

        return b"".join(parts)

    def seek(self, offset, whence=io.SEEK_SET):
        self._drop_ahead()
        return self._seek(offset, whence)

    def tell(self):
        return self._tell() - (len(self._ahead) - self._ahead_pos)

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
        return any(x in self.mode for x in ["a", "w", "+"])

    def close(self):
        if self._closed:
            return None

        self._close()
        self._closed = True
        self._ahead = b""
        self._ahead_pos = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()

    @property
    def closed(self):
        return self._closed
