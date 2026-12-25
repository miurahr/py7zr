#!/usr/bin/env python
#
#    Pure python p7zr implementation
#    Copyright (C) 2019-2024 Hiroshi Miura
#
#    This library is free software; you can redistribute it and/or
#    modify it under the terms of the GNU Lesser General Public
#    License as published by the Free Software Foundation; either
#    version 2.1 of the License, or (at your option) any later version.
#
#    This library is distributed in the hope that it will be useful,
#    but WITHOUT ANY WARRANTY; without even the implied warranty of
#    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
#    Lesser General Public License for more details.
#
#    You should have received a copy of the GNU Lesser General Public
#    License along with this library; if not, write to the Free Software
#    Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301  USA
import hashlib
import io
from abc import ABC, abstractmethod


class Py7zIO(ABC):
    """Abstract binary stream that receives one extracted archive member.

    Objects of this type are created by a :class:`WriterFactory` passed as
    ``factory`` to :meth:`py7zr.SevenZipFile.extract` or
    :meth:`py7zr.SevenZipFile.extractall`. The interface is similar to
    :class:`typing.BinaryIO` with an additional :meth:`size` method.

    For each member, extraction calls :meth:`write` for every chunk of data
    (not at all when the member is empty), then ``seek(0)``, then :meth:`close`.
    When extraction of the member fails, the last two calls are not made.
    :meth:`read`, :meth:`flush` and :meth:`size` are not called by extraction;
    they are there for your own code to use on the object.

    py7zr may extract members in worker threads, so implementations should
    be thread-safe.
    """

    @abstractmethod
    def write(self, s: bytes | bytearray) -> int:
        """Receive the next chunk of the member's data.

        Called repeatedly while the member is decompressed; append *s* to
        whatever was written before.

        :return: The number of bytes written.
        """
        pass

    @abstractmethod
    def read(self, size: int | None = None) -> bytes:
        """Return up to *size* bytes, or all remaining data when *size* is ``None``.

        Not called by extraction.
        """
        pass

    @abstractmethod
    def seek(self, offset: int, whence: int = 0) -> int:
        """Change the stream position, as :meth:`io.IOBase.seek`.

        Extraction only calls ``seek(0)``, after the member's last :meth:`write`,
        so that the data can be read back from the start. If the object has a
        ``seekable()`` method that returns ``False``, this call is skipped.

        :return: The new absolute position.
        """
        pass

    @abstractmethod
    def flush(self) -> None:
        """Flush buffered data, if any. Not called by extraction."""
        pass

    @abstractmethod
    def size(self) -> int:
        """Return the number of bytes written so far. Not called by extraction."""
        pass

    def close(self) -> None:
        """Called by py7zr when decompression of an individual archive
        member completes. Override to release per-file resources or to
        process the just-decompressed payload before py7zr moves on to
        the next file. Default implementation is a no-op for backward
        compatibility with subclasses written before this hook existed."""
        return None


class HashIO(Py7zIO):
    def __init__(self, filename):
        self.filename = filename
        self.hash = hashlib.sha256()
        self._size: int = 0

    def write(self, s: bytes | bytearray) -> int:
        self._size += len(s)
        self.hash.update(s)
        return len(s)

    def read(self, length: int | None = None) -> bytes:
        return self.hash.digest()

    def seek(self, offset: int, whence: int = 0) -> int:
        return 0

    def flush(self) -> None:
        pass

    def size(self) -> int:
        return self._size


class Py7zBytesIO(Py7zIO):
    def __init__(self, filename: str, limit: int):
        self.filename = filename
        self.limit = limit
        self._buffer = io.BytesIO()

    def write(self, s: bytes | bytearray) -> int:
        if self.size() < self.limit:
            return self._buffer.write(s)
        else:
            return 0

    def read(self, size: int | None = None) -> bytes:
        return self._buffer.read(size)

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._buffer.seek(offset, whence)

    def flush(self) -> None:
        return self._buffer.flush()

    def size(self) -> int:
        current_pos = self._buffer.tell()
        self._buffer.seek(0, io.SEEK_END)
        size = self._buffer.tell()
        self._buffer.seek(current_pos)
        return size


class WriterFactory(ABC):
    """Abstract factory that creates a :class:`Py7zIO` object for each extracted member.

    Pass an instance as ``factory`` to :meth:`py7zr.SevenZipFile.extract` or
    :meth:`py7zr.SevenZipFile.extractall` to receive member data in memory or
    stream it elsewhere instead of writing files to disk.
    See :ref:`advanced_usage` for examples.
    """

    @abstractmethod
    def create(self, filename: str) -> Py7zIO:
        """Return a new :class:`Py7zIO` object that will receive the member *filename*.

        :param filename: The member's output path, using ``/`` as separator.
            Directories and special files are skipped, so this is only called
            for regular files and symbolic links.
        """
        pass

    def create_symlink(self, filename: str, target: str) -> None:
        """Handle the symbolic link member *filename*, which points to *target*.

        Overriding this method is optional. When it is not overridden,
        :meth:`create` is called for symbolic links too, and the link target is
        written to the returned object as if it were file data.

        A link that points outside of the output directory, or whose target is
        longer than any path can be, is rejected with
        :class:`py7zr.Bad7zFile` before this method is called. Links extracted
        earlier are followed in that check only when they exist on disk at
        their *filename*, so check *target* yourself if you create the links
        somewhere else.

        :param filename: The member's output path, using ``/`` as separator.
        :param target: The link target as stored in the archive, usually
            relative to the directory of *filename*.
        """
        raise NotImplementedError


