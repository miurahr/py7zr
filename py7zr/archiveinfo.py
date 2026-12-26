#!/usr/bin/python -u
#
# p7zr library
#
# Copyright (c) 2019,2020 Hiroshi Miura <miurahr@linux.com>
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
import functools
import io
import operator
import os
import struct
from functools import reduce
from io import BytesIO
from itertools import accumulate
from operator import and_, or_
from struct import pack, unpack
from typing import Any, BinaryIO

from py7zr.compressor import SevenZipCompressor, SevenZipDecompressor
from py7zr.exceptions import Bad7zFile
from py7zr.helpers import ArchiveTimestamp, calculate_crc32
from py7zr.properties import DEFAULT_FILTERS, MAGIC_7Z, PROPERTY

MAX_LENGTH = 65536
MAX_NUMSTREAMS = 65536
# Absolute caps on counts read from the archive header.  These back up the
# relative "must fit in the bytes that remain" rule in check_count(); they
# matter where a single entry costs far more memory than the header bytes
# that declare it.
MAX_NUMFILES = 1 << 23  # 7-Zip allows 1 << 28, but py7zr spends a ~200 byte dict per entry
MAX_NUMFOLDERS = 1 << 20
MAX_SUBSTREAMS = 1 << 23  # summed over every folder
MAX_CODERS = 64  # 7-Zip's k_Scan_NumCoders_MAX
MAX_CODER_STREAMS = 64  # 7-Zip's k_Scan_NumCodersStreams_in_Folder_MAX
MAX_CODER_PROPERTIES = 1 << 20
MAX_HEADER_SIZE = 1 << 28  # decoded size of an encoded header
P7ZIP_MAJOR_VERSION = b"\x00"
P7ZIP_MINOR_VERSION = b"\x04"


class WriteWithCrc(io.RawIOBase):
    """Thin wrapper around a binary file that calculates CRC-32 on every write.

    Used when writing archive sections to compute the CRC of the header data
    before the final header CRC is written. Extends :class:`io.RawIOBase` and
    delegates all I/O operations to the underlying file while accumulating
    the CRC-32 digest.

    :ivar _fp: The underlying binary file object.
    :ivar digest: The running CRC-32 digest value, initialized to 0 and
        updated on each write.
    """

    def __init__(self, fp: BinaryIO):
        self._fp = fp
        self.digest = 0

    def write(self, data):
        self.digest = calculate_crc32(data, self.digest)
        return self._fp.write(data)

    def tell(self):
        return self._fp.tell()


def _remaining(file: BinaryIO) -> int | None:
    """Return the number of bytes between the current position and the end of file.

    Return None when that cannot be determined, in which case callers fall back
    to their absolute limit alone.
    """
    try:
        if not file.seekable():
            return None
        pos = file.tell()
        end = file.seek(0, os.SEEK_END)
        file.seek(pos, os.SEEK_SET)
    except (AttributeError, OSError, ValueError):  # pragma: no-cover
        return None
    return end - pos if end > pos else 0


def check_count(
    file: BinaryIO,
    count: int,
    what: str,
    bits_per_entry: int = 8,
    hard_max: int | None = None,
) -> int:
    """Reject a count read from the header before it is used to allocate.

    ``bits_per_entry`` is the smallest number of bits an entry can occupy in
    ``file``: 1 for a bit vector, 8 for a vector of UINT64 or bytes, 32 for
    CRCs.  A count that the remaining input cannot possibly back is refused, so
    a handful of header bytes can no longer ask for an arbitrarily large list.
    """
    if count < 0:
        raise Bad7zFile("%s value %d is negative" % (what, count))
    if hard_max is not None and count > hard_max:
        raise Bad7zFile("%s value %d exceeds limit %d" % (what, count, hard_max))
    remaining = _remaining(file)
    if remaining is not None and count > (remaining * 8) // bits_per_entry:
        raise Bad7zFile("%s value %d exceeds %d bytes remaining in archive header" % (what, count, remaining))
    return count


def read_crcs(file: BinaryIO, count: int) -> list[int]:
    check_count(file, count, "number of CRCs", bits_per_entry=32)
    data = file.read(4 * count)
    return [unpack("<L", data[i * 4 : i * 4 + 4])[0] for i in range(count)]


def write_crcs(file: BinaryIO | WriteWithCrc, crcs):
    for crc in crcs:
        write_uint32(file, crc)


def read_byte(file: BinaryIO) -> int:
    res = file.read(1)
    if len(res) != 1:
        raise Bad7zFile("truncated archive: expected 1 byte")
    return res[0]


def write_bytes(file: BinaryIO | WriteWithCrc, data: bytes):
    return file.write(data)


def write_byte(file: BinaryIO | WriteWithCrc, data):
    assert len(data) == 1
    return write_bytes(file, data)


def read_real_uint64(file: BinaryIO) -> tuple[int, bytes]:
    """read 8 bytes, return unpacked value as a little endian unsigned long long, and raw data."""
    res = file.read(8)
    if len(res) != 8:
        raise Bad7zFile("truncated archive: expected 8 bytes for a uint64")
    a = unpack("<Q", res)[0]
    return a, res


def read_uint32(file: BinaryIO) -> tuple[int, bytes]:
    """read 4 bytes, return unpacked value as a little endian unsigned long, and raw data."""
    res = file.read(4)
    if len(res) != 4:
        raise Bad7zFile("truncated archive: expected 4 bytes for a uint32")
    a = unpack("<L", res)[0]
    return a, res


def write_uint32(file: BinaryIO | WriteWithCrc, value):
    """write uint32 value in 4 bytes."""
    b = pack("<L", value)
    file.write(b)


def read_uint64(file: BinaryIO) -> int:
    """read UINT64, definition show in write_uint64()"""
    b = read_byte(file)
    if b == 255:
        return read_real_uint64(file)[0]
    blen = [
        (0b01111111, 0),
        (0b10111111, 1),
        (0b11011111, 2),
        (0b11101111, 3),
        (0b11110111, 4),
        (0b11111011, 5),
        (0b11111101, 6),
        (0b11111110, 7),
    ]
    mask = 0x80
    vlen = 8
    for v, length in blen:
        if b <= v:
            vlen = length
            break
        mask >>= 1
    if vlen == 0:
        return b & (mask - 1)
    val = file.read(vlen)
    if len(val) != vlen:
        raise Bad7zFile("truncated archive: expected %d bytes for a uint64" % vlen)
    value = int.from_bytes(val, byteorder="little")
    highpart = b & (mask - 1)
    return value + (highpart << (vlen * 8))


def write_real_uint64(file: BinaryIO | WriteWithCrc, value: int):
    """write 8 bytes, as an unsigned long long."""
    file.write(pack("<Q", value))


