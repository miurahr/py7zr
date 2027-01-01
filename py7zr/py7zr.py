#!/usr/bin/python -u
#
# p7zr library
#
# Copyright (c) 2019-2026 Hiroshi Miura <miurahr@linux.com>
# Copyright (c) 2004-2015 by Joachim Bauch, mail@joachim-bauch.de
# 7-Zip Copyright (C) 1999-2010 Igor Pavlov
# LZMA SDK Copyright (C) 1999-2010 Igor Pavlov
#
# This library is free software; you can redistribute it and/or
# modify it under the terms of the GNU Lesser General Public
# License as published by the Free Software Foundation; either
# version 2.1 of the License, or (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public
# License along with this library; if not, write to the Free Software
# Foundation, Inc., 59 Temple Place, Suite 330, Boston, MA  02111-1307  USA
#
#
"""Read 7zip format archives."""

from __future__ import annotations

import collections.abc
import contextlib
import datetime
import errno
import functools
import io
import os
import pathlib
import queue
import re
import stat
import sys
import time
from collections.abc import Collection
from dataclasses import dataclass
from multiprocessing import Process
from shutil import ReadError
from threading import Thread
from typing import IO, TYPE_CHECKING, Any, BinaryIO, Protocol, Tuple, TypedDict

import multivolumefile

from py7zr.archiveinfo import Folder, Header, SignatureHeader
from py7zr.callbacks import ArchiveCallback, ExtractCallback
from py7zr.compressor import SupportedMethods, get_methods_names
from py7zr.exceptions import (
    AbsolutePathError,
    Bad7zFile,
    CrcError,
    DecompressionBombError,
    DecompressionError,
    InternalError,
    PasswordRequired,
    UnsupportedCompressionMethodError,
)
from py7zr.helpers import (
    ArchiveTimestamp,
    calculate_crc32,
    check_archive_path,
    filetime_to_dt,
    get_sanitized_output_path,
    is_path_valid,
    readlink,
    remove_trailing_slash,
)
from py7zr.io import MemIO, NullIO, WriterFactory
from py7zr.member import FILE_ATTRIBUTE_UNIX_EXTENSION, MemberType
from py7zr.properties import DEFAULT_FILTERS, FILTER_DEFLATE64, MAGIC_7Z, get_default_blocksize, get_memory_limit

if TYPE_CHECKING:
    from typing_extensions import NotRequired

if sys.platform.startswith("win"):
    import _winapi

# Windows allows 32767 UTF-16 units in a path, which is at most 98301 bytes in UTF-8. Other systems allow less.
MAX_SYMLINK_TARGET = 98301


class SupportsReadAndSeek(Protocol):
    def read(self, n: int = -1) -> bytes: ...
    def seek(self, offset: int, whence: int = 0) -> int: ...


class FileInfoDict(TypedDict):
    """
    File information dictionary structure for archive members.
    Contains filesystem metadata, timestamps, and platform-specific attributes.
    """

    # Core fields (always present)
    origin: pathlib.Path | None
    filename: str
    creationtime: ArchiveTimestamp
    lastwritetime: ArchiveTimestamp
    lastaccesstime: ArchiveTimestamp

    # Optional fields
    emptystream: NotRequired[bool]
    attributes: NotRequired[int]
    uncompressed: NotRequired[int]
    data: NotRequired[IO[Any]]
    readonly: NotRequired[bool]
    posix_mode: NotRequired[int | None]
    archivable: NotRequired[bool]
    is_directory: NotRequired[bool]