class HashIOFactory(WriterFactory):
    def __init__(self):
        self.products = {}

    def create(self, filename: str) -> Py7zIO:
        product = HashIO(filename)
        self.products[filename] = product
        return product

    def get(self, filename: str) -> Py7zIO:
        return self.products[filename]


class BytesIOFactory(WriterFactory):
    def __init__(self, limit: int):
        self.limit = limit
        self.products: dict[str, Py7zBytesIO] = {}

    def create(self, filename: str) -> Py7zIO:
        product = Py7zBytesIO(filename, self.limit)
        self.products[filename] = product
        return product

    def get(self, filename):
        return self.products[filename]


class NullIOFactory(WriterFactory):
    def __init__(self):
        pass

    def create(self, filename: str) -> Py7zIO:
        return NullIO()


class MemIO:
    """pathlib.Path-like IO class to write memory"""

    def __init__(self, fname: str, factory: WriterFactory):
        self._buf: Py7zIO | None = None
        self._closed = True
        self.fname = fname
        self.factory = factory

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def name(self) -> str:
        return self.fname

    @property
    def closed(self) -> bool:
        return self._closed

    def size(self) -> int:
        return self.__sizeof__()

    def __sizeof__(self) -> int:
        if self._buf is None:
            return -1
        return self._buf.size()

    def flush(self) -> None:
        if self._buf is not None:
            self._buf.flush()

    def write(self, s: bytes | bytearray) -> int:
        if self._buf is None:
            return -1
        return self._buf.write(s)

    def read(self, length: int | None = None) -> bytes:
        if self._buf is None:
            return b""
        if length is not None:
            return self._buf.read(length)
        else:
            return self._buf.read()

    def close(self) -> None:
        self._closed = True
        if self._buf is not None:
            # The rewind exists so that seekable factory products (e.g.
            # BytesIOFactory) can be read back after extraction.  A non-seekable
            # destination (such as zipfile.ZipFile.open, see issue #703) cannot
            # be rewound and must not be asked to.
            if getattr(self._buf, "seekable", lambda: True)():
                self._buf.seek(0)
            self._buf.close()

    def seek(self, offset: int, whence: int = 0) -> int:
        if self._buf is None:
            return -1
        return self._buf.seek(offset, whence)

    def open(self, mode: str = "w"):
        self._mode = mode
        self._closed = False
        if self._buf is None:
            self._buf = self.factory.create(self.fname)
        else:
            self._buf.seek(0)
        return self

    @property
    def supports_symlink(self) -> bool:
        """True if the factory overrides :meth:`WriterFactory.create_symlink`."""
        method = getattr(type(self.factory), "create_symlink", None)
        return method is not None and method is not WriterFactory.create_symlink

    def symlink_to(self, target: str) -> None:
        self.factory.create_symlink(self.fname, target)

    @property
    def parent(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is None:
            self.close()
        else:
            # extraction failed (e.g. CRC or decompression error); do not
            # signal completion through Py7zIO.close()
            self._closed = True


class NullIO(Py7zIO):
    """pathlib.Path-like IO class of /dev/null"""

    def __init__(self):
        pass

    def write(self, data):
        return len(data)

    def read(self, length=None):
        if length is not None:
            return bytes(length)
        else:
            return b""

    def close(self):
        pass

    def flush(self):
        pass

    def open(self, mode=None):
        return self

    @property
    def parent(self):
        return self

    def mkdir(self):
        return None

    def seek(self, offset: int, whence: int = 0) -> int:
        return offset

    def size(self):
        return 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        pass


class BufferOverflow(Exception):
    pass


class Buffer:
    def __init__(self, size: int = 16):
        self._buf = bytearray(size)
        self._buflen = 0
        self.view = memoryview(self._buf[0:0])

    def add(self, data: bytes | bytearray | memoryview):
        length = len(data)
        self._buf[self._buflen :] = data
        self._buflen += length
        self.view = memoryview(self._buf[0 : self._buflen])

    def reset(self) -> None:
        self._buflen = 0
        self.view = memoryview(self._buf[0:0])

    def set(self, data: bytes | bytearray | memoryview) -> None:
        length = len(data)
        self._buf[0:] = data
        self._buflen = length
        self.view = memoryview(self._buf[0:length])

    def get(self) -> bytearray:
        val = self._buf[: self._buflen]
        self.reset()
        return val

    def __len__(self) -> int:
        return self._buflen

    def __bytes__(self):
        return bytes(self._buf[0 : self._buflen])