def write_uint64(file: BinaryIO | WriteWithCrc, value: int):
    """
    UINT64 means real UINT64 encoded with the following scheme:

    |  Size of encoding sequence depends from first byte:
    |  First_Byte  Extra_Bytes        Value
    |  (binary)
    |  0xxxxxxx               : ( xxxxxxx           )
    |  10xxxxxx    BYTE y[1]  : (  xxxxxx << (8 * 1)) + y
    |  110xxxxx    BYTE y[2]  : (   xxxxx << (8 * 2)) + y
    |  ...
    |  1111110x    BYTE y[6]  : (       x << (8 * 6)) + y
    |  11111110    BYTE y[7]  :                         y
    |  11111111    BYTE y[8]  :                         y
    """
    if value < 0x80:
        file.write(pack("B", value))
        return
    if value > 0xFFFFFFFFFFFFFF:
        file.write(b"\xff")
        file.write(value.to_bytes(8, "little"))
        return
    byte_length = (value.bit_length() + 7) // 8
    ba = bytearray(value.to_bytes(byte_length, "little"))
    high_byte = int(ba[-1])
    if high_byte < 2 << (8 - byte_length - 1):
        for x in range(byte_length - 1):
            high_byte |= 0x80 >> x
        file.write(pack("B", high_byte))
        file.write(ba[: byte_length - 1])
    else:
        mask = 0x80
        for x in range(byte_length):
            mask |= 0x80 >> x
        file.write(pack("B", mask))
        file.write(ba)


def read_boolean(file: BinaryIO, count: int, checkall: bool = False) -> list[bool]:
    # A bit vector spends one *bit* per entry, so the bound has to be counted in
    # bits.  This is defence in depth only: with checkall the all-defined byte
    # returns a count-sized list without reading any further, so the real bound
    # is the one applied to count where it was read.
    check_count(file, count, "boolean vector length", bits_per_entry=1)
    if checkall:
        all_defined = file.read(1)
        if all_defined != b"\x00":
            return [True] * count
    result = []
    b = 0
    mask = 0
    for i in range(count):
        if mask == 0:
            b = ord(file.read(1))
            mask = 0x80
        result.append(b & mask != 0)
        mask >>= 1
    return result