class ArchiveFile:
    """Represent each files metadata inside archive file.
    It holds file properties; filename, permissions, and type whether
    it is directory, link or normal file.

    Instances of the :class:`ArchiveFile` class are returned by iterating the ``files`` attribute of
    :class:`SevenZipFile` objects.
    Each object stores information about a single member of the 7z archive.
    Most users use :meth:`py7zr.SevenZipFile.extractall` instead.

    The class also hold an archive parameter where file is exist in
    archive file folder(container)."""

    def __init__(self, id: int, file_info: FileInfoDict) -> None:
        self.id = id
        self._file_info = file_info

    def file_properties(self) -> FileInfoDict:
        """Return file properties as a hash object. Following keys are included: 'readonly', 'is_directory',
        'posix_mode', 'archivable', 'emptystream', 'filename', 'creationtime', 'lastaccesstime',
        'lastwritetime', 'attributes'
        """
        properties = self._file_info
        if properties is not None:
            properties["readonly"] = self.readonly
            properties["posix_mode"] = self.posix_mode
            properties["archivable"] = self.archivable
            properties["is_directory"] = self.is_directory
        return properties

    def _get_property(self, key: str) -> Any:
        return self._file_info.get(key)

    @property
    def origin(self) -> pathlib.Path:
        return self._get_property("origin")

    @property
    def folder(self) -> Folder:
        return self._get_property("folder")

    @property
    def filename(self) -> str:
        """return filename of archive file."""
        return self._get_property("filename")

    @property
    def emptystream(self) -> bool:
        """True if file is empty(0-byte file), otherwise False"""
        return self._get_property("emptystream")

    @property
    def uncompressed(self) -> int:
        return self._get_property("uncompressed")

    @property
    def compressed(self) -> int | None:
        """Compressed size"""
        return self._get_property("compressed")

    @property
    def crc32(self) -> int | None:
        """CRC of archived file(optional)"""
        return self._get_property("digest")

    def _test_attribute(self, target_bit: int) -> bool:
        attributes = self._get_property("attributes")
        if attributes is None:
            return False
        return attributes & target_bit == target_bit

    @property
    def archivable(self) -> bool:
        """File has a Windows `archive` flag."""
        if hasattr(stat, "FILE_ATTRIBUTE_ARCHIVE"):
            return self._test_attribute(getattr(stat, "FILE_ATTRIBUTE_ARCHIVE"))
        return False

    @property
    def is_directory(self) -> bool:
        """True if file is a directory, otherwise False."""
        if hasattr(stat, "FILE_ATTRIBUTE_DIRECTORY"):
            return self._test_attribute(getattr(stat, "FILE_ATTRIBUTE_DIRECTORY"))
        return False

    @property
    def is_file(self) -> bool:
        e = self._get_unix_extension()
        if e is not None:
            return stat.S_ISREG(e)
        return not (self.is_directory or self.is_symlink or self.is_junction or self.is_socket)

    @property
    def readonly(self) -> bool:
        """True if file is readonly, otherwise False."""
        if hasattr(stat, "FILE_ATTRIBUTE_READONLY"):
            return self._test_attribute(getattr(stat, "FILE_ATTRIBUTE_READONLY"))
        return False

    def _get_unix_extension(self) -> int | None:
        attributes = self._get_property("attributes")
        if self._test_attribute(FILE_ATTRIBUTE_UNIX_EXTENSION):
            return attributes >> 16
        return None

    def data(self) -> BinaryIO | None:
        return self._get_property("data")

    def has_strdata(self) -> bool:
        """True if file content is set by writestr() method otherwise False."""
        return "data" in self._file_info

    @property
    def is_symlink(self) -> bool:
        """True if file is a symbolic link, otherwise False."""
        e = self._get_unix_extension()
        if e is not None:
            return stat.S_ISLNK(e)
        if hasattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT"):
            return self._test_attribute(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT"))
        return False

    @property
    def is_junction(self) -> bool:
        """True if file is a junction/reparse point on windows, otherwise False."""
        if hasattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT"):
            return self._test_attribute(
                getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT") | getattr(stat, "FILE_ATTRIBUTE_DIRECTORY")
            )
        return False

    @property
    def is_socket(self) -> bool:
        """True if file is a socket, otherwise False."""
        e = self._get_unix_extension()
        if e is not None:
            return stat.S_ISSOCK(e)
        return False

    @property
    def lastwritetime(self) -> ArchiveTimestamp | None:
        """Return last written timestamp of a file."""
        return self._get_property("lastwritetime")

    @property
    def posix_mode(self) -> int | None:
        """
        posix mode when a member has a unix extension property, or None
        :return: Return file stat mode can be set by os.chmod()
        """
        e = self._get_unix_extension()
        if e is not None:
            return stat.S_IMODE(e)
        return None

    @property
    def st_fmt(self) -> int | None:
        """
        :return: Return the portion of the file mode that describes the file type
        """
        e = self._get_unix_extension()
        if e is not None:
            return stat.S_IFMT(e)
        return None


class ArchiveFileList(collections.abc.Iterable[ArchiveFile]):
    """Iterable container of ArchiveFile."""

    def __init__(self, offset: int = 0):
        self.files_list: list[FileInfoDict] = []
        self.index = 0
        self.offset = offset

    def append(self, file_info: FileInfoDict) -> None:
        self.files_list.append(file_info)

    def __len__(self) -> int:
        return len(self.files_list)

    def __iter__(self) -> ArchiveFileListIterator:
        return ArchiveFileListIterator(self)

    def __getitem__(self, index: int) -> ArchiveFile:
        if index > len(self.files_list):
            raise IndexError
        if index < 0:
            raise IndexError
        res = ArchiveFile(index + self.offset, self.files_list[index])
        return res


class ArchiveFileListIterator(collections.abc.Iterator[ArchiveFile]):
    def __init__(self, archive_file_list: ArchiveFileList):
        self._archive_file_list = archive_file_list
        self._index = 0

    def __next__(self) -> ArchiveFile:
        if self._index == len(self._archive_file_list):
            raise StopIteration
        res = self._archive_file_list[self._index]
        self._index += 1
        return res


# ------------------
# Exported Classes
# ------------------
@dataclass
class ArchiveInfo:
    """Hold archive metadata returned by the ``archiveinfo()`` method.

    This dataclass contains summary information about a 7z archive,
    including file paths, compression methods, block counts, and sizes.

    :ivar filename: The filename of the 7z archive, or ``None`` when the
        archive is opened from a file-like object.
    :ivar stat: The ``os.stat_result`` of the archive file, or ``None``
        when the archive is opened from a file-like object.
    :ivar header_size: The total size of the archive headers in bytes.
    :ivar method_names: A list of compression method names used in the
        archive. Unsupported methods are marked with an asterisk (``*``).
    :ivar solid: ``True`` if the archive uses solid compression.
    :ivar blocks: The number of compression blocks in the archive.
    :ivar uncompressed: The total uncompressed size of all files in the
        archive in bytes.
    """

    filename: str
    stat: os.stat_result
    header_size: int
    method_names: list[str]
    solid: bool
    blocks: int
    uncompressed: int


@dataclass
class FileInfo:
    """Hold information about one archive member.

    Instances are returned by :meth:`SevenZipFile.list` and
    :meth:`SevenZipFile.getinfo`.

    :ivar filename: The member name in the archive, using ``/`` as separator.
    :ivar compressed: The compressed size in bytes, or ``None`` when the member
        shares a solid block with other members and its own compressed size
        is not known.
    :ivar uncompressed: The uncompressed size in bytes.
    :ivar archivable: ``True`` when the archive attribute bit is set.
    :ivar is_directory: ``True`` when the member is a directory.
    :ivar is_file: ``True`` when the member is a regular file.
    :ivar is_symlink: ``True`` when the member is a symbolic link.
    :ivar creationtime: The member's **last write (modification) time** as a
        :class:`datetime.datetime`, or ``None`` when no timestamp is stored.
        The field name is kept for backward compatibility.
    :ivar crc32: The CRC32 checksum of the uncompressed data, or ``None``.

    At most one of ``is_directory``, ``is_file`` and ``is_symlink`` is
    ``True``; all are ``False`` for special members such as junctions or
    sockets.
    """

    filename: str
    compressed: int | None
    uncompressed: int
    archivable: bool
    is_directory: bool
    is_file: bool
    is_symlink: bool
    creationtime: datetime.datetime | None
    crc32: int | None

    def __post_init__(self) -> None:
        # Prevent ambiguous file type states.
        # A file can't simultaneously be a directory, a regular file, or a symlink,
        # but it’s allowed to be none of these (e.g., a junction or a socket).
        flags = self.is_directory + self.is_file + self.is_symlink
        if flags > 1:
            raise ValueError(
                f"At most one of is_directory, is_file, or is_symlink can be True; "
                f"got is_directory={self.is_directory}, is_file={self.is_file}, is_symlink={self.is_symlink}"
            )


class SevenZipFile(contextlib.AbstractContextManager):
    """Provide an interface to 7z archives for reading, writing, and extracting.

    SevenZipFile supports four operation modes: read ('r'), write ('w'),
    exclusive create ('x'), and append ('a'). It implements the context
    manager protocol so that archives are properly closed after use.

    :param file: Path to the archive file or a file-like object.
    :param mode: Operation mode: 'r' for reading, 'w' for writing,
        'x' for exclusive creation, 'a' for appending.
    :param filters: Compression filter chain configuration. When ``None``,
        default filters are used automatically.
    :param dereference: When ``True``, follow symbolic links and store
        the link target content instead of the link itself.
    :param password: Password for encrypted archives. Required when
        reading an encrypted archive or when writing with encryption filters.
    :param header_encryption: When ``True``, encrypt the archive header
        to hide file names and sizes.
    :param blocksize: Internal read block size in bytes. When ``None``,
        a default size is used.
    :param mp: When ``True``, use multiprocessing for parallel extraction
        on non-encrypted archives.
    :param max_extract_size: Upper bound on the total extracted data size
        in bytes. When the limit is exceeded, extraction stops with an error.

    **Attributes**

    The following instance attributes are available after construction.
    Only ``filename``, ``mode`` and ``files`` are part of the stable public
    API; the others reflect implementation details and may change.

    :ivar fp: The underlying file object for the archive.
    :ivar mode: The current operation mode ('r', 'w', 'x', or 'a').
    :ivar filename: The path of the archive file, or ``None`` when a
        file-like object was passed.
    :ivar files: An ``ArchiveFileList`` containing the archive members.
    :ivar header: The parsed ``Header`` object describing the archive
        structure, or ``None`` for an empty archive.
    :ivar sig_header: The ``SignatureHeader`` object with magic number,
        version, and CRC information.
    :ivar afterheader: File position immediately after the signature header.
    :ivar pack_data_start: File position where pack data begins, calculated
        as ``afterheader + packpos``. Used for all pack data positioning.
    :ivar password_protected: ``True`` when the archive contains encrypted
        content.
    :ivar mp: ``True`` when multiprocessing extraction is enabled.
    :ivar dereference: ``True`` when symbolic links are followed.
    :ivar max_extract_size: Maximum allowed extracted data size in bytes.
    :ivar encoded_header_mode: ``True`` when the header is stored in
        compressed form.
    :ivar header_encryption: ``True`` when the header is encrypted.

    **Pack data positioning**

    The 7z format defines ``PackPos`` in the Pack Information section as
    an offset from the end of the signature header to the start of pack
    data. The pack data start position is calculated once when reading
    the archive header and stored as ``pack_data_start``:

    * When ``header.main_streams`` exists, it equals
      ``afterheader + packpos``.
    * When ``header.main_streams`` is ``None`` (e.g., empty archives),
      it equals ``afterheader``.

    This value is used consistently for Worker creation, file pointer
    positioning in ``reset()``, ``test()``, and ``testzip()``, and
    source position tracking. For newly created archives, ``packpos``
    is always 0, so ``pack_data_start`` equals ``afterheader``.

    **Limitations**

    * Deflate64 is not available on PyPy.
    * Socket files stored in archives are not extracted.
    * When duplicate file names exist in an archive, the first member
      keeps its original name and subsequent duplicates receive
      incrementing numeric suffixes, such as ``file.txt_0``.
    * Multiprocessing extraction is disabled for password-protected
      archives and when a file-like object is passed instead of a path.
    """

    def __init__(
        self,
        file: IO[bytes] | str | pathlib.Path,
        mode: str = "r",
        *,
        filters: list[dict[str, int]] | None = None,
        dereference: bool = False,
        password: str | None = None,
        header_encryption: bool = False,
        blocksize: int | None = None,
        mp: bool = False,
        max_extract_size: int | None = None,
    ) -> None:
        # check invalid mode.
        if mode not in ("r", "w", "x", "a"):
            raise ValueError("SevenZipFile requires mode 'r', 'w', 'x', or 'a'")
        self.fp: IO[bytes]
        self.mp = mp
        self.password_protected = password is not None
        self.max_extract_size = max_extract_size
        if blocksize:
            self._block_size = blocksize
        else:
            self._block_size = get_default_blocksize()

        # https://github.com/python/cpython/blob/b5e142ba7c2063efe9bb8065c3b0bad33e2a9afa/Lib/zipfile/__init__.py#L1350
        # Check if we were passed a file-like object or not
        if isinstance(file, os.PathLike):
            file = os.fspath(file)
        if isinstance(file, str):
            # No, it's a filename
            self._filePassed = False
            self.filename: str | None = file
            modeDict = {
                "r": "rb",
                "w": "w+b",
                "x": "x+b",
                "a": "r+b",
                "r+b": "w+b",
                "w+b": "wb",
                "x+b": "xb",
            }
            filemode = modeDict[mode]

            while True:
                try:
                    self.fp = open(file, filemode)
                except OSError as e:
                    # Append mode creates the file only when it is missing. Any other error
                    # (e.g. a file that is not readable) must not fall back to "w+b"/"wb",
                    # which would truncate the existing file.
                    if mode == "a" and filemode == "r+b" and not isinstance(e, FileNotFoundError):
                        raise
                    if filemode in modeDict:
                        filemode = modeDict[filemode]
                        continue
                    raise
                break
            self.mode = mode
        elif isinstance(file, multivolumefile.MultiVolume):
            self._filePassed = True
            self.fp = file
            self.filename = None
            self.mode = mode  # noqa
        elif isinstance(file, io.IOBase):
            self._filePassed = True
            self.fp = file
            self.filename = getattr(file, "name", None)  # type: ignore
            self.mode = mode  # noqa
        else:
            raise TypeError(f"invalid file: {type(file)}")
        self.encoded_header_mode = True
        self.header_encryption = header_encryption
        self._append_backup: list[tuple[int, bytes]] = []
        try:
            if mode == "r":
                self._real_get_contents(password)
                self.fp.seek(self.pack_data_start)  # seek into start of payload and prepare worker to extract
                self.worker = Worker(self.files, self.pack_data_start, self.header, self.mp, self.max_extract_size)
            elif mode == "w":
                self._prepare_write(filters, password)
            elif mode == "x":
                self._prepare_write(filters, password)
            elif mode == "a":
                try:
                    # Append if it's an existing 7zip file
                    self._real_get_contents(password)
                    self._prepare_append(filters, password)
                except Bad7zFile:
                    # Only an empty file (or a missing one, which was created empty above)
                    # becomes a new archive. Writing over any other file would destroy it.
                    if not self._is_empty_file():
                        raise
                    self._prepare_write(filters, password)
            else:
                raise ValueError("Mode must be 'r', 'w', 'x', or 'a'")  # never come here
        except Exception as e:
            self._fpclose()
            raise e
        self.dereference = dereference
        self.reporterd: Thread | None = None
        self.q: queue.Queue[Any] = queue.Queue()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is not None and self.worker._archive_failed:
            # Closing a failed output must not replace the original write error.
            with contextlib.suppress(Exception):
                self.close()
        else:
            self.close()

    def _is_empty_file(self) -> bool:
        """True when self.fp holds no data. A write-only handle (e.g. a new MultiVolume) counts as empty.

        Any other error is raised: an existing file must never be treated as empty and overwritten.
        """
        self.fp.seek(0)
        try:
            empty = self.fp.read(1) == b""
        except io.UnsupportedOperation:
            return True
        self.fp.seek(0)
        return empty

    def _fpclose(self) -> None:
        if not self._filePassed:
            self.fp.close()

    def _real_get_contents(self, password) -> None:
        if not self._check_7zfile(self.fp):
            raise Bad7zFile("not a 7z file")
        self.sig_header = SignatureHeader.retrieve(self.fp)  # type: ignore[arg-type]
        self.afterheader: int = self.fp.tell()
        self.fp.seek(self.sig_header.nextheaderofs, os.SEEK_CUR)
        # read() pre-allocates what it is asked for, so refuse a declared header
        # size that the file cannot hold before reading rather than after.
        header_start = self.fp.tell()
        file_size = self.fp.seek(0, os.SEEK_END)
        self.fp.seek(header_start, os.SEEK_SET)
        if self.sig_header.nextheadersize > file_size - header_start:
            raise Bad7zFile("next header size %d exceeds the archive size" % self.sig_header.nextheadersize)
        buffer = io.BytesIO(self.fp.read(self.sig_header.nextheadersize))
        if self.sig_header.nextheadercrc != calculate_crc32(buffer.getvalue()):
            raise Bad7zFile("invalid header data")
        header = Header.retrieve(self.fp, buffer, self.afterheader, password)  # type: ignore[arg-type]
        if header is None:
            self.pack_data_start = self.afterheader
            return
        header.size += 32 + self.sig_header.nextheadersize
        self.header = header
        # Calculate pack data start position once
        if self.header.main_streams is not None:
            self.pack_data_start = self.afterheader + self.header.main_streams.packinfo.packpos
        else:
            self.pack_data_start = self.afterheader
        buffer.close()
        self.files = ArchiveFileList()
        if getattr(self.header, "files_info", None) is None:
            return
        # Initialize references for convenience
        if hasattr(self.header, "main_streams") and self.header.main_streams is not None:
            folders = self.header.main_streams.unpackinfo.folders
            for folder in folders:
                folder.password = password
            packinfo = self.header.main_streams.packinfo
            packsizes = packinfo.packsizes
            subinfo = self.header.main_streams.substreamsinfo
            if subinfo is not None and subinfo.unpacksizes is not None:
                unpacksizes = subinfo.unpacksizes
            else:
                unpacksizes = [x.unpacksizes[-1] for x in folders]
        else:
            subinfo = None
            folders = None
            packinfo = None
            packsizes = []
            unpacksizes = [0]

        pstat = self.ParseStatus()
        pstat.src_pos = self.pack_data_start
        file_in_solid = 0

        for file_id, file_info in enumerate(self.header.files_info.files):
            if not file_info["emptystream"] and folders is not None:
                folder = folders[pstat.folder]
                numinstreams = max([coder.get("numinstreams", 1) for coder in folder.coders])
                maxsize, compressed, uncompressed, packsize, solid = self._get_fileinfo_sizes(
                    pstat, subinfo, packinfo, folder, packsizes, unpacksizes, file_in_solid, numinstreams
                )
                pstat.input += 1
                folder.solid = solid
                file_info["folder"] = folder
                file_info["maxsize"] = maxsize
                file_info["compressed"] = compressed
                file_info["uncompressed"] = uncompressed
                file_info["packsizes"] = packsize
                if subinfo.digestsdefined[pstat.outstreams]:
                    file_info["digest"] = subinfo.digests[pstat.outstreams]
                if folder is None:
                    pstat.src_pos += file_info["compressed"]
                else:
                    if folder.solid:
                        file_in_solid += 1
                    pstat.outstreams += 1
                    if folder.files is None:
                        folder.files = ArchiveFileList(offset=file_id)
                    folder.files.append(file_info)
                    if pstat.input >= subinfo.num_unpackstreams_folders[pstat.folder]:
                        file_in_solid = 0
                        pstat.src_pos += sum(packinfo.packsizes[pstat.stream : pstat.stream + numinstreams])
                        pstat.folder += 1
                        pstat.stream += numinstreams
                        pstat.input = 0
            else:
                file_info["folder"] = None
                file_info["maxsize"] = 0
                file_info["compressed"] = 0
                file_info["uncompressed"] = 0
                file_info["packsizes"] = [0]

            if "filename" not in file_info:
                # compressed file is stored without a name, generate one
                try:
                    basefilename = self.filename
                except AttributeError:
                    # 7z archive file doesn't have a name
                    file_info["filename"] = "contents"
                else:
                    if basefilename is not None:
                        fn, ext = os.path.splitext(os.path.basename(basefilename))
                        file_info["filename"] = fn
                    else:
                        file_info["filename"] = "contents"
            self.files.append(file_info)
        if not self.password_protected and self.header.main_streams is not None:
            # Check specified coders have a crypt method or not.
            self.password_protected = any(
                [SupportedMethods.needs_password(folder.coders) for folder in self.header.main_streams.unpackinfo.folders]
            )

    def _extract(
        self,
        path: Any | None = None,
        targets: Collection[str] | None = None,
        callback: ExtractCallback | None = None,
        recursive: bool | None = False,
        writer_factory: WriterFactory | None = None,
        enable_symlink: bool = False,
    ) -> None:
        if callback is None:
            pass
        elif isinstance(callback, ExtractCallback):
            # Each reporter gets its own queue, so a stop sentinel left behind by an
            # earlier reporter can never be consumed by this one.
            self._stop_reporter()
            self.q = queue.Queue()
            self.reporterd = Thread(target=self.reporter, args=(callback, self.q), daemon=True)
            self.reporterd.start()
        else:
            raise ValueError("Callback specified is not an instance of subclass of py7zr.callbacks.ExtractCallback class")
        try:
            self._extract_members(path, targets, callback, recursive, writer_factory, enable_symlink)
        except BaseException:
            # Do not leave the reporter running when extraction fails (e.g. a rejected symlink),
            # so that reset() and a retry start from a clean state.
            self._stop_reporter()
            raise

    def _stop_reporter(self, check: bool = False) -> None:
        """Send the stop sentinel to the running reporter thread and wait for it (internal)."""
        if self.reporterd is not None:
            self.q.put_nowait(None)
            self.reporterd.join(1)
            if check and self.reporterd.is_alive():
                raise InternalError("Progress report thread terminate error.")
            self.reporterd = None

    def _extract_members(
        self,
        path: Any | None,
        targets: Collection[str] | None,
        callback: ExtractCallback | None,
        recursive: bool | None,
        writer_factory: WriterFactory | None,
        enable_symlink: bool,
    ) -> None:
        target_files: list[tuple[pathlib.Path, FileInfoDict]] = []
        target_dirs: list[pathlib.Path] = []
        if path is not None:
            if isinstance(path, str):
                path = pathlib.Path(path)
            try:
                if not path.exists():
                    path.mkdir(parents=True)
                else:
                    pass
            except OSError as e:
                if e.errno == errno.EEXIST and path.is_dir():
                    pass
                else:
                    raise e
        if targets is not None:
            # faster lookups
            targets = set(targets)
        fnames: dict[str, int] = {}  # check duplicated filename in one archive?
        self.q.put(("pre", None, None))
        for f in self.files:
            if targets is not None and recursive is False:
                if f.filename not in targets:
                    self.worker.register_filelike(f.id, None)
                    continue
            elif targets is not None and recursive is True:
                if f.filename not in targets and not any(f.filename.startswith(target + "/") for target in targets):
                    self.worker.register_filelike(f.id, None)
                    continue

            # When archive has a multiple files which have same name
            # To guarantee order of archive, multi-thread decompression becomes off.
            # Currently always overwrite by latter archives.
            # TODO: provide option to select overwrite or skip.
            if f.filename not in fnames:
                outname = f.filename
                fnames[f.filename] = 0
            else:
                outname = f"{f.filename}_{fnames[f.filename]}"
                fnames[f.filename] += 1
            if path is None or path.is_absolute():
                outfilename = get_sanitized_output_path(outname, path)
            else:
                outfilename = get_sanitized_output_path(outname, pathlib.Path(os.getcwd()).joinpath(path))
            if writer_factory is not None:
                if f.is_directory or f.is_socket:
                    # ignore special files and directories
                    pass
                else:
                    fname = outfilename.as_posix()
                    self.worker.register_filelike(f.id, MemIO(fname, writer_factory))
            elif f.is_symlink or f.is_junction:
                # Checked before is_directory: a junction also carries the directory attribute.
                if enable_symlink:
                    self.worker.register_filelike(f.id, outfilename)
                else:
                    # Archive has symlink or junction
                    # this has security consequences.
                    raise ValueError("Archive has symbolic link that is not explicitly enabled.")
            elif f.is_directory:
                if not outfilename.exists():
                    target_dirs.append(outfilename)
                    target_files.append((outfilename, f.file_properties()))
                else:
                    pass
            elif f.is_socket:
                pass  # TODO: implement me.
            else:
                self.worker.register_filelike(f.id, outfilename)
                target_files.append((outfilename, f.file_properties()))
        for target_dir in sorted(target_dirs):
            try:
                target_dir.mkdir(parents=True)
            except FileExistsError:
                if target_dir.is_dir():
                    pass
                elif target_dir.is_file():
                    raise DecompressionError(f"Directory {target_dir} is existed as a normal file.")
                else:
                    raise DecompressionError(f"Directory {target_dir} making fails on unknown condition.")

        self.worker.max_extract_size = self.max_extract_size
        if callback is not None:
            self.worker.extract(
                self.fp,
                path,
                parallel=(not self.password_protected and not self._filePassed),
                q=self.q,
            )
        else:
            self.worker.extract(
                self.fp,
                path,
                parallel=(not self.password_protected and not self._filePassed),
            )

        self.q.put(("post", None, None))
        # early return when dict specified
        if writer_factory is not None:
            return
        # set file properties
        for outfilename, properties in target_files:
            # mtime
            lastwritetime = properties.get("lastwritetime")
            if lastwritetime is not None:
                lastmodified = ArchiveTimestamp(lastwritetime).totimestamp()
                os.utime(str(outfilename), times=(lastmodified, lastmodified))
            if os.name == "posix":
                st_mode = properties["posix_mode"]
                if st_mode is not None:
                    outfilename.chmod(st_mode)
                    continue
            # fallback: only set readonly if specified
            if properties["readonly"] and not properties["is_directory"]:
                ro_mask = 0o777 ^ (stat.S_IWRITE | stat.S_IWGRP | stat.S_IWOTH)
                outfilename.chmod(outfilename.stat().st_mode & ro_mask)
        return None

    def _prepare_append(self, filters, password):
        if password is not None and filters is None:
            filters = DEFAULT_FILTERS.ENCRYPTED_ARCHIVE_FILTER
        elif filters is None:
            filters = DEFAULT_FILTERS.ARCHIVE_FILTER
        else:
            for f in filters:
                if f["id"] == FILTER_DEFLATE64:
                    raise UnsupportedCompressionMethodError(filters, "Compression with deflate64 is not supported.")
        if password is None and SupportedMethods.needs_password_for_filters(filters):
            raise PasswordRequired(filters, "Password is required for writing encrypted archive.")
        self.header.filters = filters
        self.header.password = password
        if self.header.main_streams is not None:
            pos = self.pack_data_start + self.header.main_streams.packinfo.packpositions[-1]
        else:
            pos = self.pack_data_start
        # New data overwrites the old header, so keep a copy of all that will change for _undo_append().
        self.fp.seek(0)
        signature_header = self.fp.read(self.afterheader)
        self.fp.seek(pos)
        self._append_backup = [(pos, self.fp.read()), (0, signature_header)]
        self.fp.seek(pos)
        self.worker = Worker(self.files, pos, self.header, self.mp, self.max_extract_size)

    def _undo_append(self) -> None:
        """Put back what a failed append has overwritten, so that the archive is the same as before."""
        backup, self._append_backup = self._append_backup, []
        if not self._filePassed:
            try:
                self.fp.flush()
            except OSError:
                # After a write error (e.g. a full disk) the unwritten data stays in the buffer of self.fp, and
                # any further use of self.fp fails again. Closing it drops that data, so go on with a duplicate.
                failed_fp, self.fp = self.fp, open(os.dup(self.fp.fileno()), "r+b")
                with contextlib.suppress(OSError):
                    failed_fp.close()
        for pos, data in backup:
            self.fp.seek(pos)
            self.fp.write(data)
        pos, data = backup[0]
        # Not every file object can be truncated. Data after the header does no harm.
        with contextlib.suppress(io.UnsupportedOperation, NotImplementedError):
            self.fp.truncate(pos + len(data))

    def _prepare_write(self, filters, password):
        if password is not None and filters is None:
            filters = DEFAULT_FILTERS.ENCRYPTED_ARCHIVE_FILTER
        elif filters is None:
            filters = DEFAULT_FILTERS.ARCHIVE_FILTER
        if password is None and SupportedMethods.needs_password_for_filters(filters):
            raise PasswordRequired(filters, "Password is required for writing encrypted archive.")
        self.files = ArchiveFileList()
        self.sig_header = SignatureHeader()
        self.sig_header._write_skeleton(self.fp)
        self.afterheader = self.fp.tell()
        self.pack_data_start = self.afterheader
        self.header = Header.build_header(filters, password)
        self.fp.seek(self.pack_data_start)
        self.worker = Worker(self.files, self.pack_data_start, self.header, self.mp, self.max_extract_size)

    def _write_flush(self):
        if self.header is not None:
            if self.header._initialized:
                folder = self.header.main_streams.unpackinfo.folders[-1]
                self.worker.flush_archive(self.fp, folder)
            self._write_header()

    def _write_header(self):
        """Write header and update signature header."""
        header_pos, header_len, header_crc = self.header.write(
            self.fp,
            self.afterheader,
            encoded=self.encoded_header_mode,
            encrypted=self.header_encryption,
        )
        self.sig_header.nextheaderofs = header_pos - self.afterheader
        self.sig_header.calccrc(header_len, header_crc)
        self.sig_header.write(self.fp)

    def _writeall(
        self,
        path: pathlib.Path,
        arcname: str | None,
        dereference: bool,
        callback: ArchiveCallback | None = None,
    ) -> None:
        try:
            if (path.is_symlink() and not dereference) or path.is_file():
                write_path = True
                children = []
            elif path.is_dir():
                write_path = not path.samefile(".")
                children = sorted(os.listdir(str(path)))
            else:
                return  # pathlib ignores ELOOP and return False for is_*().
        except OSError as ose:
            if dereference and ose.errno in [errno.ELOOP]:
                return  # ignore ELOOP here, this resulted to stop looped symlink reference.
            elif dereference and sys.platform == "win32" and ose.errno in [errno.ENOENT]:
                return  # ignore ENOENT which is happened when a case of ELOOP on Windows.
            else:
                raise
        # Only traversal errors above may indicate a symlink loop. In particular,
        # an OSError from a callback or from writing the archive must propagate.
        if write_path:
            self._write(path, arcname, dereference, callback)
        for nm in children:
            arc = os.path.join(arcname, nm) if arcname is not None else None
            self._writeall(path.joinpath(nm), arc, dereference, callback)

    class ParseStatus:
        def __init__(self, src_pos=0):
            self.src_pos = src_pos
            self.folder = 0  # 7zip folder where target stored
            self.outstreams = 0  # output stream count
            self.input = 0  # unpack stream count in each folder
            self.stream = 0  # target input stream position

    def _get_fileinfo_sizes(
        self,
        pstat,
        subinfo,
        packinfo,
        folder,
        packsizes,
        unpacksizes,
        file_in_solid,
        numinstreams,
    ):
        if pstat.input == 0:
            folder.solid = subinfo.num_unpackstreams_folders[pstat.folder] > 1
        maxsize: int | None = (folder.solid and packinfo.packsizes[pstat.stream]) or None
        uncompressed: int = unpacksizes[pstat.outstreams]
        if file_in_solid > 0:
            compressed: int | None = None
        elif pstat.stream < len(packsizes):  # file is compressed
            compressed = packsizes[pstat.stream]
        else:  # file is not compressed
            compressed = uncompressed
        packsize: int = packsizes[pstat.stream : pstat.stream + numinstreams]
        return maxsize, compressed, uncompressed, packsize, folder.solid

    def set_encoded_header_mode(self, mode: bool) -> None:
        """Select whether the header is written in compressed (encoded) form.

        Only meaningful in write modes and must be called before
        :meth:`close`. Encoded headers are enabled by default.

        :param mode: ``True`` to compress the header. ``False`` stores a plain
            header and also disables header encryption.
        """
        if mode:
            self.encoded_header_mode = True
        else:
            self.encoded_header_mode = False
            self.header_encryption = False

    def set_encrypted_header(self, mode: bool) -> None:
        """Select whether the header is encrypted, hiding member names and sizes.

        Only meaningful in write modes with a password, and must be called
        before :meth:`close`. Equivalent to the ``header_encryption``
        constructor argument.

        :param mode: ``True`` to encrypt the header. This also enables the
            encoded header mode.
        """
        if mode:
            self.encoded_header_mode = True
            self.header_encryption = True
        else:
            self.header_encryption = False

    @staticmethod
    def _check_7zfile(fp: SupportsReadAndSeek) -> bool:
        try:
            magic_len = len(MAGIC_7Z)
            result = MAGIC_7Z == fp.read(magic_len)[:magic_len]
            fp.seek(-magic_len, 1)
            return result
        except OSError:
            # A new empty file raises OSError
            return False

    def _get_method_names(self) -> list[str]:
        if self.header.main_streams is None:
            return []
        try:
            return get_methods_names([folder.coders for folder in self.header.main_streams.unpackinfo.folders])
        except KeyError:
            raise UnsupportedCompressionMethodError(self.header.main_streams.unpackinfo.folders, "Unknown method")

    def _read_digest(self, pos: int, size: int) -> int:
        self.fp.seek(pos)
        remaining_size = size
        digest = 0
        while remaining_size > 0:
            block = min(self._block_size, remaining_size)
            digest = calculate_crc32(self.fp.read(block), digest)
            remaining_size -= block
        return digest

    def _is_solid(self):
        if self.header.main_streams is None:
            return False
        substreamsinfo = self.header.main_streams.substreamsinfo
        if substreamsinfo is None:
            return False
        for f in substreamsinfo.num_unpackstreams_folders:
            if f > 1:
                return True
        return False

    def _var_release(self):
        self._dict = {}
        self.worker.close()
        del self.worker
        del self.files
        del self.header
        del self.sig_header

    @staticmethod
    def _make_file_info(target: pathlib.Path, arcname: str | None = None, dereference: bool = False) -> FileInfoDict:
        origin = target
        filename = pathlib.Path(arcname).as_posix() if arcname else target.as_posix()
        target = target.resolve() if dereference else target
        fstat = target.lstat()
        f = FileInfoDict(
            origin=origin,
            filename=filename,
            creationtime=ArchiveTimestamp.from_datetime(fstat.st_ctime),
            lastwritetime=ArchiveTimestamp.from_datetime(fstat.st_mtime),
            lastaccesstime=ArchiveTimestamp.from_datetime(fstat.st_atime),
        )

        if target.is_symlink():
            f["emptystream"] = False
            f["attributes"] = MemberType.SYMLINK.attributes(fstat)
            # TODO: handle junctions
        elif target.is_dir():
            f["emptystream"] = True
            f["attributes"] = MemberType.DIRECTORY.attributes(fstat)
        elif target.is_file():
            f["emptystream"] = False
            f["uncompressed"] = fstat.st_size
            f["attributes"] = MemberType.FILE.attributes(fstat)

        return f

    @staticmethod
    def _make_file_info_from_name(bio: IO[Any], size: int, arcname: str) -> FileInfoDict:
        return FileInfoDict(
            origin=None,
            data=bio,
            filename=pathlib.Path(arcname).as_posix(),
            uncompressed=size,
            emptystream=False,
            attributes=MemberType.FILE.attributes(),
            creationtime=ArchiveTimestamp.from_now(),
            lastwritetime=ArchiveTimestamp.from_now(),
            lastaccesstime=ArchiveTimestamp.from_now(),
        )

    @staticmethod
    def _sanitize_archive_arcname(arcname):
        if isinstance(arcname, str):
            path = arcname
        else:
            path = str(arcname)
        # Strip leading / (tar's directory separator) from filenames.
        # Include os.sep (target OS directory separator) as well.
        if path.startswith(("/", os.sep)):
            path = path.lstrip("/" + os.sep)
        if re.match("^[a-zA-Z]:", path):
            path = path[2:]
            # strip again
            if path.startswith(("/", os.sep)):
                path = path.lstrip("/" + os.sep)
        if os.path.isabs(path) or re.match("^[a-zA-Z]:", path):
            # Path is absolute even after stripping.
            raise AbsolutePathError(arcname)
        return path

    @staticmethod
    def _is_none_or_collection(t):
        if t is None:
            return True
        if isinstance(t, str):
            return False
        if isinstance(t, tuple):
            return False
        if isinstance(t, list) or isinstance(t, set):
            return True
        return False

    # --------------------------------------------------------------------------
    # The public methods which SevenZipFile provides:
    def getnames(self) -> list[str]:
        """Return the names of the archive members, in archive order.

        Alias of :meth:`namelist`, for compatibility with :mod:`tarfile`.
        """
        return self.namelist()

    def namelist(self) -> list[str]:
        """Return the names of the archive members, in archive order.

        Same as :meth:`getnames`, for compatibility with :mod:`zipfile`.
        """
        return list(x.filename for x in self.files)

    def getinfo(self, name: str) -> FileInfo:
        """Return a :class:`FileInfo` object describing the archive member *name*.

        A trailing slash in *name* is ignored, as in :mod:`zipfile`.

        :param name: The member name.
        :raises KeyError: If the archive has no member called *name*.
        """
        # For interoperability with ZipFile
        name = remove_trailing_slash(name)

        try:
            sevenzipinfo = next(member for member in self.list() if member.filename == name)
        except StopIteration:
            # ZipFile and TarFile raise KeyError if the named member is not found
            # So for consistency, we'll also raise KeyError here
            raise KeyError(f"'{name}' not found in archive.") from None

        return sevenzipinfo

    def archiveinfo(self) -> ArchiveInfo:
        """Return summary information about the whole archive.

        The archive must have been opened from a file path or a
        multi-volume file object, because the result includes
        :func:`os.stat` information.

        :return: An :class:`ArchiveInfo` object.
        """
        uncompressed_list = [f.uncompressed for f in self.files]
        total_uncompressed = functools.reduce(lambda x, y: x + y, uncompressed_list, 0)
        if isinstance(self.fp, multivolumefile.MultiVolume):
            fname = self.fp.name
            fstat = self.fp.stat()
        else:
            fname = self.filename
            assert fname is not None
            fstat = os.stat(fname)
        blocks = len(self.header.main_streams.unpackinfo.folders) if self.header.main_streams is not None else 0
        return ArchiveInfo(
            fname,
            fstat,
            self.header.size,
            self._get_method_names(),
            self._is_solid(),
            blocks,
            total_uncompressed,
        )

    def needs_password(self) -> bool:
        """Return ``True`` if the archive contains encrypted content."""
        return self.password_protected

    def list(self) -> list[FileInfo]:
        """Return information about all archive members.

        :return: A list of :class:`FileInfo` objects, in archive order.
        """
        alist: list[FileInfo] = []
        lastmodified: datetime.datetime | None = None
        for f in self.files:
            if f.lastwritetime is not None:
                lastmodified = filetime_to_dt(f.lastwritetime)
            alist.append(
                FileInfo(
                    filename=f.filename,
                    compressed=f.compressed,
                    uncompressed=f.uncompressed,
                    archivable=f.archivable,
                    is_file=f.is_file,
                    is_directory=f.is_directory,
                    is_symlink=f.is_symlink,
                    creationtime=lastmodified,
                    crc32=f.crc32,
                )
            )
        return alist

    def extractall(
        self,
        path: Any | None = None,
        *,
        callback: ExtractCallback | None = None,
        factory: WriterFactory | None = None,
        enable_symlink: bool = True,
    ) -> None:
        """Extract all members from the archive.

        Modification times and permissions are restored on extracted files.
        Member names that would escape the target directory are rejected.
        An archive can be extracted only once per open; call :meth:`reset`
        before extracting again.

        :param path: The directory to extract into. Defaults to the current
            working directory. Created if it does not exist.
        :param callback: An optional
            :class:`py7zr.callbacks.ExtractCallback` instance that receives
            progress reports.
        :param factory: An optional :class:`WriterFactory`. When given,
            member data is written to objects created by the factory instead
            of to files, and directories are skipped. See
            :ref:`advanced_usage`.
        :raises PasswordRequired: If the archive is encrypted and no password
            was given.
        :raises DecompressionBombError: If the extracted size exceeds
            ``max_extract_size``.
        """
        self._extract(path=path, callback=callback, writer_factory=factory, enable_symlink=enable_symlink)

    def extract(
        self,
        path: Any | None = None,
        targets: Collection[str] | None = None,
        recursive: bool | None = False,
        *,
        callback: ExtractCallback | None = None,
        factory: WriterFactory | None = None,
        enable_symlink: bool = True,
    ) -> None:
        """Extract selected members from the archive.

        Works like :meth:`extractall` but only extracts the members named in
        *targets*. An archive can be extracted only once per open; call
        :meth:`reset` before extracting again.

        :param path: The directory to extract into. Defaults to the current
            working directory.
        :param targets: A collection (list or set) of member names to extract,
            or ``None`` to extract everything. Trailing slashes are ignored.
            For a single member pass ``["name"]``, not a bare string.
        :param recursive: When ``True``, also extract descendants of the
            *targets*, so a directory name selects its whole subtree.
        :param callback: An optional
            :class:`py7zr.callbacks.ExtractCallback` instance that receives
            progress reports.
        :param factory: An optional :class:`WriterFactory`; see
            :meth:`extractall`.
        :raises TypeError: If *targets* is not a collection or ``None``.
        """
        if not self._is_none_or_collection(targets):
            raise TypeError("targets must be a list or set of file names, or None; for a single file, use ['filename']")
        # For interoperability with ZipFile, we strip any trailing slashes
        # This also matches the behavior of TarFile
        if targets is not None:
            targets = [remove_trailing_slash(target) for target in targets]
        self._extract(
            path, targets, recursive=recursive, callback=callback, writer_factory=factory, enable_symlink=enable_symlink
        )

    def reporter(self, callback: ExtractCallback, q: queue.Queue[Any] | None = None) -> None:
        """Forward progress events from the worker to *callback* (internal).

        Runs in a background thread started by :meth:`extract` and
        :meth:`extractall`; not intended to be called directly.
        """
        if q is None:
            q = self.q
        while True:
            try:
                item: tuple[str, str, str] | None = q.get(timeout=1)
            except queue.Empty:
                pass
            else:
                if item is None:
                    break
                elif item[0] == "s":
                    callback.report_start(item[1], item[2])
                elif item[0] == "u":
                    callback.report_update(item[2])
                elif item[0] == "e":
                    callback.report_end(item[1], item[2])
                elif item[0] == "pre":
                    callback.report_start_preparation()
                elif item[0] == "post":
                    callback.report_postprocess()
                elif item[0] == "w":
                    callback.report_warning(item[1])
                else:
                    pass
                q.task_done()

    def writeall(
        self,
        path: pathlib.Path | str,
        arcname: str | None = None,
        *,
        dereference: bool | None = None,
        callback: ArchiveCallback | None = None,
    ) -> None:
        """Add a file or a whole directory tree to the archive.

        :param path: A file or directory on disk. Directories are added
            recursively.
        :param arcname: The name to store *path* under in the archive.
            Defaults to *path* with any leading slash or drive letter removed.
        :param dereference: Keyword-only. When ``True``, follow symbolic links
            and store the files they point to; when ``False``, store the links
            themselves. ``None`` (the default) uses the ``dereference`` value
            given to :class:`SevenZipFile`.
        :param callback: Keyword-only. An optional
            :class:`py7zr.callbacks.ArchiveCallback` instance that receives
            progress reports. See :ref:`archive-progress`.
        :raises ValueError: If *path* does not exist or is neither a file nor
            a directory.
        """
        if isinstance(path, str):
            path = pathlib.Path(path)
        if not path.exists():
            raise ValueError("specified path does not exist.")
        if dereference is None:
            dereference = self.dereference
        if path.is_dir() or path.is_file():
            self._prepare_archive_callback(callback)
            self._writeall(path, arcname, dereference=dereference, callback=callback)
            if callback is not None:
                callback.report_postprocess()
        else:
            raise ValueError("specified path is not a directory or a file")

    def write(
        self,
        file: pathlib.Path | str,
        arcname: str | None = None,
        *,
        dereference: bool | None = None,
        callback: ArchiveCallback | None = None,
    ) -> None:
        """Add a single file to the archive.

        Unlike :meth:`writeall`, directories are stored as a single entry
        without their contents.

        :param file: A file on disk.
        :param arcname: The name to store *file* under in the archive.
            Defaults to *file* with any leading slash or drive letter removed.
        :param dereference: Keyword-only. When ``True``, follow a symbolic link
            and store the file it points to; when ``False``, store the link
            itself. ``None`` (the default) uses the ``dereference`` value
            given to :class:`SevenZipFile`.
        :param callback: Keyword-only. An optional
            :class:`py7zr.callbacks.ArchiveCallback` instance that receives
            progress reports. See :ref:`archive-progress`.
        :raises ValueError: If *file* is not a ``str`` or
            :class:`pathlib.Path`.
        """
        self._prepare_archive_callback(callback)
        self._write(file, arcname, dereference=dereference, callback=callback)
        if callback is not None:
            callback.report_postprocess()

    def _prepare_archive_callback(self, callback: ArchiveCallback | None) -> None:
        if self.worker._archive_failed:
            raise RuntimeError("Cannot write to this archive because a previous write failed.")
        if callback is not None:
            if not isinstance(callback, ArchiveCallback):
                raise ValueError(
                    "Callback specified is not an instance of subclass of py7zr.callbacks.ArchiveCallback class"
                )
            callback.report_start_preparation()

    def _write(
        self,
        file: pathlib.Path | str,
        arcname: str | None,
        dereference: bool | None = None,
        callback: ArchiveCallback | None = None,
    ) -> None:
        if not isinstance(file, str) and not isinstance(file, pathlib.Path):
            raise ValueError("Unsupported file type.")
        if arcname is None:
            arcname = self._sanitize_archive_arcname(file)
        else:
            arcname = self._sanitize_archive_arcname(arcname)
        if isinstance(file, str):
            path = pathlib.Path(file)
        else:
            path = file
        folder = self.header.initialize()
        if dereference is None:
            dereference = self.dereference
        file_info = self._make_file_info(path, arcname, dereference)
        self.header.files_info.files.append(file_info)
        self.header.files_info.emptyfiles.append(file_info["emptystream"])
        self.files.append(file_info)
        self.worker.archive(self.fp, self.files, folder, dereference=dereference, callback=callback)

    def writef(self, bio: IO[Any], arcname: str, *, callback: ArchiveCallback | None = None) -> None:
        """Add the contents of a binary file object to the archive.

        :param bio: A binary file object, such as :class:`io.BytesIO` or a
            file opened in ``'rb'`` mode.
        :param arcname: The member name to store the data under.
        :param callback: Keyword-only. An optional
            :class:`py7zr.callbacks.ArchiveCallback` instance that receives
            progress reports. See :ref:`archive-progress`.
        :raises ValueError: If *arcname* is unsafe (absolute, or escaping the
            archive root with ``..``), or *bio* is a text-mode or unsupported
            object.
        """
        if not check_archive_path(arcname):
            raise ValueError(f"Specified path is bad: {arcname}")
        self._prepare_archive_callback(callback)
        self._writef(bio, arcname, callback)
        if callback is not None:
            callback.report_postprocess()

    def _writef(self, bio: IO[Any], arcname: str, callback: ArchiveCallback | None = None) -> None:
        # Check for null byte injection - 7z uses null-terminated strings in headers
        if "\\x00" in arcname:
            raise ValueError(f"Filename contains null byte: {arcname}")
        if isinstance(bio, io.BytesIO):
            size = max(0, bio.getbuffer().nbytes - bio.tell())
        elif isinstance(bio, io.TextIOBase):
            # First check whether is it Text?
            raise ValueError("Unsupported file object type: please open file with Binary mode.")
        elif isinstance(bio, io.BufferedIOBase):
            # come here when subtype of io.BufferedIOBase that don't have __sizeof__ (eg. pypy)
            # alternative for `size = bio.__sizeof__()`
            current = bio.tell()
            bio.seek(0, os.SEEK_END)
            last = bio.tell()
            bio.seek(current, os.SEEK_SET)
            size = max(0, last - current)
        elif isinstance(bio, MemIO):
            size = bio.__sizeof__()
            if size < 0:
                raise ValueError("MemIO must be opened before it can be archived.")
            size = max(0, size - bio.seek(0, os.SEEK_CUR))
        else:
            raise ValueError("Wrong argument passed for argument bio.")
        if size >= 0:
            folder = self.header.initialize()
            file_info = self._make_file_info_from_name(bio, size, arcname)
            self.header.files_info.files.append(file_info)
            self.header.files_info.emptyfiles.append(file_info["emptystream"])
            self.files.append(file_info)
            self.worker.archive(self.fp, self.files, folder, dereference=False, callback=callback)
        else:
            file_info = self._make_file_info_from_name(bio, size, arcname)
            self.header.files_info.files.append(file_info)
            self.header.files_info.emptyfiles.append(file_info["emptystream"])
            self.files.append(file_info)

    def writestr(
        self,
        data: str | bytes | bytearray | memoryview,
        arcname: str,
        *,
        callback: ArchiveCallback | None = None,
    ) -> None:
        """Add in-memory data to the archive as a member.

        :param data: The member contents. A ``str`` is encoded as UTF-8.
        :param arcname: The member name to store the data under.
        :param callback: Keyword-only. An optional
            :class:`py7zr.callbacks.ArchiveCallback` instance that receives
            progress reports. See :ref:`archive-progress`.
        :raises ValueError: If *arcname* is unsafe or *data* has an
            unsupported type.
        """
        if not check_archive_path(arcname):
            raise ValueError(f"Specified path is bad: {arcname}")
        self._prepare_archive_callback(callback)
        self._writestr(data, arcname, callback)
        if callback is not None:
            callback.report_postprocess()

    def _writestr(
        self,
        data: str | bytes | bytearray | memoryview,
        arcname: str,
        callback: ArchiveCallback | None = None,
    ) -> None:
        if not isinstance(arcname, str):
            raise ValueError("Unsupported arcname")
        if isinstance(data, str):
            self._writef(io.BytesIO(data.encode("UTF-8")), arcname, callback)
        elif isinstance(data, bytes) or isinstance(data, bytearray) or isinstance(data, memoryview):
            self._writef(io.BytesIO(bytes(data)), arcname, callback)
        else:
            raise ValueError("Unsupported data type.")

    def close(self) -> None:
        """Finish pending work and close the archive.

        In write modes this compresses any buffered data and writes the
        archive header, so the archive is incomplete until :meth:`close` is
        called. Leaving a ``with`` block calls it automatically.

        If reading or writing member data failed in append mode, or if finishing
        the append fails here, the old header is put back. The members that were
        already in the archive stay readable, and those added since are dropped.
        """
        if self.worker._archive_failed:
            # Compressor state and member metadata may be incomplete. Release
            # resources without trying to finalize an invalid archive.
            try:
                if self._append_backup:
                    self._undo_append()
            finally:
                try:
                    self._fpclose()
                finally:
                    self._var_release()
            return
        if "r" in self.mode:
            self._stop_reporter(check=True)
        else:  # "w" | "x" | "a" in self.mode
            try:
                self._write_flush()
                if self._append_backup:
                    self.fp.flush()  # get write errors now, while the old archive can still be restored
            except BaseException:
                if self._append_backup:
                    self.worker._archive_failed = True  # a second close() must not try to finalize again
                    # A failure here must not replace the original error.
                    with contextlib.suppress(Exception):
                        try:
                            self._undo_append()
                        finally:
                            self._fpclose()
                raise

        self._fpclose()
        self._var_release()

    def reset(self) -> None:
        """Rewind a read-mode archive so it can be extracted again.

        Resets the file position, the extraction worker and all
        decompressors. Has no effect in write modes.
        """
        if self.mode == "r":
            self.fp.seek(self.pack_data_start)
            self.worker = Worker(self.files, self.pack_data_start, self.header, self.mp, self.max_extract_size)
            if self.header.main_streams is not None and self.header.main_streams.unpackinfo.numfolders > 0:
                for i, folder in enumerate(self.header.main_streams.unpackinfo.folders):
                    folder.decompressor = None

    def test(self) -> bool | None:
        """Check the CRCs of the compressed (packed) streams.

        This is fast because nothing is decompressed, but it only detects
        damage to streams that carry a stored CRC. Use :meth:`testzip` for a
        full check.

        :return: ``True`` if all stored CRCs match, ``False`` if one does not,
            or ``None`` when the archive stores no packed-stream CRCs.
        """
        self.fp.seek(self.pack_data_start)
        self.worker = Worker(self.files, self.pack_data_start, self.header, self.mp, self.max_extract_size)
        crcs: list[int] | None = self.header.main_streams.packinfo.crcs
        if crcs is None or len(crcs) == 0:
            return None
        packpos = self.pack_data_start
        packsizes = self.header.main_streams.packinfo.packsizes
        digestdefined = self.header.main_streams.packinfo.digestdefined
        j = 0
        for i, d in enumerate(digestdefined):
            if d:
                if self._read_digest(packpos, packsizes[i]) != crcs[j]:
                    return False
                j += 1
            packpos += packsizes[i]
        return True

    def testzip(self) -> str | None:
        """Decompress every member and check its CRC, without writing files.

        Named after :meth:`zipfile.ZipFile.testzip`.

        :return: The name of the first member with a bad CRC, or ``None`` if
            all members are intact.
        """
        self.fp.seek(self.pack_data_start)
        self.worker = Worker(self.files, self.pack_data_start, self.header, self.mp, self.max_extract_size)
        for f in self.files:
            self.worker.register_filelike(f.id, None)
        try:
            self.worker.extract(
                self.fp, None, parallel=(not self.password_protected), skip_notarget=False
            )  # TODO: print progress
        except CrcError as crce:
            return crce.args[2]
        else:
            return None


# --------------------
# exported functions
# --------------------
def is_7zfile(file: SupportsReadAndSeek | IO[bytes] | str | os.PathLike[str]) -> bool:
    """Return ``True`` if *file* is a 7z archive, based on its magic number.

    :param file: A path, or a binary file object supporting ``read`` and
        ``seek``.
    :return: ``True`` for a 7z archive. ``False`` otherwise, including when
        the path does not exist.
    :raises TypeError: If *file* is neither a path nor a file object.
    """
    if hasattr(file, "read") and hasattr(file, "seek"):
        return SevenZipFile._check_7zfile(file)  # type: ignore

    try:
        if isinstance(file, str):
            with open(file, mode="rb") as fp:
                return SevenZipFile._check_7zfile(fp)

        if isinstance(file, os.PathLike):
            with open(os.fspath(file), mode="rb") as fp:
                return SevenZipFile._check_7zfile(fp)
    except FileNotFoundError:
        return False

    msg = f"Invalid 'file' argument: Expected a path-like object or a binary file-like object; got {type(file).__name__}."
    raise TypeError(msg)


def unpack_7zarchive(archive, path, extra=None):
    """Extract a 7z archive; a helper for :func:`shutil.register_unpack_format`.

    Register it once, then extract with :func:`shutil.unpack_archive`:

    .. code-block:: python

        import shutil
        from py7zr import unpack_7zarchive

        shutil.register_unpack_format("7zip", [".7z"], unpack_7zarchive)
        shutil.unpack_archive("archive.7z", "extract_dir")

    :param archive: Path of the archive to extract.
    :param path: The directory to extract into.
    :param extra: Unused; accepted for :mod:`shutil` compatibility.

    Raises ``shutil.ReadError`` if *archive* is not a 7z file.
    """
    if not is_7zfile(archive):
        raise ReadError(f"{archive} is not a 7zip file.")
    with SevenZipFile(archive) as arc:
        arc.extractall(path)


def pack_7zarchive(base_name, base_dir, owner=None, group=None, dry_run=None, logger=None):
    """Create a 7z archive; a helper for :func:`shutil.register_archive_format`.

    Register it once, then create archives with :func:`shutil.make_archive`:

    .. code-block:: python

        import shutil
        from py7zr import pack_7zarchive

        shutil.register_archive_format("7zip", pack_7zarchive, description="7zip archive")
        shutil.make_archive("archive", "7zip", "base_dir")

    :param base_name: Archive path without the ``.7z`` suffix.
    :param base_dir: The directory to archive.
    :param owner: Unused; accepted for :mod:`shutil` compatibility.
    :param group: Unused; accepted for :mod:`shutil` compatibility.
    :param dry_run: When true, only return the archive name.
    :param logger: An optional logger used in dry-run mode.
    :return: The archive file name, ``base_name + ".7z"``.
    """
    target_name = f"{base_name}.7z"
    if dry_run:
        if logger is not None:
            logger.debug("py7zr: creating '%s' from '%s'", target_name, base_dir)
        return target_name
    with SevenZipFile(target_name, mode="w") as archive:
        archive.writeall(path=base_dir)
    return target_name


class Worker:
    """
    Extract worker class to invoke handler.
    """

    def __init__(self, files, src_start: int, header, mp=False, max_extract_size: int | None = None) -> None:
        self.target_filepath: dict[int, MemIO | pathlib.Path | None] = {}
        self.files = files
        self.src_start = src_start
        self.header = header
        self.current_file_index = len(self.files)
        self.last_file_index = len(self.files) - 1
        self._archive_failed = False
        self.max_extract_size: int | None = max_extract_size
        self._total_extracted: int = 0
        if mp:
            self.concurrent: type[Thread | Process] = Process
        else:
            self.concurrent = Thread

    def extract(
        self,
        fp: IO[bytes],
        path: pathlib.Path | None,
        parallel: bool,
        skip_notarget=True,
        q=None,
    ) -> None:
        """Extract worker method to handle 7zip folder and decompress each files."""
        if hasattr(self.header, "main_streams") and self.header.main_streams is not None:
            src_end = self.src_start + self.header.main_streams.packinfo.packpositions[-1]
            numfolders = self.header.main_streams.unpackinfo.numfolders
            if numfolders == 1:
                self.extract_single(
                    fp,
                    self.files,
                    path,
                    self.src_start,
                    src_end,
                    q,
                    skip_notarget=skip_notarget,
                )
            else:
                folders = self.header.main_streams.unpackinfo.folders
                positions = self.header.main_streams.packinfo.packpositions
                empty_files = [f for f in self.files if f.emptystream]
                if not parallel:
                    self.extract_single(fp, empty_files, path, 0, 0, q)
                    for i in range(numfolders):
                        if skip_notarget:
                            if not any([self.target_filepath.get(f.id, None) for f in folders[i].files]):
                                continue
                        self.extract_single(
                            fp,
                            folders[i].files,
                            path,
                            self.src_start + positions[i],
                            self.src_start + positions[i + 1],
                            q,
                            skip_notarget=skip_notarget,
                        )
                else:
                    if getattr(fp, "name", None) is None:
                        raise InternalError("Caught unknown variable status error")
                    filename: str = getattr(fp, "name", "")  # do not become "" but it is for type check.
                    self.extract_single(open(filename, "rb"), empty_files, path, 0, 0, q)
                    concurrent_tasks = []
                    exc_q: queue.Queue = queue.Queue()
                    max_workers = max(1, os.cpu_count() or 1)
                    for i in range(numfolders):
                        if skip_notarget:
                            if not any([self.target_filepath.get(f.id, None) for f in folders[i].files]):
                                continue
                        p = self.concurrent(
                            target=self.extract_single,
                            args=(
                                filename,
                                folders[i].files,
                                path,
                                self.src_start + positions[i],
                                self.src_start + positions[i + 1],
                                q,
                                exc_q,
                                skip_notarget,
                            ),
                        )
                        p.start()
                        concurrent_tasks.append(p)
                        if len(concurrent_tasks) >= max_workers:
                            concurrent_tasks.pop(0).join()
                    for p in concurrent_tasks:
                        p.join()
                    if exc_q.empty():
                        pass
                    else:
                        exc_info = exc_q.get()
                        raise exc_info[1].with_traceback(exc_info[2])
        else:
            empty_files = [f for f in self.files if f.emptystream]
            self.extract_single(fp, empty_files, path, 0, 0, q)

    def extract_single(
        self,
        fp: IO[bytes] | str,
        files,
        path,
        src_start: int,
        src_end: int,
        q: queue.Queue | None,
        exc_q: queue.Queue | None = None,
        skip_notarget=True,
    ) -> None:
        """
        Single thread extractor that takes file lists in single 7zip folder.
        """
        if files is None:
            return
        try:
            if isinstance(fp, str):
                fp = open(fp, "rb")
            fp.seek(src_start)
            self._extract_single(fp, files, path, src_end, q, skip_notarget)
        except Exception as e:
            if exc_q is None:
                raise e
            else:
                exc_tuple = sys.exc_info()
                exc_q.put(exc_tuple)

    def _extract_single(
        self,
        fp: IO[bytes],
        files,
        path,
        src_end: int,
        q: queue.Queue | None,
        skip_notarget=True,
    ) -> None:
        """
        Single thread extractor that takes file lists in single 7zip folder.
        this may raise exception.
        """
        just_check: list[ArchiveFile] = []
        for f in files:
            if q is not None:
                q.put(
                    (
                        "s",
                        str(f.filename),
                        str(f.compressed) if f.compressed is not None else "0",
                    )
                )
            fileish = self.target_filepath.get(f.id, None)
            if fileish is None:
                if not f.emptystream:
                    just_check.append(f)
            else:
                # delayed execution of crc check.
                self._check(fp, just_check, src_end)
                just_check = []
                if not isinstance(fileish, MemIO):
                    if not is_path_valid(fileish, path):
                        raise Bad7zFile(f"Specified path is bad: {fileish}")
                    fileish.parent.mkdir(parents=True, exist_ok=True)
                elif fileish.supports_symlink and not is_path_valid(pathlib.Path(fileish.name), path):
                    # the factory may have created links on disk since the names were checked
                    raise Bad7zFile(f"Specified path is bad: {fileish.name}")
                if not f.emptystream:
                    if f.is_junction and not isinstance(fileish, MemIO) and sys.platform == "win32":
                        with io.BytesIO() as ofp:
                            self.decompress(fp, f.folder, ofp, f.uncompressed, f.compressed, src_end, q)
                            ofp.seek(0)
                            dst: str = ofp.read().decode("utf-8")
                            junction_target = fileish.parent.joinpath(dst)
                            if is_path_valid(junction_target, path):
                                # fileish.unlink(missing_ok=True) > py3.7
                                if fileish.exists():
                                    fileish.unlink()
                                if sys.platform == "win32":  # hint for mypy
                                    # CreateJunction(src_path, dst_path): src is the existing target,
                                    # dst is the junction to create.
                                    _winapi.CreateJunction(str(junction_target), str(fileish))  # noqa
                            else:
                                raise Bad7zFile("Junction point out of target directory.")
                    elif f.is_symlink and not isinstance(fileish, MemIO):
                        with io.BytesIO() as omfp:
                            self.decompress(fp, f.folder, omfp, f.uncompressed, f.compressed, src_end, q)
                            omfp.seek(0)
                            dst = omfp.read().decode("utf-8")
                            # check sym_target points inside an archive target?
                            if is_path_valid(fileish.parent.joinpath(dst), path):
                                sym_target = pathlib.Path(dst)
                                # fileish.unlink(missing_ok=True) > py3.7
                                if fileish.exists():
                                    fileish.unlink()
                                fileish.symlink_to(sym_target)
                            else:
                                raise Bad7zFile("Symlink point out of target directory.")
                    elif f.is_symlink and isinstance(fileish, MemIO) and fileish.supports_symlink:
                        # The target is buffered as a whole here, so do not trust the size in the archive.
                        if f.uncompressed > MAX_SYMLINK_TARGET:
                            raise Bad7zFile(f"Symlink target is too long: {f.filename}")
                        with io.BytesIO() as omfp:
                            crc32 = self.decompress(fp, f.folder, omfp, f.uncompressed, f.compressed, src_end, q)
                            if f.crc32 is not None and crc32 != f.crc32:
                                raise CrcError(crc32, f.crc32, f.filename)
                            dst = omfp.getvalue().decode("utf-8")
                        if not is_path_valid(pathlib.Path(fileish.name).parent.joinpath(dst), path):
                            raise Bad7zFile("Symlink point out of target directory.")
                        fileish.symlink_to(dst)
                    else:
                        with fileish.open(mode="wb") as obfp:
                            crc32 = self.decompress(fp, f.folder, obfp, f.uncompressed, f.compressed, src_end, q)
                            if f.crc32 is not None and crc32 != f.crc32:
                                raise CrcError(crc32, f.crc32, f.filename)
                else:
                    # just create empty file
                    if not isinstance(fileish, MemIO):
                        fileish.touch()
                    else:
                        with fileish.open() as ofp:
                            pass
            if q is not None:
                q.put(("e", str(f.filename), str(f.uncompressed)))
        if not skip_notarget:
            # delayed execution of crc check.
            self._check(fp, just_check, src_end)

    def _check(self, fp, check_target, src_end):
        """
        delayed execution of crc check.
        """
        for f in check_target:
            with NullIO() as ofp:
                try:
                    crc32 = self.decompress(fp, f.folder, ofp, f.uncompressed, f.compressed, src_end)
                except CrcError as e:
                    if e.args[2] is not None:
                        raise
                    # A folder CRC failure names no member: blame the one that ended the folder.
                    raise CrcError(e.args[0], e.args[1], f.filename) from e
            if f.crc32 is not None and crc32 != f.crc32:
                raise CrcError(crc32, f.crc32, f.filename)

    def decompress(
        self,
        fp: IO[bytes],
        folder,
        fq: IO[Any],
        size: int,
        compressed_size: int | None,
        src_end: int,
        q: queue.Queue | None = None,
    ) -> int:
        """
        decompressor wrapper called from extract method.

        :parameter fp: archive source file pointer
        :parameter folder: Folder object that have decompressor object.
        :parameter fq: output file pathlib.Path
        :parameter size: uncompressed size of target file.
        :parameter compressed_size: compressed size of target file.
        :parameter src_end: end position of the folder
        :parameter q: the queue for the reporter

        :returns None

        """
        assert folder is not None
        out_remaining = size
        max_block_size = get_memory_limit()
        crc32 = 0
        decompressor = folder.get_decompressor(compressed_size)
        previous_update_at = time.time()
        decompressed_bytes = 0
        while out_remaining > 0:
            src_pos = fp.tell()
            tmp = decompressor.decompress(fp, min(out_remaining, max_block_size))
            if len(tmp) > 0:
                if self.max_extract_size is not None:
                    self._total_extracted += len(tmp)
                    if self._total_extracted > self.max_extract_size:
                        raise DecompressionBombError(
                            f"Extraction aborted: decompressed size {self._total_extracted} "
                            f"exceeds limit of {self.max_extract_size} bytes"
                        )
                out_remaining -= len(tmp)
                fq.write(tmp)
                crc32 = calculate_crc32(tmp, crc32)
            elif fp.tell() == src_pos:
                raise Bad7zFile("decompression failed to make progress before reaching declared size")
            if q is not None:
                time_delta = time.time() - previous_update_at
                decompressed_bytes += len(tmp)
                if out_remaining <= 0 or time_delta >= 1:
                    q.put(("u", None, str(decompressed_bytes)))
                    previous_update_at += time_delta
                    decompressed_bytes = 0
            if out_remaining <= 0:
                break
        # The folder digest is only whole once all folder output is delivered, not when packed input runs out.
        if fp.tell() >= src_end and decompressor.output_complete:
            if decompressor.crc is not None and not decompressor.check_crc():
                raise CrcError(decompressor.crc, decompressor.digest, None)
        return crc32

    def _find_link_target(self, target):
        """
        Find the target member of a symlink or hardlink member in the archive.
        """
        targetname: str = target.as_posix()
        linkname: str | pathlib.Path = readlink(targetname)
        # Check windows full path symlinks
        if str(linkname).startswith("\\\\?\\"):
            linkname = str(linkname)[4:]
        # normalize as posix style
        linkname = pathlib.Path(linkname).as_posix()
        member = None
        for j in range(len(self.files)):
            if linkname == self.files[j].origin.as_posix():
                # FIXME: when API user specify arcname, it will break
                member = os.path.relpath(linkname, os.path.dirname(targetname))
                break
        if member is None:
            member = linkname
        return member

    def _after_write(self, insize: int, foutsize: int, crc: int) -> Tuple[int, int]:
        self.header.main_streams.substreamsinfo.digestsdefined.append(True)
        self.header.main_streams.substreamsinfo.digests.append(crc)
        if self.header.main_streams.substreamsinfo.unpacksizes is None:
            self.header.main_streams.substreamsinfo.unpacksizes = [insize]
        else:
            self.header.main_streams.substreamsinfo.unpacksizes.append(insize)
        if self.header.main_streams.substreamsinfo.num_unpackstreams_folders is None:
            self.header.main_streams.substreamsinfo.num_unpackstreams_folders = [1]
        else:
            self.header.main_streams.substreamsinfo.num_unpackstreams_folders[-1] += 1
        return foutsize, crc

    def write(self, fp: IO[bytes], f, assym, folder, callback=None):
        compressor = folder.get_compressor()
        if assym:
            link_target: str = self._find_link_target(f.origin)
            tgt: bytes = link_target.encode("utf-8")
            with io.BytesIO(tgt) as fd:
                if callback is not None:
                    callback.report_start(f.filename, str(len(tgt)))
                insize, foutsize, crc = compressor.compress(fd, fp, callback=callback)
        else:
            with f.origin.open(mode="rb") as fd:
                if callback is not None:
                    callback.report_start(f.filename, str(f.uncompressed))
                insize, foutsize, crc = compressor.compress(fd, fp, callback=callback)
        return self._after_write(insize, foutsize, crc)

    def writestr(self, fp: IO[bytes], f, folder, callback=None) -> Tuple[int, int]:
        compressor = folder.get_compressor()
        if callback is not None:
            callback.report_start(f.filename, str(f.uncompressed))
        fd: BinaryIO | None = f.data()
        if fd is None:
            return 0, 0
        insize, foutsize, crc = compressor.compress(fd, fp, callback=callback)
        return self._after_write(insize, foutsize, crc)

    def flush_archive(self, fp, folder):
        compressor = folder.get_compressor()
        foutsize = compressor.flush(fp)
        if len(self.files) > 0:
            if "maxsize" in self.header.files_info.files[self.last_file_index]:
                self.header.files_info.files[self.last_file_index]["maxsize"] += foutsize
            else:
                self.header.files_info.files[self.last_file_index]["maxsize"] = foutsize
        # Update size data in header
        self.header.main_streams.packinfo.numstreams += 1
        if self.header.main_streams.packinfo.enable_digests:
            self.header.main_streams.packinfo.crcs.append(compressor.digest)
            self.header.main_streams.packinfo.digestdefined.append(True)
        self.header.main_streams.packinfo.packsizes.append(compressor.packsize)
        folder.unpacksizes = compressor.unpacksizes

    def archive(self, fp: IO[bytes], files, folder, dereference: bool, callback: ArchiveCallback | None = None) -> None:
        """Run archive task for specified 7zip folder."""
        if self._archive_failed:
            raise RuntimeError("Cannot write to this archive because a previous write failed.")
        try:
            f = files[self.current_file_index]
            foutsize = 0
            if f.has_strdata():
                foutsize, crc = self.writestr(fp, f, folder, callback)
                self.header.files_info.files[self.current_file_index]["maxsize"] = foutsize
                self.header.files_info.files[self.current_file_index]["digest"] = crc
                self.last_file_index = self.current_file_index
            elif (f.is_symlink and not dereference) or not f.emptystream:
                foutsize, crc = self.write(fp, f, (f.is_symlink and not dereference), folder, callback)
                self.header.files_info.files[self.current_file_index]["maxsize"] = foutsize
                self.header.files_info.files[self.current_file_index]["digest"] = crc
                self.last_file_index = self.current_file_index
            elif callback is not None:
                callback.report_start(f.filename, "0")
                callback.report_update("0")
            self.current_file_index += 1
            if callback is not None:
                callback.report_end(f.filename, str(foutsize))
        except BaseException:
            self._archive_failed = True
            raise

    def register_filelike(self, id: int, fileish: MemIO | pathlib.Path | None) -> None:
        """register file-ish to worker."""
        self.target_filepath[id] = fileish

    def close(self):
        del self.header
        del self.files
        del self.concurrent