def write_boolean(file: BinaryIO | WriteWithCrc, booleans: list[bool], all_defined: bool = False):
    if all_defined and reduce(and_, booleans, True):
        file.write(b"\x01")
        return
    elif all_defined:
        file.write(b"\x00")
    o = bytearray(-(-len(booleans) // 8))
    for i, b in enumerate(booleans):
        if b:
            o[i // 8] |= 1 << (7 - i % 8)
    file.write(o)


def read_utf16(file: BinaryIO) -> str:
    """read a utf-16 string from file"""
    nul = False
    for i in range(MAX_LENGTH):
        ch = file.read(2)
        if len(ch) < 2:
            # without this the loop runs to MAX_LENGTH on a truncated name and
            # then seeks back past the start of the buffer
            raise Bad7zFile("truncated archive: unterminated utf-16 string")
        if ch == b"\x00\x00":
            nul = True
            break
    size = (i + 1) * 2
    file.seek(-size, 1)
    val = file.read(size)
    if nul:
        val = val[:-2]
    return val.decode("utf-16LE")


def write_utf16(file: BinaryIO | WriteWithCrc, val: str):
    """write a utf-16 string to file"""
    file.write(val.encode("utf-16LE"))
    file.write(b"\x00\x00")


def bits_to_bytes(bit_length: int) -> int:
    return -(-bit_length // 8)


class PackInfo:
    """Information about packed streams in a 7z archive.

    Represents the Pack Information section (id ``0x06``) of the 7z format,
    which describes the packed data streams including their positions, sizes,
    and CRCs. The ``packpos`` field indicates the offset from the end of the
    signature header to the start of the packed streams.

    :ivar packpos: Offset from the end of the signature header to the start
        of packed streams. Default is 0, meaning pack data starts immediately
        after the signature header.
    :ivar numstreams: Number of pack streams in the archive.
    :ivar packsizes: List of packed sizes for each stream in bytes.
    :ivar packpositions: Cumulative positions derived from ``packsizes``, used
        for random access within the pack data.
    :ivar crcs: List of CRC-32 values for each pack stream.
    :ivar digestdefined: List of booleans indicating whether a CRC is defined
        for each pack stream.
    :ivar enable_digests: ``True`` if any CRC digests are present for
        verification during extraction.
    """

    __slots__ = [
        "packpos",
        "numstreams",
        "packsizes",
        "packpositions",
        "crcs",
        "digestdefined",
        "enable_digests",
    ]

    def __init__(self) -> None:
        self.packpos: int = 0
        self.numstreams: int = 0
        self.packsizes: list[int] = []
        self.digestdefined: list[bool] = []
        self.crcs: list[int] = []
        self.enable_digests: bool = True

    @classmethod
    def retrieve(cls, file: BinaryIO):
        return cls()._read(file)

    def _read(self, file: BinaryIO):
        self.packpos = read_uint64(file)
        self.numstreams = read_uint64(file)
        if self.numstreams > MAX_NUMSTREAMS:
            raise Bad7zFile("numstreams value %d exceeds limit %d" % (self.numstreams, MAX_NUMSTREAMS))
        check_count(file, self.numstreams, "numstreams")
        pid = file.read(1)
        if pid == PROPERTY.SIZE:
            self.packsizes = [read_uint64(file) for _ in range(self.numstreams)]
            pid = file.read(1)
            if pid == PROPERTY.CRC:
                self.digestdefined = read_boolean(file, self.numstreams, True)
                for crcexist in self.digestdefined:
                    self.enable_digests = True
                    if crcexist:
                        self.crcs.append(read_uint32(file)[0])
                pid = file.read(1)
        if pid != PROPERTY.END:
            raise Bad7zFile("end id expected but %s found" % repr(pid))  # pragma: no-cover  # noqa
        self.packpositions: list[int] = list(accumulate(self.packsizes, initial=0))
        self.enable_digests = len(self.crcs) > 0
        return self

    def write(self, file: BinaryIO | WriteWithCrc):
        assert self.packpos is not None
        assert self.numstreams == len(self.packsizes)
        write_byte(file, PROPERTY.PACK_INFO)
        write_uint64(file, self.packpos)
        write_uint64(file, self.numstreams)
        write_byte(file, PROPERTY.SIZE)
        for size in self.packsizes:
            write_uint64(file, size)
        self.enable_digests = functools.reduce(operator.or_, self.digestdefined, self.enable_digests)
        if self.enable_digests:
            assert len(self.crcs) == self.numstreams
            write_byte(file, PROPERTY.CRC)
            write_boolean(file, self.digestdefined, True)
            for i in range(self.numstreams):
                if self.digestdefined[i]:
                    write_uint32(file, self.crcs[i])
        write_byte(file, PROPERTY.END)


class Bond:
    """Represent a binding between two coders in a folder.

    A bond connects the output stream of one coder to the input stream of
    another, forming a compression pipeline. For example, in a LZMA2+BCJ
    filter chain, the BCJ output is bonded to the LZMA2 input.

    :ivar incoder: Index of the coder that receives the bonded input.
    :ivar outcoder: Index of the coder whose output is bonded.
    """

    def __init__(self, incoder, outcoder):
        self.incoder = incoder
        self.outcoder = outcoder


class Folder:
    """A folder represents a collection of coders processing compressed data.

    In the 7z format, a folder is a logical grouping of one or more coders
    (compression methods) that form a pipeline. Each folder contains the
    coder definitions, binding pairs between coders, unpack sizes, and
    optional CRC verification data.

    :ivar unpacksizes: List of uncompressed sizes for each output stream
        of each coder in the folder.
    :ivar coders: List of coder dictionaries, each containing ``method``,
        ``numinstreams``, ``numoutstreams``, and optional ``properties``.
    :ivar bindpairs: List of :class:`Bond` objects connecting coder outputs
        to coder inputs within the folder.
    :ivar packed_indices: List of indices for packed streams when there are
        multiple external packed streams.
    :ivar solid: ``True`` if the folder contains multiple files (solid
        compression).
    :ivar digestdefined: ``True`` if a CRC digest is defined for the folder.
    :ivar crc: CRC-32 value for the folder's unpacked data, or ``None`` if
        no CRC is stored.
    :ivar decompressor: The :class:`~py7zr.compressor.SevenZipDecompressor` instance for
        reading this folder, lazily created.
    :ivar compressor: The :class:`~py7zr.compressor.SevenZipCompressor` instance for writing
        this folder, set during preparation.
    :ivar files: Reference to the files contained in this folder.
    :ivar password: Password for encrypted folders, or ``None`` if not
        encrypted.
    """

    __slots__ = [
        "unpacksizes",
        "solid",
        "coders",
        "digestdefined",
        "num_bindpairs",
        "num_packedstreams",
        "bindpairs",
        "packed_indices",
        "crc",
        "compressor",
        "decompressor",
        "files",
        "password",
    ]

    def __init__(self) -> None:
        self.unpacksizes: list[int] = []
        self.coders: list[dict[str, Any]] = []
        self.bindpairs: list[Bond] = []
        self.packed_indices: list[int] = []
        # calculated values
        # internal values
        self.solid: bool = False
        self.digestdefined: bool = False
        self.crc: int | None = None
        # compress/decompress objects
        self.decompressor: SevenZipDecompressor | None = None
        self.compressor: SevenZipCompressor | None = None
        self.files: list[Any] = []
        # encryption
        self.password: str | None = None

    @classmethod
    def retrieve(cls, file: BinaryIO):
        obj = cls()
        obj._read(file)
        return obj

    def _read(self, file: BinaryIO) -> None:
        num_coders = check_count(file, read_uint64(file), "num_coders", hard_max=MAX_CODERS)
        if num_coders == 0:
            raise Bad7zFile("folder without coder")
        totalin = 0
        totalout = 0
        for _ in range(num_coders):
            b = read_byte(file)
            methodsize = b & 0xF
            iscomplex = b & 0x10 == 0x10
            hasattributes = b & 0x20 == 0x20
            if methodsize > 0:
                c: dict[str, Any] = {"method": file.read(methodsize)}
            else:
                c = {"method": b"\x00"}
            if iscomplex:
                c["numinstreams"] = check_count(file, read_uint64(file), "numinstreams", hard_max=MAX_CODER_STREAMS)
                c["numoutstreams"] = check_count(file, read_uint64(file), "numoutstreams", hard_max=MAX_CODER_STREAMS)
            else:
                c["numinstreams"] = 1
                c["numoutstreams"] = 1
            totalin += c["numinstreams"]
            totalout += c["numoutstreams"]
            # Bound the running totals too: num_bindpairs below is derived from
            # totalout and drives both a loop and the quadratic scan at the end.
            if totalin > MAX_CODER_STREAMS or totalout > MAX_CODER_STREAMS:
                raise Bad7zFile("folder declares more than %d streams" % MAX_CODER_STREAMS)
            if hasattributes:
                proplen = check_count(file, read_uint64(file), "coder property length", hard_max=MAX_CODER_PROPERTIES)
                c["properties"] = file.read(proplen)
            else:
                c["properties"] = None
            self.coders.append(c)
        num_bindpairs = totalout - 1
        for i in range(num_bindpairs):
            bond = Bond(
                read_uint64(file),
                read_uint64(file),
            )
            if bond.incoder >= totalin or bond.outcoder >= totalout:
                raise Bad7zFile("folder bind pair refers to a stream that does not exist")
            self.bindpairs.append(bond)
        num_packedstreams = totalin - num_bindpairs
        if num_packedstreams < 1:
            raise Bad7zFile("folder declares %d packed streams" % num_packedstreams)
        if num_packedstreams == 1:
            bound_in = {bond.incoder for bond in self.bindpairs}
            for i in range(totalin):
                if i not in bound_in:  # there is no in_bin_pair
                    self.packed_indices.append(i)
        else:
            for i in range(num_packedstreams):
                self.packed_indices.append(read_uint64(file))

    def prepare_coderinfo(self, filters):
        self.compressor = SevenZipCompressor(filters=filters, password=self.password)
        self.coders = self.compressor.coders
        assert len(self.coders) > 0
        self.solid = True
        self.digestdefined = False
        num_bindpairs = sum([c["numoutstreams"] for c in self.coders]) - 1
        self.bindpairs = [Bond(incoder=i + 1, outcoder=i) for i in range(num_bindpairs)]
        # Only simple codecs are support, assert it
        assert sum([c["numinstreams"] for c in self.coders]) == sum([c["numoutstreams"] for c in self.coders])

    def write(self, file: BinaryIO):
        num_coders = len(self.coders)
        write_uint64(file, num_coders)
        for i, c in enumerate(self.coders):
            id = c["method"]  # type: bytes
            id_size = len(id) & 0x0F
            iscomplex = 0x10 if not self.is_simple(c) else 0x00
            hasattributes = 0x20 if c["properties"] is not None else 0x00
            flag = struct.pack("B", id_size | iscomplex | hasattributes)
            write_byte(file, flag)
            write_bytes(file, id[:id_size])
            if not self.is_simple(c):  # pragma: no-cover  # Only support simple coders
                write_uint64(file, c["numinstreams"])
                write_uint64(file, c["numoutstreams"])
            if c["properties"] is not None:
                write_uint64(file, len(c["properties"]))
                write_bytes(file, c["properties"])
        for bond in self.bindpairs:
            write_uint64(file, bond.incoder)
            write_uint64(file, bond.outcoder)
        if (
            sum([c["numinstreams"] for c in self.coders]) - sum([c["numoutstreams"] for c in self.coders]) > 0
        ):  # pragma: no-cover  # noqa
            for pi in self.packed_indices:
                write_uint64(file, pi)

    def is_simple(self, coder):
        return coder["numinstreams"] == 1 and coder["numoutstreams"] == 1

    def get_decompressor(self, packsize: int, reset: bool = False) -> SevenZipDecompressor:
        if self.decompressor is not None and not reset:
            return self.decompressor
        else:
            self.decompressor = SevenZipDecompressor(self.coders, packsize, self.unpacksizes, self.crc, self.password)
            return self.decompressor

    def get_compressor(self) -> SevenZipCompressor:
        assert self.compressor
        return self.compressor

    def get_unpack_size(self) -> int:
        if self.unpacksizes is None:
            return 0
        bound_out = {bond.outcoder for bond in self.bindpairs}
        for i in range(len(self.unpacksizes) - 1, -1, -1):
            if i not in bound_out:
                return self.unpacksizes[i]
        return self.unpacksizes[-1]

    def _find_in_bin_pair(self, index: int) -> int:
        for idx, bond in enumerate(self.bindpairs):
            if bond.incoder == index:
                return idx
        return -1

    def _find_out_bin_pair(self, index: int) -> int:
        for idx, bond in enumerate(self.bindpairs):
            if bond.outcoder == index:
                return idx
        return -1


class UnpackInfo:
    """Information about unpacking multiple folders in a 7z archive.

    Represents the Unpack Information section (id ``0x04``) of the 7z format,
    which contains the folder definitions and coder unpack sizes. Each folder
    describes a compression pipeline with one or more coders.

    :ivar numfolders: Number of folders in the archive.
    :ivar folders: List of :class:`Folder` objects, each representing a
        compressed data stream with its coders and bindings.
    :ivar datastreamidx: Index for external folder data (rarely used; most
        archives store folder data inline).
    """

    __slots__ = ["numfolders", "folders", "datastreamidx"]

    @classmethod
    def retrieve(cls, file: BinaryIO):
        obj = cls()
        obj._read(file)
        return obj

    def __init__(self):
        self.numfolders: int = 0
        self.folders = []
        self.datastreamidx = None

    def _read(self, file: BinaryIO):
        pid = file.read(1)
        if pid != PROPERTY.FOLDER:
            raise Bad7zFile(f"folder id expected but {repr(pid)} found")  # pragma: no-cover
        self.numfolders = read_uint64(file)
        self.folders = []
        external = read_byte(file)
        # The check belongs inside each branch, after the seek: in the external
        # case the folders live elsewhere in the stream.
        if external == 0x00:
            check_count(file, self.numfolders, "numfolders", hard_max=MAX_NUMFOLDERS)
            self.folders = [Folder.retrieve(file) for _ in range(self.numfolders)]
        else:  # pragma: no-cover  # there is no live example
            datastreamidx = read_uint64(file)
            current_pos = file.tell()
            file.seek(datastreamidx, 0)
            check_count(file, self.numfolders, "numfolders", hard_max=MAX_NUMFOLDERS)
            self.folders = [Folder.retrieve(file) for _ in range(self.numfolders)]
            file.seek(current_pos, 0)
        self._retrieve_coders_info(file)

    def _retrieve_coders_info(self, file: BinaryIO):
        pid = file.read(1)
        if pid != PROPERTY.CODERS_UNPACK_SIZE:
            raise Bad7zFile(f"coders unpack size id expected but {repr(pid)} found")  # pragma: no-cover
        for folder in self.folders:
            for c in folder.coders:
                for _ in range(c["numoutstreams"]):
                    folder.unpacksizes.append(read_uint64(file))
        pid = file.read(1)
        if pid == PROPERTY.CRC:
            defined = read_boolean(file, self.numfolders, checkall=True)
            crcs = read_crcs(file, self.numfolders)
            for idx, folder in enumerate(self.folders):
                folder.digestdefined = defined[idx]
                folder.crc = crcs[idx]
            pid = file.read(1)
        if pid != PROPERTY.END:
            raise Bad7zFile(f"end id expected but 0x{ord(pid):02x} found at 0x{file.tell():08x}")  # pragma: no-cover  # noqa

    def write(self, file: BinaryIO | WriteWithCrc):
        assert self.numfolders == len(self.folders)
        file.write(PROPERTY.UNPACK_INFO)
        file.write(PROPERTY.FOLDER)
        write_uint64(file, self.numfolders)
        write_byte(file, b"\x00")
        for folder in self.folders:
            folder.write(file)
        # If support external entity, we may write
        # self.datastreamidx here.
        # folder data will be written in another place.
        #   write_byte(file, b'\x01')
        #   assert self.datastreamidx is not None
        #   write_uint64(file, self.datastreamidx)
        write_byte(file, PROPERTY.CODERS_UNPACK_SIZE)
        for folder in self.folders:
            for s in folder.unpacksizes:
                write_uint64(file, s)
        # FIXME: write CRCs here.
        write_byte(file, PROPERTY.END)


class SubstreamsInfo:
    """Information about substreams within folders.

    Represents the Substreams Information section (id ``0x09``) of the 7z
    format. When a folder contains multiple files (solid compression), this
    section defines how the folder's output is divided into individual file
    substreams, including their unpack sizes and CRCs.

    :ivar digests: List of CRC-32 values for each substream.
    :ivar digestsdefined: List of booleans indicating whether a CRC is
        defined for each substream.
    :ivar unpacksizes: List of unpacked sizes for each substream.
    :ivar num_unpackstreams_folders: List of substream counts per folder.
        A value of 1 means the folder contains a single file; a value greater
        than 1 means the folder is solid.
    """

    __slots__ = [
        "digests",
        "digestsdefined",
        "unpacksizes",
        "num_unpackstreams_folders",
    ]

    def __init__(self):
        self.digests: list[int] = []
        self.digestsdefined: list[bool] = []
        self.unpacksizes: list[int] | None = None
        self.num_unpackstreams_folders: list[int] = []

    @classmethod
    def retrieve(cls, file: BinaryIO, numfolders: int, folders: list[Folder]):
        obj = cls()
        obj._read(file, numfolders, folders)
        return obj

    def _read(self, file: BinaryIO, numfolders: int, folders: list[Folder]):
        check_count(file, numfolders, "numfolders", hard_max=MAX_NUMFOLDERS)
        pid = file.read(1)
        if pid == PROPERTY.NUM_UNPACK_STREAM:
            # Check the running total, not each entry: the sum is what sizes the
            # digest vectors below, and folders * remaining would be quadratic.
            self.num_unpackstreams_folders = []
            total_unpackstreams = 0
            for _ in range(numfolders):
                num_unpackstreams = read_uint64(file)
                total_unpackstreams += num_unpackstreams
                check_count(file, total_unpackstreams, "total number of unpack streams", hard_max=MAX_SUBSTREAMS)
                self.num_unpackstreams_folders.append(num_unpackstreams)
            pid = file.read(1)
        else:
            self.num_unpackstreams_folders = [1] * numfolders
        if pid == PROPERTY.SIZE:
            self.unpacksizes = []
            for i in range(len(self.num_unpackstreams_folders)):
                if self.num_unpackstreams_folders[i] == 0:
                    continue
                totalsize = 0  # type: int
                for j in range(1, self.num_unpackstreams_folders[i]):
                    size = read_uint64(file)
                    self.unpacksizes.append(size)
                    totalsize += size
                self.unpacksizes.append(folders[i].get_unpack_size() - totalsize)
            pid = file.read(1)
        else:
            # SIZE is omitted when no folder has more than one substream
            self.unpacksizes = [f.get_unpack_size() for f, n in zip(folders, self.num_unpackstreams_folders) if n > 0]
        num_digests = 0
        num_digests_total = 0
        for i in range(numfolders):
            numsubstreams = self.num_unpackstreams_folders[i]
            if numsubstreams != 1 or not folders[i].digestdefined:
                num_digests += numsubstreams
            num_digests_total += numsubstreams
        if pid == PROPERTY.CRC:
            defined = read_boolean(file, num_digests, checkall=True)
            crcs = read_crcs(file, num_digests)
            didx = 0
            for i in range(numfolders):
                folder = folders[i]
                numsubstreams = self.num_unpackstreams_folders[i]
                if numsubstreams == 1 and folder.digestdefined and folder.crc is not None:
                    self.digestsdefined.append(True)
                    self.digests.append(folder.crc)
                else:
                    for j in range(numsubstreams):
                        self.digestsdefined.append(defined[didx])
                        self.digests.append(crcs[didx])
                        didx += 1
            pid = file.read(1)
        if pid != PROPERTY.END:
            raise Bad7zFile(f"end id expected but {repr(pid)} found")  # pragma: no-cover
        if not self.digestsdefined:
            self.digestsdefined = [False] * num_digests_total
            self.digests = [0] * num_digests_total

    def write(self, file: BinaryIO | WriteWithCrc):
        if len(self.num_unpackstreams_folders) == 0:  # pragma: no-cover  # nothing to write
            return
        write_byte(file, PROPERTY.SUBSTREAMS_INFO)
        solid = functools.reduce(lambda x, y: x or (y != 1), self.num_unpackstreams_folders, False)
        if solid:
            write_byte(file, PROPERTY.NUM_UNPACK_STREAM)
            for n in self.num_unpackstreams_folders:
                write_uint64(file, n)
        has_multi = functools.reduce(lambda x, y: x or (y > 1), self.num_unpackstreams_folders, False)
        if has_multi:
            assert self.unpacksizes
            write_byte(file, PROPERTY.SIZE)
            idx = 0
            for i, num in enumerate(self.num_unpackstreams_folders):
                for j in range(num):
                    if j + 1 != num:
                        write_uint64(file, self.unpacksizes[idx])
                    idx += 1
        if functools.reduce(lambda x, y: x or y, self.digestsdefined, False):
            write_byte(file, PROPERTY.CRC)
            write_boolean(file, self.digestsdefined, all_defined=True)
            write_crcs(file, self.digests)
        write_byte(file, PROPERTY.END)


class StreamsInfo:
    """Top-level information about all compressed streams in a 7z archive.

    Represents the Main Streams Information section (id ``0x08``) of the 7z
    format. It combines pack information, unpack information, and substream
    information into a single structure that describes the complete data
    layout of the archive.

    :ivar packinfo: :class:`PackInfo` describing packed stream sizes, positions,
        and CRCs, or ``None`` if the archive is empty.
    :ivar unpackinfo: :class:`UnpackInfo` describing folder definitions and
        coder pipelines, or ``None`` if the archive is empty.
    :ivar substreamsinfo: :class:`SubstreamsInfo` describing how folders are
        divided into individual file substreams, or ``None`` if not present.
    """

    __slots__ = ["packinfo", "unpackinfo", "substreamsinfo"]

    def __init__(self):
        self.packinfo: PackInfo | None = None
        self.unpackinfo: UnpackInfo | None = None
        self.substreamsinfo: SubstreamsInfo | None = None

    @classmethod
    def retrieve(cls, file: BinaryIO):
        obj = cls()
        obj.read(file)
        return obj

    def read(self, file: BinaryIO) -> None:
        pid = file.read(1)
        if pid == PROPERTY.PACK_INFO:
            self.packinfo = PackInfo.retrieve(file)
            pid = file.read(1)
        if pid == PROPERTY.UNPACK_INFO:
            self.unpackinfo = UnpackInfo.retrieve(file)
            pid = file.read(1)
        if pid == PROPERTY.SUBSTREAMS_INFO:
            if self.unpackinfo is None:
                raise Bad7zFile("Header is broken")
            self.substreamsinfo = SubstreamsInfo.retrieve(file, self.unpackinfo.numfolders, self.unpackinfo.folders)
            pid = file.read(1)
        if pid != PROPERTY.END:
            raise Bad7zFile(f"end id expected but {repr(pid)} found")  # pragma: no-cover

    def write(self, file: BinaryIO | WriteWithCrc):
        write_byte(file, PROPERTY.MAIN_STREAMS_INFO)
        if self.packinfo is not None:
            self.packinfo.write(file)
        if self.unpackinfo is not None:
            self.unpackinfo.write(file)
        if self.substreamsinfo is not None:
            self.substreamsinfo.write(file)
        write_byte(file, PROPERTY.END)


class HeaderStreamsInfo(StreamsInfo):
    """StreamsInfo variant used for encoding the archive header itself.

    When the archive header is compressed or encrypted, it is treated as a
    separate packed stream. This class extends :class:`StreamsInfo` to write
    the encoded header format (id ``0x02``) with its own pack and unpack
    information.

    The header is always stored in a single folder with one coder, and the
    ``packpos`` is calculated as the offset from the signature header end
    to the encoded header data.
    """

    def __init__(self):
        super().__init__()
        self.packinfo: PackInfo = PackInfo()
        self.unpackinfo: UnpackInfo = UnpackInfo()
        self.unpackinfo.numfolders = 1

    def write(self, file: BinaryIO | WriteWithCrc):
        write_byte(file, PROPERTY.ENCODED_HEADER)
        self.packinfo.write(file)
        self.unpackinfo.write(file)
        write_byte(file, PROPERTY.END)


class FilesInfo:
    """File properties stored in the 7z archive header.

    Represents the Files Information section (id ``0x07``) of the 7z format.
    Contains metadata for every file and directory in the archive, including
    names, timestamps, attributes, and empty file flags.

    :ivar files: List of file property dictionaries. Each dictionary contains
        keys such as ``filename``, ``attributes``, ``lastwritetime``,
        ``emptystream``, and optionally ``startpos``.
    :ivar emptyfiles: List of booleans indicating whether each empty stream
        is an empty file (as opposed to an empty directory).
    :ivar antifiles: List of booleans for anti-files (used in archive
        diff/update operations), or ``None`` if not present.
    """

    __slots__ = ["files", "emptyfiles", "antifiles"]

    def __init__(self):
        self.files: list[dict[str, Any]] = []
        self.emptyfiles: list[bool] = []
        self.antifiles = None

    @classmethod
    def retrieve(cls, file: BinaryIO):
        obj = cls()
        obj._read(file)
        return obj

    def _read(self, fp: BinaryIO):
        numfiles = check_count(fp, read_uint64(fp), "numfiles", hard_max=MAX_NUMFILES)
        self.files = [{"emptystream": False} for _ in range(numfiles)]
        numemptystreams = 0
        while True:
            prop = fp.read(1)
            if prop == PROPERTY.END:
                break
            size = check_count(fp, read_uint64(fp), "property size")
            if prop == PROPERTY.DUMMY:
                # Added by newer versions of 7z to adjust padding.
                fp.seek(size, os.SEEK_CUR)
                continue
            buffer = io.BytesIO(fp.read(size))
            if prop == PROPERTY.EMPTY_STREAM:
                isempty = read_boolean(buffer, numfiles, checkall=False)
                list(map(lambda x, y: x.update({"emptystream": y}), self.files, isempty))
                numemptystreams += isempty.count(True)
            elif prop == PROPERTY.EMPTY_FILE:
                self.emptyfiles = read_boolean(buffer, numemptystreams, checkall=False)
            elif prop == PROPERTY.NAME:
                external = buffer.read(1)
                if external == b"\x00":
                    self._read_name(buffer)
                else:  # pragma: no-cover
                    dataindex = read_uint64(buffer)
                    current_pos = fp.tell()
                    fp.seek(dataindex, 0)
                    self._read_name(fp)
                    fp.seek(current_pos, 0)
            elif prop == PROPERTY.CREATION_TIME:
                self._read_times(buffer, "creationtime")
            elif prop == PROPERTY.LAST_ACCESS_TIME:
                self._read_times(buffer, "lastaccesstime")
            elif prop == PROPERTY.LAST_WRITE_TIME:
                self._read_times(buffer, "lastwritetime")
            elif prop == PROPERTY.ATTRIBUTES:
                defined = read_boolean(buffer, numfiles, checkall=True)
                external = buffer.read(1)
                if external == b"\x00":
                    self._read_attributes(buffer, defined)
                else:  # pragma: no-cover
                    dataindex = read_uint64(buffer)
                    # try to read external data
                    current_pos = fp.tell()
                    fp.seek(dataindex, 0)
                    self._read_attributes(fp, defined)
                    fp.seek(current_pos, 0)
            elif prop == PROPERTY.START_POS:
                self._read_start_pos(buffer)
            else:
                raise Bad7zFile(f"invalid type {repr(prop)}")  # pragma: no-cover

    def _read_name(self, buffer: BinaryIO) -> None:
        for f in self.files:
            f["filename"] = read_utf16(buffer).replace("\\", "/")

    def _read_attributes(self, buffer: BinaryIO, defined: list[bool]) -> None:
        for idx, f in enumerate(self.files):
            f["attributes"] = read_uint32(buffer)[0] if defined[idx] else None

    def _read_times(self, fp: BinaryIO, name: str) -> None:
        defined = read_boolean(fp, len(self.files), checkall=True)
        # NOTE: the "external" flag is currently ignored, should be 0x00
        external = fp.read(1)
        assert external == b"\x00"
        for i, f in enumerate(self.files):
            f[name] = ArchiveTimestamp(read_real_uint64(fp)[0]) if defined[i] else None

    def _read_start_pos(self, fp: BinaryIO) -> None:
        defined = read_boolean(fp, len(self.files), checkall=True)
        # External StartPos data is not supported.
        external = fp.read(1)
        if external != b"\x00":
            raise Bad7zFile("Invalid StartPos external flag")
        for i, f in enumerate(self.files):
            f["startpos"] = read_real_uint64(fp)[0] if defined[i] else None

    def _write_times(self, fp: BinaryIO | WriteWithCrc, propid, name: str) -> None:
        write_byte(fp, propid)
        defined: list[bool] = []
        num_defined = 0
        for f in self.files:
            if name in f.keys():
                if f[name] is not None:
                    defined.append(True)
                    num_defined += 1
                    continue
            defined.append(False)
        size = num_defined * 8 + 2
        if not reduce(and_, defined, True):
            size += bits_to_bytes(num_defined)
        write_uint64(fp, size)
        write_boolean(fp, defined, all_defined=True)
        write_byte(fp, b"\x00")
        for i, file in enumerate(self.files):
            if defined[i]:
                write_real_uint64(fp, file[name])
            else:
                pass

    def _write_prop_bool_vector(self, fp: BinaryIO | WriteWithCrc, propid, vector) -> None:
        write_byte(fp, propid)
        write_boolean(fp, vector, all_defined=False)

    @staticmethod
    def _are_there(vector) -> bool:
        if vector is not None:
            if functools.reduce(or_, vector, False):
                return True
        return False

    def _write_names(self, file: BinaryIO | WriteWithCrc):
        name_defined = 0
        names = []
        name_size = 0
        for f in self.files:
            if f.get("filename", None) is not None:
                name_defined += 1
                names.append(f["filename"])
                name_size += len(f["filename"].encode("utf-16LE")) + 2  # len(str + NULL_WORD)
        if name_defined > 0:
            write_byte(file, PROPERTY.NAME)
            write_uint64(file, name_size + 1)
            write_byte(file, b"\x00")
            for n in names:
                write_utf16(file, n)

    def _write_attributes(self, file):
        defined: list[bool] = []
        num_defined = 0
        for f in self.files:
            if "attributes" in f.keys() and f["attributes"] is not None:
                defined.append(True)
                num_defined += 1
            else:
                defined.append(False)
        size = num_defined * 4 + 2
        if num_defined != len(defined):
            size += bits_to_bytes(num_defined)
        write_byte(file, PROPERTY.ATTRIBUTES)
        write_uint64(file, size)
        write_boolean(file, defined, all_defined=True)
        write_byte(file, b"\x00")
        for i, f in enumerate(self.files):
            if defined[i]:
                write_uint32(file, f["attributes"])

    def write(self, file: BinaryIO | WriteWithCrc):
        assert self.files is not None
        write_byte(file, PROPERTY.FILES_INFO)
        numfiles = len(self.files)
        write_uint64(file, numfiles)
        emptystreams = []  # List[bool]
        for f in self.files:
            emptystreams.append(f["emptystream"])
        if self._are_there(emptystreams):
            write_byte(file, PROPERTY.EMPTY_STREAM)
            write_uint64(file, bits_to_bytes(numfiles))
            write_boolean(file, emptystreams, all_defined=False)
        elif self._are_there(self.emptyfiles):
            self._write_prop_bool_vector(file, PROPERTY.EMPTY_FILE, self.emptyfiles)
        # padding
        pos = file.tell()
        padlen = -pos & 3  # padlen = 4 - pos % 4 if pos % 4 > 0 else 0
        if 2 >= padlen > 0:
            padlen += 4
        if padlen > 2:
            write_byte(file, PROPERTY.DUMMY)
            write_byte(file, (padlen - 2).to_bytes(1, "little"))
            write_bytes(file, bytes(padlen - 2))
        # Name
        self._write_names(file)
        # timestamps
        # self._write_times(file, PROPERTY.CREATION_TIME, 'creationtime')
        # self._write_times(file, PROPERTY.LAST_ACCESS_TIME, 'lastaccesstime')
        self._write_times(file, PROPERTY.LAST_WRITE_TIME, "lastwritetime")
        # start_pos
        # FIXME: TBD
        # attribute
        self._write_attributes(file)
        write_byte(file, PROPERTY.END)


class Header:
    """The main archive header containing all metadata for a 7z archive.

    The header is the central structure that ties together the streams
    information, file properties, and encoding/encryption settings. It can
    be stored raw or encoded (compressed and/or encrypted) within the archive.

    :ivar solid: ``True`` if the archive uses solid compression.
    :ivar main_streams: :class:`StreamsInfo` describing all packed and unpacked
        streams, or ``None`` for an empty archive.
    :ivar files_info: :class:`FilesInfo` containing file metadata, or ``None``
        for an empty archive.
    :ivar size: Total size of the header data in bytes, including the
        signature header and encoded header database.
    :ivar _start_pos: Byte offset where the header data begins in the file.
    :ivar password: Password for header encryption, or ``None`` if not
        encrypted.
    :ivar _initialized: ``True`` if the header has been initialized for
        writing via ``initialize()``.
    :ivar filters: Compression filter configuration for header encoding.
    """

    __slot__ = ["solid", "main_streams", "files_info", "size", "_start_pos", "_initialized", "filters"]

    def __init__(self) -> None:
        self.solid: bool = False
        self.main_streams: StreamsInfo | None = None
        self.files_info: FilesInfo | None = None
        self.size: int = 0
        self._start_pos: int = 0
        self.password: str | None = None
        self._initialized: bool = False
        self.filters: list[dict[str, int]] | None = None

    @classmethod
    def retrieve(cls, fp: BinaryIO, buffer: BytesIO, start_pos: int, password=None):
        obj = cls()
        obj._read(fp, buffer, start_pos, password)
        return obj

    def _read(self, fp: BinaryIO, buffer: BytesIO, start_pos: int, password) -> None:
        """
        Decode header data or encoded header data from buffer.
        When buffer consist of encoded buffer, it get stream data
        from it and call itself recursively
        """
        self._start_pos = start_pos
        fp.seek(self._start_pos)
        pid = buffer.read(1)
        if not pid:
            # empty archive
            return
        if pid == PROPERTY.HEADER:
            self._extract_header_info(buffer)
            return
        if pid != PROPERTY.ENCODED_HEADER:
            raise TypeError(f"Unknown field: {repr(pid)}")  # pragma: no-cover
        # get from encoded header
        streams = HeaderStreamsInfo.retrieve(buffer)
        if not streams.packinfo.packsizes or not streams.unpackinfo.folders:
            raise Bad7zFile("encoded header without packed stream")
        buffer2 = io.BytesIO()
        src_start = self._start_pos
        decoded_size = 0
        for folder in streams.unpackinfo.folders:
            uncompressed = folder.unpacksizes
            if not isinstance(uncompressed, (list, tuple)):
                uncompressed = [uncompressed] * len(folder.coders)
            compressed_size = streams.packinfo.packsizes[0]
            uncompressed_size = uncompressed[-1]
            decoded_size += uncompressed_size
            if uncompressed_size < 0 or decoded_size > MAX_HEADER_SIZE:
                raise Bad7zFile("decoded header size exceeds limit %d" % MAX_HEADER_SIZE)
            folder.password = password
            src_start += streams.packinfo.packpos
            fp.seek(src_start, 0)
            decompressor = folder.get_decompressor(compressed_size)
            remaining = uncompressed_size
            folder_data = bytearray()
            while remaining > 0:
                # Once the packed stream is exhausted, the decompressor keeps
                # returning b"" forever, so bail out instead of spinning when an
                # iteration makes no progress at either end.
                before = decompressor.consumed
                decompressed = decompressor.decompress(fp, max_length=remaining)
                if decompressed:
                    folder_data += decompressed
                    remaining -= len(decompressed)
                elif decompressor.consumed == before:
                    raise Bad7zFile("truncated or corrupted encoded header")
            self.size += compressed_size
            src_start += compressed_size
            if folder.digestdefined:
                streams.packinfo.enable_digests = True
                if folder.crc != calculate_crc32(folder_data):
                    raise Bad7zFile("invalid block data")
            buffer2.write(folder_data)
        buffer2.seek(0, 0)
        pid = buffer2.read(1)
        if pid != PROPERTY.HEADER:
            raise TypeError(f"Unknown field: {repr(pid)}")  # pragma: no-cover
        self._extract_header_info(buffer2)

    def _encode_header(self, file: BinaryIO, afterheader: int, filters):
        startpos = file.tell()
        packpos = startpos - afterheader
        buf = io.BytesIO()
        _, raw_header_len, raw_crc = self.write(buf, 0, False)
        folder = Folder()
        folder.password = self.password
        folder.prepare_coderinfo(filters=filters)
        assert folder.compressor is not None
        headerstreams = HeaderStreamsInfo()
        headerstreams.unpackinfo.folders = [folder]
        headerstreams.packinfo.packpos = packpos
        headerstreams.packinfo.enable_digests = False
        folder.crc = raw_crc
        folder.unpacksizes = [raw_header_len]
        compressor = folder.get_compressor()
        buf.seek(0, 0)
        _, _, _ = compressor.compress(buf, file)
        compressor.flush(file)
        #
        headerstreams.packinfo.numstreams = 1
        headerstreams.packinfo.packsizes = [compressor.packsize]
        headerstreams.packinfo.crcs = [compressor.digest]
        # actual header start position
        startpos = file.tell()
        crcfile = WriteWithCrc(file)
        headerstreams.write(crcfile)
        digest = crcfile.digest
        return startpos, digest

    def write(self, file: BinaryIO, afterheader: int, encoded=True, encrypted=False):
        startpos = file.tell()
        if encrypted:
            filters = DEFAULT_FILTERS.ENCRYPTED_HEADER_FILTER
            startpos, headercrc = self._encode_header(file, afterheader, filters)
        elif encoded:
            filters = DEFAULT_FILTERS.ENCODED_HEADER_FILTER
            startpos, headercrc = self._encode_header(file, afterheader, filters)
        else:
            crcfile = WriteWithCrc(file)
            write_byte(crcfile, PROPERTY.HEADER)
            if self.main_streams is not None:
                self.main_streams.write(crcfile)
            if self.files_info is not None:
                self.files_info.write(crcfile)
            write_byte(crcfile, PROPERTY.END)
            headercrc = crcfile.digest
        endpos = file.tell()
        header_len = endpos - startpos
        return startpos, header_len, headercrc

    def _extract_header_info(self, fp: BinaryIO) -> None:
        pid = fp.read(1)
        if pid == PROPERTY.MAIN_STREAMS_INFO:
            self.main_streams = StreamsInfo.retrieve(fp)
            pid = fp.read(1)
        if pid == PROPERTY.FILES_INFO:
            self.files_info = FilesInfo.retrieve(fp)
            pid = fp.read(1)
        if pid != PROPERTY.END:
            raise Bad7zFile(f"end id expected but {repr(pid)} found")  # pragma: no-cover

    @staticmethod
    def build_header(filters, password):
        header = Header()
        header.password = password
        header.filters = filters
        return header

    def initialize(self):
        if not self._initialized:
            self._initialized = True
            folder = Folder()
            folder.password = self.password
            folder.prepare_coderinfo(self.filters)
            if self.main_streams is not None:
                # append mode
                if self.main_streams.unpackinfo is not None:
                    self.main_streams.unpackinfo.folders.append(folder)
                    self.main_streams.unpackinfo.numfolders += 1
                else:
                    pass  # unexpected
                if self.main_streams.substreamsinfo is not None:
                    self.main_streams.substreamsinfo.num_unpackstreams_folders.append(0)
                else:
                    pass  # unexpected
            else:
                # create new header
                folders = [folder]
                self.files_info = FilesInfo()
                self.main_streams = StreamsInfo()
                self.main_streams.packinfo = PackInfo()
                self.main_streams.packinfo.numstreams = 0
                self.main_streams.packinfo.packpos = 0
                self.main_streams.unpackinfo = UnpackInfo()
                self.main_streams.unpackinfo.numfolders = len(folders)
                self.main_streams.unpackinfo.folders = folders
                self.main_streams.substreamsinfo = SubstreamsInfo()
                self.main_streams.substreamsinfo.num_unpackstreams_folders = [len(folders)]
                self.main_streams.substreamsinfo.unpacksizes = []
                self.main_streams.packinfo.enable_digests = self.password is not None
                self.main_streams.packinfo.numstreams = 0
                self.main_streams.substreamsinfo.digests = []
                self.main_streams.substreamsinfo.digestsdefined = []
                self.main_streams.substreamsinfo.num_unpackstreams_folders = [0]
                self.main_streams.packinfo.packsizes = []
                self.main_streams.packinfo.crcs = []
            return folder
        else:
            if self.main_streams is not None and self.main_streams.unpackinfo is not None:
                return self.main_streams.unpackinfo.folders[-1]
        return None  # unexpected


class SignatureHeader:
    """The signature header at the beginning of every 7z archive.

    The signature header is a fixed 32-byte structure that identifies the
    file as a valid 7z archive and provides the location and integrity of
    the header database. It is the first section read when opening an archive.

    :ivar version: Tuple of major and minor version bytes. Currently
        version 0.4 (major=0, minor=4).
    :ivar startheadercrc: CRC-32 of the next header offset, size, and CRC
        fields, used to verify the signature header integrity.
    :ivar nextheaderofs: Offset from the end of the signature header to the
        start of the header database.
    :ivar nextheadersize: Size of the next header data in bytes.
    :ivar nextheadercrc: CRC-32 of the next header data, used to verify
        the header database integrity.
    """

    __slots__ = [
        "version",
        "startheadercrc",
        "nextheaderofs",
        "nextheadersize",
        "nextheadercrc",
    ]

    def __init__(self) -> None:
        self.version: tuple[bytes, ...] = (
            P7ZIP_MAJOR_VERSION,
            P7ZIP_MINOR_VERSION,
        )
        self.startheadercrc: int = -1
        self.nextheaderofs: int = -1
        self.nextheadersize: int = -1
        self.nextheadercrc: int = -1

    @classmethod
    def retrieve(cls, file: BinaryIO):
        obj = cls()
        obj._read(file)
        return obj

    def _read(self, file: BinaryIO) -> None:
        file.seek(len(MAGIC_7Z), 0)
        major_version = file.read(1)
        minor_version = file.read(1)
        self.version = (major_version, minor_version)
        self.startheadercrc, _ = read_uint32(file)
        self.nextheaderofs, data = read_real_uint64(file)
        crc = calculate_crc32(data)
        self.nextheadersize, data = read_real_uint64(file)
        crc = calculate_crc32(data, crc)
        self.nextheadercrc, data = read_uint32(file)
        crc = calculate_crc32(data, crc)
        if crc != self.startheadercrc:
            raise Bad7zFile("invalid header data")

    def calccrc(self, length: int, header_crc: int):
        self.nextheadersize = length
        self.nextheadercrc = header_crc
        buf = io.BytesIO()
        write_real_uint64(buf, self.nextheaderofs)
        write_real_uint64(buf, self.nextheadersize)
        write_uint32(buf, self.nextheadercrc)
        startdata = buf.getvalue()
        self.startheadercrc = calculate_crc32(startdata)

    def write(self, file: BinaryIO):
        assert self.startheadercrc >= 0
        assert self.nextheadercrc >= 0
        assert self.nextheaderofs >= 0
        assert self.nextheadersize > 0
        file.seek(0, 0)
        write_bytes(file, MAGIC_7Z)
        write_byte(file, self.version[0])
        write_byte(file, self.version[1])
        write_uint32(file, self.startheadercrc)
        write_real_uint64(file, self.nextheaderofs)
        write_real_uint64(file, self.nextheadersize)
        write_uint32(file, self.nextheadercrc)

    def _write_skeleton(self, file: BinaryIO):
        file.seek(0, 0)
        write_bytes(file, MAGIC_7Z)
        write_byte(file, self.version[0])
        write_byte(file, self.version[1])
        write_uint32(file, 1)
        write_real_uint64(file, 2)
        write_real_uint64(file, 3)
        write_uint32(file, 4)
