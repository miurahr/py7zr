import asyncio
import binascii
import ctypes
import hashlib
import io
import lzma
import os
import pathlib
import random
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime

import pytest

import py7zr
from py7zr.exceptions import CrcError, UnsupportedCompressionMethodError
from py7zr.helpers import UTC

from . import aio7zr, decode_all

testdata_path = pathlib.Path(os.path.dirname(__file__)).joinpath("data")
os.umask(0o022)


def check_archive(archive, tmp_path, return_dict: bool):
    assert sorted(archive.getnames()) == ["test", "test/test2.txt", "test1.txt"]
    expected = []
    expected.append({"filename": "test"})
    expected.append(
        {
            "lastwritetime": 12786932616,
            "as_datetime": datetime(2006, 3, 15, 21, 43, 36, 0, UTC()),
            "filename": "test/test2.txt",
        }
    )
    expected.append(
        {
            "lastwritetime": 12786932628,
            "as_datetime": datetime(2006, 3, 15, 21, 43, 48, 0, UTC()),
            "filename": "test1.txt",
        }
    )
    for i, cf in enumerate(archive.files):
        assert cf.filename == expected[i]["filename"]
        if not cf.is_directory:
            assert cf.lastwritetime // 10000000 == expected[i]["lastwritetime"]
            assert cf.lastwritetime.as_datetime().replace(microsecond=0) == expected[i]["as_datetime"]
    if not return_dict:
        archive.extractall(path=tmp_path)
        assert tmp_path.joinpath("test/test2.txt").open("rb").read() == bytes("This file is located in a folder.", "ascii")
        assert tmp_path.joinpath("test1.txt").open("rb").read() == bytes("This file is located in the root.", "ascii")
    else:
        factory = py7zr.io.BytesIOFactory(64)
        archive.extractall(factory=factory)
        actual = factory.get("test/test2.txt").read()
        assert actual == bytes("This file is located in a folder.", "ascii")
        actual = factory.get("test1.txt").read()
        assert actual == bytes("This file is located in the root.", "ascii")
    archive.close()


@pytest.mark.files
def test_solid(tmp_path):
    f = "solid.7z"
    archive = py7zr.SevenZipFile(testdata_path.joinpath(f).open(mode="rb"))
    check_archive(archive, tmp_path, False)


@pytest.mark.files
def test_solid_mem(tmp_path):
    f = "solid.7z"
    archive = py7zr.SevenZipFile(testdata_path.joinpath(f).open(mode="rb"))
    check_archive(archive, tmp_path, True)


@pytest.mark.files
def test_extract_file_without_lastwritetime(tmp_path):
    with py7zr.SevenZipFile(testdata_path.joinpath("test_1.7z").open(mode="rb")) as archive:
        archive.files[1].file_properties()["lastwritetime"] = None
        archive.extractall(path=tmp_path)
    assert tmp_path.joinpath("scripts/py7zr").is_file()


@pytest.mark.files
def test_empty():
    # decompress empty archive
    archive = py7zr.SevenZipFile(testdata_path.joinpath("empty.7z").open(mode="rb"))
    assert archive.getnames() == []


@pytest.mark.files
def test_github_14(tmp_path):
    archive = py7zr.SevenZipFile(testdata_path.joinpath("github_14.7z").open(mode="rb"))
    assert archive.getnames() == ["github_14"]
    archive.extractall(path=tmp_path)
    with tmp_path.joinpath("github_14").open("rb") as f:
        assert f.read() == bytes("Hello GitHub issue #14.\n", "ascii")


@pytest.mark.files
def test_github_14_mem(tmp_path):
    archive = py7zr.SevenZipFile(testdata_path.joinpath("github_14.7z").open(mode="rb"))
    factory = py7zr.io.BytesIOFactory(limit=32)
    archive.extractall(factory=factory)
    actual = factory.get("github_14").read()
    assert actual == bytes("Hello GitHub issue #14.\n", "ascii")


@pytest.mark.files
def test_py7zio_close_called_per_file():
    """py7zr should invoke Py7zIO.close() once after each member is fully written.

    Regression guard for #699: custom Py7zIO subclasses need a per-file
    completion signal so they can flush/process the just-decompressed payload
    before the next file starts.
    """
    import io as _io

    closed = []

    class CountingIO(py7zr.io.Py7zIO):
        def __init__(self, fname):
            self.fname = fname
            self._buf = _io.BytesIO()

        def write(self, s):
            return self._buf.write(s)

        def read(self, size=None):
            return self._buf.read(size)

        def seek(self, offset, whence=0):
            return self._buf.seek(offset, whence)

        def flush(self):
            return None

        def size(self):
            return self._buf.getbuffer().nbytes

        def close(self):
            closed.append(self.fname)

    class CountingFactory(py7zr.io.WriterFactory):
        def create(self, filename):
            return CountingIO(filename)

    archive = py7zr.SevenZipFile(testdata_path.joinpath("github_14.7z").open(mode="rb"))
    archive.extractall(factory=CountingFactory())
    archive.close()

    assert closed == ["github_14"]


def test_py7zio_call_sequence():
    """extract(factory=...) calls write, seek(0) and close, as documented for Py7zIO (#659)."""

    class RecordingIO(py7zr.io.Py7zIO):
        def __init__(self):
            self.calls = []

        def write(self, s):
            self.calls.append(("write", bytes(s)))
            return len(s)

        def read(self, size=None):
            self.calls.append(("read", size))
            return b""

        def seek(self, offset, whence=0):
            self.calls.append(("seek", offset, whence))
            return offset

        def flush(self):
            self.calls.append(("flush",))

        def size(self):
            self.calls.append(("size",))
            return 0

        def close(self):
            self.calls.append(("close",))

    class RecordingFactory(py7zr.io.WriterFactory):
        def __init__(self):
            self.products = {}

        def create(self, filename):
            self.products[pathlib.PurePosixPath(filename).name] = product = RecordingIO()
            return product

    target = io.BytesIO()
    with py7zr.SevenZipFile(target, "w") as archive:
        archive.writestr(b"some data", "data.txt")
        archive.writestr(b"", "empty.txt")
    target.seek(0)
    factory = RecordingFactory()
    with py7zr.SevenZipFile(target, "r") as archive:
        archive.extractall(factory=factory)

    *writes, seek, close = factory.products["data.txt"].calls
    assert {call[0] for call in writes} == {"write"}
    assert b"".join(call[1] for call in writes) == b"some data"
    assert [seek, close] == [("seek", 0, 0), ("close",)]
    assert factory.products["empty.txt"].calls == [("seek", 0, 0), ("close",)]


@pytest.mark.files
def test_extract_factory_non_seekable():
    """extract(factory=...) must work when the factory returns non-seekable handles.

    Regression test for issue #703: py7zr rewound the destination handle after
    decompression (and again on close), which raised io.UnsupportedOperation for
    non-seekable destinations such as the handle returned by zipfile.ZipFile.open.
    """

    class NonSeekableIO(py7zr.io.Py7zIO):
        def __init__(self, filename):
            self.filename = filename
            self._buf = io.BytesIO()
            self.was_closed = False

        def write(self, s: bytes | bytearray) -> int:
            return self._buf.write(s)

        def read(self, size: int | None = None) -> bytes:
            return self._buf.read(size)

        def seek(self, offset: int, whence: int = 0) -> int:
            raise io.UnsupportedOperation("non-seekable handle")

        def seekable(self) -> bool:
            return False

        def flush(self) -> None:
            pass

        def size(self) -> int:
            return self._buf.getbuffer().nbytes

        def close(self) -> None:
            self.was_closed = True

    class NonSeekableFactory(py7zr.io.WriterFactory):
        def __init__(self):
            self.products: dict[str, NonSeekableIO] = {}

        def create(self, filename: str) -> py7zr.io.Py7zIO:
            handle = NonSeekableIO(filename)
            self.products[filename] = handle
            return handle

    factory = NonSeekableFactory()
    with py7zr.SevenZipFile(testdata_path.joinpath("github_14.7z").open(mode="rb")) as archive:
        archive.extractall(factory=factory)  # must not raise io.UnsupportedOperation

    # the decompressed bytes were written and the handle was closed cleanly
    assert "github_14" in factory.products
    assert factory.products["github_14"].size() > 0
    assert factory.products["github_14"].was_closed is True


@pytest.mark.files
def _test_umlaut_archive(filename: str, target: pathlib.Path, return_dict: bool):
    archive = py7zr.SevenZipFile(testdata_path.joinpath(filename).open(mode="rb"))
    if not return_dict:
        assert sorted(archive.getnames()) == ["t\xe4st.txt"]
        archive.extractall(path=target)
        actual = target.joinpath("t\xe4st.txt").open().read()
        assert actual == "This file contains a german umlaut in the filename."
    else:
        factory = py7zr.io.BytesIOFactory(64)
        archive.extractall(factory=factory)
        actual = factory.products["t\xe4st.txt"].read()
        assert actual == b"This file contains a german umlaut in the filename."
    archive.close()


@pytest.mark.files
def test_non_solid_umlaut(tmp_path):
    # test loading of a non-solid archive containing files with umlauts
    _test_umlaut_archive("umlaut-non_solid.7z", tmp_path, False)


@pytest.mark.files
def test_non_solid_umlaut_mem(tmp_path):
    # test loading of a non-solid archive containing files with umlauts
    _test_umlaut_archive("umlaut-non_solid.7z", tmp_path, True)


@pytest.mark.files
def test_solid_umlaut(tmp_path):
    # test loading of a solid archive containing files with umlauts
    _test_umlaut_archive("umlaut-solid.7z", tmp_path, False)


@pytest.mark.files
def test_solid_umlaut_mem(tmp_path):
    # test loading of a solid archive containing files with umlauts
    _test_umlaut_archive("umlaut-solid.7z", tmp_path, True)


@pytest.mark.files
def test_bugzilla_4(tmp_path):
    archive = py7zr.SevenZipFile(testdata_path.joinpath("bugzilla_4.7z").open(mode="rb"))
    expected = [
        {
            "filename": "History.txt",
            "mtime": 1133704668,
            "mode": 33188,
            "digest": "46b08f0af612371860ab39e3b47666c3bd6fb742c5e8775159310e19ebedae7e",
        },
        {
            "filename": "License.txt",
            "mtime": 1105356710,
            "mode": 33188,
            "digest": "4f49a4448499449f2864777c895f011fb989836a37990ae1ca532126ca75d25e",
        },
        {
            "filename": "copying.txt",
            "mtime": 999116366,
            "mode": 33188,
            "digest": "2c3c3ef532828bcd42bb3127349625a25291ff5ae7e6f8d42e0fe9b5be836a99",
        },
        {
            "filename": "readme.txt",
            "mtime": 1133704646,
            "mode": 33188,
            "digest": "84f2693d9746e919883cf169fc83467be6566d7501b5044693a2480ab36a4899",
        },
    ]
    decode_all(archive, expected, tmp_path)


@pytest.mark.files
@pytest.mark.skipif(
    sys.platform.startswith("win") and (ctypes.windll.shell32.IsUserAnAdmin() == 0),
    reason="Administrator rights is required to make symlink on windows",
)
def test_extract_symlink(tmp_path):
    archive = py7zr.SevenZipFile(testdata_path.joinpath("symlink.7z").open(mode="rb"))
    assert sorted(archive.getnames()) == [
        "lib",
        "lib/libabc.so",
        "lib/libabc.so.1",
        "lib/libabc.so.1.2",
        "lib/libabc.so.1.2.3",
        "lib64",
    ]
    archive.extractall(path=tmp_path)


@pytest.mark.files
def test_extract_symlink_mem():
    with py7zr.SevenZipFile(testdata_path.joinpath("symlink.7z").open(mode="rb")) as archive:
        archive.extractall(factory=py7zr.io.NullIOFactory())


@pytest.mark.files
def test_lzma2bcj(tmp_path):
    """Test extract archive compressed with LZMA2 and BCJ methods."""
    archive = py7zr.SevenZipFile(testdata_path.joinpath("lzma2bcj.7z").open(mode="rb"))
    assert archive.getnames() == [
        "mingw64",
        "mingw64/bin",
        "mingw64/include",
        "mingw64/lib",
        "mingw64/share",
        "mingw64/share/doc",
        "mingw64/share/doc/szip",
        "mingw64/include/SZconfig.h",
        "mingw64/include/ricehdf.h",
        "mingw64/include/szip_adpt.h",
        "mingw64/include/szlib.h",
        "mingw64/lib/libszip.a",
        "mingw64/lib/libszip.dll.a",
        "mingw64/share/doc/szip/COPYING",
        "mingw64/share/doc/szip/HISTORY.txt",
        "mingw64/share/doc/szip/INSTALL",
        "mingw64/share/doc/szip/README",
        "mingw64/share/doc/szip/RELEASE.txt",
        "mingw64/bin/libszip-0.dll",
    ]
    archive.extractall(path=tmp_path)
    m = hashlib.sha256()
    m.update(tmp_path.joinpath("mingw64/bin/libszip-0.dll").open("rb").read())
    assert m.digest() == binascii.unhexlify("13926e3f080c9ca557165864ce5722acc4f832bb52a92d8d86c7f6e583708c4d")
    archive.close()


@pytest.mark.files
def test_lzma2bcj_mem():
    """Test extract archive compressed with LZMA2 and BCJ methods."""
    archive = py7zr.SevenZipFile(testdata_path.joinpath("lzma2bcj.7z").open(mode="rb"))
    assert archive.getnames() == [
        "mingw64",
        "mingw64/bin",
        "mingw64/include",
        "mingw64/lib",
        "mingw64/share",
        "mingw64/share/doc",
        "mingw64/share/doc/szip",
        "mingw64/include/SZconfig.h",
        "mingw64/include/ricehdf.h",
        "mingw64/include/szip_adpt.h",
        "mingw64/include/szlib.h",
        "mingw64/lib/libszip.a",
        "mingw64/lib/libszip.dll.a",
        "mingw64/share/doc/szip/COPYING",
        "mingw64/share/doc/szip/HISTORY.txt",
        "mingw64/share/doc/szip/INSTALL",
        "mingw64/share/doc/szip/README",
        "mingw64/share/doc/szip/RELEASE.txt",
        "mingw64/bin/libszip-0.dll",
    ]
    factory = py7zr.io.HashIOFactory()
    archive.extractall(factory=factory)
    digest = factory.products["mingw64/bin/libszip-0.dll"].read()
    assert digest == binascii.unhexlify("13926e3f080c9ca557165864ce5722acc4f832bb52a92d8d86c7f6e583708c4d")
    archive.close()


@pytest.mark.files
def test_lzma2bcj2(tmp_path):
    """Test extract archive compressed with LZMA2 and BCJ2 methods."""
    with pytest.raises(UnsupportedCompressionMethodError):
        with testdata_path.joinpath("lzma2bcj2.7z").open(mode="rb") as target:
            archive = py7zr.SevenZipFile(target)
            archive.extractall(path=tmp_path)
            archive.close()


@pytest.mark.files
def test_lzma2bcj2_2(tmp_path):
    """Test extract archive compressed with LZMA2 and BCJ2 in multiple chunks."""
    with pytest.raises(UnsupportedCompressionMethodError):
        with testdata_path.joinpath("lzma2bcj2_2.7z").open(mode="rb") as target:
            archive = py7zr.SevenZipFile(target)
            archive.extractall(path=tmp_path)
            archive.close()


@pytest.mark.files
def test_extract_lzma_1(tmp_path):
    with testdata_path.joinpath("lzma_1.7z").open(mode="rb") as target:
        with py7zr.SevenZipFile(target) as ar:
            ar.extractall(tmp_path)


@pytest.mark.files
def test_extract_lzma2_1(tmp_path):
    with testdata_path.joinpath("lzma2_1.7z").open(mode="rb") as target:
        with py7zr.SevenZipFile(target) as ar:
            ar.extractall(factory=py7zr.io.NullIOFactory())


@pytest.mark.files
def test_zerosize(tmp_path):
    with testdata_path.joinpath("zerosize.7z").open(mode="rb") as target:
        archive = py7zr.SevenZipFile(target)
        archive.extractall(path=tmp_path)
        archive.close()


@pytest.mark.files
def test_zerosize_mem():
    with testdata_path.joinpath("zerosize.7z").open(mode="rb") as target:
        archive = py7zr.SevenZipFile(target)
        archive.extractall(factory=py7zr.io.NullIOFactory())
        archive.close()


@pytest.mark.api
def test_register_unpack_archive(register_shutil_unpack_format, tmp_path):
    shutil.unpack_archive(str(testdata_path.joinpath("test_1.7z")), str(tmp_path))
    target = tmp_path.joinpath("setup.cfg")
    expected_mode = 33188
    expected_mtime = 1552522033
    if os.name == "posix":
        assert target.stat().st_mode == expected_mode
    assert target.stat().st_mtime == expected_mtime
    m = hashlib.sha256()
    m.update(target.open("rb").read())
    assert m.digest() == binascii.unhexlify("ff77878e070c4ba52732b0c847b5a055a7c454731939c3217db4a7fb4a1e7240")
    m = hashlib.sha256()
    m.update(tmp_path.joinpath("setup.py").open("rb").read())
    assert m.digest() == binascii.unhexlify("b916eed2a4ee4e48c51a2b51d07d450de0be4dbb83d20e67f6fd166ff7921e49")
    m = hashlib.sha256()
    m.update(tmp_path.joinpath("scripts/py7zr").open("rb").read())
    assert m.digest() == binascii.unhexlify("b0385e71d6a07eb692f5fb9798e9d33aaf87be7dfff936fd2473eab2a593d4fd")


@pytest.mark.api
def test_register_unpack_archive_error(register_shutil_unpack_format, tmp_path):
    with tempfile.NamedTemporaryFile(suffix=".7z") as f, pytest.raises(shutil.ReadError):
        shutil.unpack_archive(f.name, str(tmp_path))


@pytest.mark.files
def test_skip():
    archive = py7zr.SevenZipFile(testdata_path.joinpath("test_1.7z").open(mode="rb"))
    for i, cf in enumerate(archive.files):
        assert cf is not None
        archive.worker.register_filelike(cf.id, None)
    archive.worker.extract(archive.fp, None, parallel=True)
    archive.close()


@pytest.mark.files
def test_github_14_multi(tmp_path):
    """multiple unnamed objects."""
    archive = py7zr.SevenZipFile(str(testdata_path.joinpath("github_14_multi.7z")), "r")
    assert archive.getnames() == ["github_14_multi", "github_14_multi"]
    archive.extractall(path=tmp_path)
    with tmp_path.joinpath("github_14_multi").open("rb") as f:
        assert f.read() == bytes("Hello GitHub issue #14 1/2.\n", "ascii")
    with tmp_path.joinpath("github_14_multi_0").open("rb") as f:
        assert f.read() == bytes("Hello GitHub issue #14 2/2.\n", "ascii")
    archive.close()


@pytest.mark.files
def test_github_14_multi_mem():
    """multiple unnamed objects."""
    archive = py7zr.SevenZipFile(str(testdata_path.joinpath("github_14_multi.7z")), "r")
    assert archive.getnames() == ["github_14_multi", "github_14_multi"]
    factory = py7zr.io.BytesIOFactory(32)
    archive.extractall(factory=factory)
    actual_1 = factory.get("github_14_multi").read()
    assert actual_1 == bytes("Hello GitHub issue #14 1/2.\n", "ascii")
    actual_2 = factory.get("github_14_multi_0").read()
    assert actual_2 == bytes("Hello GitHub issue #14 2/2.\n", "ascii")
    archive.close()


@pytest.mark.files
@pytest.mark.parametrize("use_factory", [False, True])
@pytest.mark.parametrize("reserved_first", [False, True])
def test_duplicate_member_names_avoid_existing_suffixes(tmp_path, use_factory, reserved_first):
    archive_path = tmp_path / "duplicates.7z"
    duplicate_members = [("asset", b"first"), ("asset", b"second"), ("asset", b"third")]
    reserved_members = [("asset_0", b"literal zero"), ("asset_1", b"literal one")]
    members = reserved_members + duplicate_members if reserved_first else duplicate_members + reserved_members

    with py7zr.SevenZipFile(archive_path, "w") as archive:
        for name, data in members:
            archive.writestr(data, name)

    expected = {
        "asset": b"first",
        "asset_0": b"literal zero",
        "asset_1": b"literal one",
        "asset_2": b"second",
        "asset_3": b"third",
    }
    with py7zr.SevenZipFile(archive_path, "r") as archive:
        if use_factory:
            factory = py7zr.io.BytesIOFactory(1024)
            archive.extractall(factory=factory)
            actual = {name: product.read() for name, product in factory.products.items()}
        else:
            output = tmp_path / "output"
            archive.extractall(path=output)
            actual = {file.name: file.read_bytes() for file in output.iterdir()}
    assert actual == expected


@pytest.mark.files
@pytest.mark.parametrize("use_factory", [False, True])
@pytest.mark.parametrize("literal", ["./asset_1", "asset_1/child", "asset_1/child/grandchild", "asset_1-sibling/child"])
@pytest.mark.parametrize("literal_first", [False, True])
def test_duplicate_member_names_avoid_output_path_collisions(tmp_path, use_factory, literal, literal_first):
    archive_path = tmp_path / "duplicates.7z"
    members = [("asset", b"first"), ("asset", b"second"), ("asset_0", b"unselected")]
    entry = (literal, b"literal")
    members = [entry] + members if literal_first else members + [entry]

    with py7zr.SevenZipFile(archive_path, "w") as archive:
        for name, data in members:
            archive.writestr(data, name)
            # writestr normalizes paths, but other writers may preserve "./".
            archive.header.files_info.files[-1]["filename"] = name

    is_parent = literal.startswith("asset_1/")
    duplicate_name = "asset_1" if (use_factory and is_parent) or literal.startswith("asset_1-sibling/") else "asset_2"
    expected = {"asset": b"first", duplicate_name: b"second", literal.removeprefix("./"): b"literal"}
    with py7zr.SevenZipFile(archive_path, "r") as archive:
        if use_factory:
            factory = py7zr.io.BytesIOFactory(1024)
            archive.extract(targets=["asset", literal], factory=factory)
            actual = {name: product.read() for name, product in factory.products.items()}
        else:
            output = tmp_path / "output"
            archive.extract(path=output, targets=["asset", literal])
            actual = {file.relative_to(output).as_posix(): file.read_bytes() for file in output.rglob("*") if file.is_file()}
    assert actual == expected


@pytest.mark.files
@pytest.mark.parametrize("use_factory", [False, True])
@pytest.mark.parametrize("alias_first", [False, True])
def test_duplicate_member_names_use_normalized_keys(tmp_path, use_factory, alias_first):
    archive_path = tmp_path / "aliases.7z"
    names = ["./asset", "asset"] if alias_first else ["asset", "./asset"]
    members = [(names[0], b"first"), ("asset_0", b"literal"), (names[1], b"second"), ("asset", b"third")]

    with py7zr.SevenZipFile(archive_path, "w") as archive:
        for name, data in members:
            archive.writestr(data, name)
            archive.header.files_info.files[-1]["filename"] = name

    with py7zr.SevenZipFile(archive_path, "r") as archive:
        if use_factory:
            factory = py7zr.io.BytesIOFactory(1024)
            archive.extractall(factory=factory)
            actual = {name: product.read() for name, product in factory.products.items()}
        else:
            output = tmp_path / "output"
            archive.extractall(path=output)
            actual = {file.name: file.read_bytes() for file in output.iterdir()}
    assert actual == {"asset": b"first", "asset_0": b"literal", "asset_1": b"second", "asset_2": b"third"}


@pytest.mark.files
@pytest.mark.skipif(sys.implementation.name != "cpython", reason="Uses CPython allocation tracing")
def test_deep_unselected_member_does_not_retain_all_parents(tmp_path):
    import tracemalloc

    if tracemalloc.is_tracing():
        pytest.skip("Allocation tracing already active")
    archive_path = tmp_path / "nested.7z"
    name = "/".join(["nested"] * 1000 + ["leaf"])
    with py7zr.SevenZipFile(archive_path, "w") as archive:
        archive.writestr(b"data", "leaf")
        archive.header.files_info.files[-1]["filename"] = name

    with py7zr.SevenZipFile(archive_path, "r") as archive:
        tracemalloc.start()
        try:
            archive.extract(path=tmp_path / "output", targets=[])
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    # No files are selected; metadata should not require a copy of every parent.
    assert peak < 1024 * 1024


@pytest.mark.files
def test_multiblock(tmp_path):
    archive = py7zr.SevenZipFile(testdata_path.joinpath("mblock_1.7z").open(mode="rb"))
    archive.extractall(path=tmp_path)
    m = hashlib.sha256()
    m.update(tmp_path.joinpath("bin/7zdec.exe").open("rb").read())
    assert m.digest() == binascii.unhexlify("e14d8201c5c0d1049e717a63898a3b1c7ce4054a24871daebaa717da64dcaff5")
    archive.close()


@pytest.mark.files
def test_multiblock_mem():
    archive = py7zr.SevenZipFile(testdata_path.joinpath("mblock_1.7z").open(mode="rb"))
    factory = py7zr.io.HashIOFactory()
    archive.extractall(factory=factory)
    digest = factory.products["bin/7zdec.exe"].read()
    assert digest == binascii.unhexlify("e14d8201c5c0d1049e717a63898a3b1c7ce4054a24871daebaa717da64dcaff5")
    archive.close()


@pytest.mark.files
@pytest.mark.skipif(sys.platform.startswith("win"), reason="Cannot unlink opened file on Windows")
def test_multiblock_unlink(tmp_path):
    """When passing opened file object, even after unlink it should work."""
    shutil.copy(str(testdata_path.joinpath("mblock_1.7z")), str(tmp_path))
    src = tmp_path.joinpath("mblock_1.7z")
    archive = py7zr.SevenZipFile(open(str(src), "rb"))
    os.unlink(str(src))
    archive.extractall(path=tmp_path)
    archive.close()


@pytest.mark.files
def test_copy(tmp_path):
    """test loading of copy compressed files.(help wanted)"""
    check_archive(
        py7zr.SevenZipFile(testdata_path.joinpath("copy.7z").open(mode="rb")),
        tmp_path,
        False,
    )


@pytest.mark.files
def test_copy_2(tmp_path):
    """test loading of copy compressed files part2."""
    with py7zr.SevenZipFile(testdata_path.joinpath("copy_2.7z").open(mode="rb")) as ar:
        ar.extractall(path=tmp_path)


@pytest.mark.files
def test_close_unlink(tmp_path):
    shutil.copyfile(str(testdata_path.joinpath("test_1.7z")), str(tmp_path.joinpath("test_1.7z")))
    archive = py7zr.SevenZipFile(str(tmp_path.joinpath("test_1.7z")))
    archive.extractall(path=str(tmp_path))
    archive.close()
    tmp_path.joinpath("test_1.7z").unlink()


@pytest.mark.files
@pytest.mark.asyncio
@pytest.mark.skipif(hasattr(sys, "pypy_version_info"), reason="Not working with pypy3")
def test_asyncio_executor(tmp_path):
    shutil.copyfile(os.path.join(testdata_path, "test_1.7z"), str(tmp_path.joinpath("test_1.7z")))
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    task = asyncio.ensure_future(aio7zr(tmp_path.joinpath("test_1.7z"), path=tmp_path))
    loop.run_until_complete(task)
    loop.run_until_complete(asyncio.sleep(3))
    os.unlink(str(tmp_path.joinpath("test_1.7z")))


@pytest.mark.files
def test_no_main_streams(tmp_path):
    archive = py7zr.SevenZipFile(testdata_path.joinpath("test_folder.7z").open(mode="rb"))
    archive.extractall(path=tmp_path)
    archive.close()


@pytest.mark.files
def test_no_main_streams_mem():
    archive = py7zr.SevenZipFile(testdata_path.joinpath("test_folder.7z").open(mode="rb"))
    archive.extractall(factory=py7zr.io.NullIOFactory())
    archive.close()


@pytest.mark.files
@pytest.mark.skipif(
    sys.platform.startswith("win") and (ctypes.windll.shell32.IsUserAnAdmin() == 0),
    reason="Administrator rights is required to make symlink on windows",
)
def test_extract_symlink_with_relative_target_path(tmp_path):
    archive = py7zr.SevenZipFile(testdata_path.joinpath("symlink.7z").open(mode="rb"))
    os.chdir(str(tmp_path))
    os.makedirs(str(tmp_path.joinpath("target")))  # py35 need str() against pathlib.Path
    archive.extractall(path="target")
    assert os.readlink(str(tmp_path.joinpath("target/lib/libabc.so.1.2"))) == "libabc.so.1.2.3"
    archive.close()


@pytest.mark.files
@pytest.mark.skipif(
    sys.platform.startswith("win") and (ctypes.windll.shell32.IsUserAnAdmin() == 0),
    reason="Administrator rights is required to make symlink on windows",
)
def test_extract_emptystream_mix(tmp_path):
    archive = py7zr.SevenZipFile(str(testdata_path.joinpath("test_6.7z")), "r")
    archive.extractall(path=tmp_path)
    archive.close()


@pytest.mark.files
def test_extract_longpath_file(tmp_path):
    with py7zr.SevenZipFile(testdata_path.joinpath("longpath.7z").open("rb")) as archive:
        archive.extractall(path=tmp_path)


@pytest.mark.files
@pytest.mark.skipif(
    sys.platform.startswith("win") and (ctypes.windll.shell32.IsUserAnAdmin() == 0),
    reason="Administrator rights is required to make symlink on windows",
)
def test_extract_symlink_overwrite(tmp_path):
    os.chdir(str(tmp_path))
    os.makedirs(str(tmp_path.joinpath("target")))  # py35 need str() against pathlib.Path
    with py7zr.SevenZipFile(testdata_path.joinpath("symlink.7z").open(mode="rb")) as archive:
        archive.extractall(path="target")
    with py7zr.SevenZipFile(testdata_path.joinpath("symlink.7z").open(mode="rb")) as archive:
        archive.extractall(path="target")
    assert os.readlink(str(tmp_path.joinpath("target/lib/libabc.so.1.2"))) == "libabc.so.1.2.3"


@pytest.mark.files
def test_py7zr_extract_corrupted(tmp_path):
    with pytest.raises(CrcError):
        archive = py7zr.SevenZipFile(str(testdata_path.joinpath("crc_corrupted.7z")), "r")
        archive.extract(path=tmp_path)
        archive.close()


@pytest.mark.files
def test_py7zio_close_not_called_on_crc_error():
    """Py7zIO.close() must not fire for a member that failed its CRC check."""
    import io as _io

    closed = []

    class CountingIO(py7zr.io.Py7zIO):
        def __init__(self, fname):
            self.fname = fname
            self._buf = _io.BytesIO()

        def write(self, s):
            return self._buf.write(s)

        def read(self, size=None):
            return self._buf.read(size)

        def seek(self, offset, whence=0):
            return self._buf.seek(offset, whence)

        def flush(self):
            return None

        def size(self):
            return self._buf.getbuffer().nbytes

        def close(self):
            closed.append(self.fname)

    class CountingFactory(py7zr.io.WriterFactory):
        def create(self, filename):
            return CountingIO(filename)

    archive = py7zr.SevenZipFile(str(testdata_path.joinpath("crc_corrupted.7z")), "r")
    with pytest.raises(CrcError):
        archive.extractall(factory=CountingFactory())
    archive.close()

    assert closed == []


@pytest.mark.files
def test_extract_symlink_factory_default():
    """Factories without create_symlink get the link target as file data, see issue #664."""
    factory = py7zr.io.BytesIOFactory(limit=1024)
    with py7zr.SevenZipFile(testdata_path.joinpath("symlink.7z")) as archive:
        archive.extractall(factory=factory)
    assert factory.get("lib/libabc.so").read() == b"libabc.so.1"
    assert factory.get("lib64").read() == b"lib"


@pytest.mark.files
@pytest.mark.parametrize("with_path", [False, True])
def test_extract_symlink_factory_create_symlink(tmp_path, with_path):
    class SymlinkFactory(py7zr.io.BytesIOFactory):
        def __init__(self):
            super().__init__(limit=1024)
            self.links = {}

        def create_symlink(self, filename, target):
            self.links[filename] = target

    factory = SymlinkFactory()
    with py7zr.SevenZipFile(testdata_path.joinpath("symlink.7z")) as archive:
        archive.extractall(path=tmp_path if with_path else None, factory=factory)
    prefix = tmp_path.as_posix() + "/" if with_path else ""
    assert factory.links == {
        prefix + "lib/libabc.so": "libabc.so.1",
        prefix + "lib/libabc.so.1": "libabc.so.1.2",
        prefix + "lib/libabc.so.1.2": "libabc.so.1.2.3",
        prefix + "lib64": "lib",
    }
    assert list(factory.products) == [prefix + "lib/libabc.so.1.2.3"]


@pytest.mark.files
def test_extract_lzma2delta(tmp_path):
    with py7zr.SevenZipFile(testdata_path.joinpath("lzma2delta_1.7z").open("rb")) as archive:
        archive.extractall(path=tmp_path)


@pytest.mark.skipif(not shutil.which("7z"), reason="no 7z command installed")
def test_decompress_small_files(tmp_path):
    tmp_path.joinpath("t").mkdir()
    with tmp_path.joinpath("t/a").open("w") as f:
        f.write("1")
    with tmp_path.joinpath("t/b").open("w") as f:
        f.write("2")
    result = subprocess.run(
        ["7z", "a", (tmp_path / "target.7z").as_posix(), (tmp_path / "t").as_posix()],
        stdout=subprocess.PIPE,
    )
    if result.returncode != 0:
        print(result.stdout)
        pytest.fail("7z command report error")
    #
    with py7zr.SevenZipFile(tmp_path / "target.7z", "r") as arc:
        arc.testzip()


@pytest.mark.files
def test_extract_lzma_bcj_x86(tmp_path):
    with py7zr.SevenZipFile(testdata_path.joinpath("lzma_bcj_x86.7z").open(mode="rb")) as ar:
        ar.extractall(tmp_path)


@pytest.mark.files
def test_extract_lzma_bcj_arm(tmp_path):
    with py7zr.SevenZipFile(testdata_path.joinpath("lzma_bcj_arm.7z").open(mode="rb")) as ar:
        ar.extractall(tmp_path)


@pytest.mark.files
def test_extract_lzma_bcj_armt(tmp_path):
    with py7zr.SevenZipFile(testdata_path.joinpath("lzma_bcj_armt.7z").open(mode="rb")) as ar:
        ar.extractall(tmp_path)


@pytest.mark.files
def test_extract_lzma_bcj_ppc(tmp_path):
    with py7zr.SevenZipFile(testdata_path.joinpath("lzma_bcj_ppc.7z").open(mode="rb")) as ar:
        ar.extractall(tmp_path)


@pytest.mark.files
def test_extract_lzma_bcj_sparc(tmp_path):
    with py7zr.SevenZipFile(testdata_path.joinpath("lzma_bcj_sparc.7z").open(mode="rb")) as ar:
        ar.extractall(tmp_path)


@pytest.mark.files
def test_extract_lzma_bcj_2(tmp_path):
    with py7zr.SevenZipFile(testdata_path.joinpath("lzma_bcj_2.7z").open(mode="rb")) as ar:
        ar.extractall(tmp_path)


@pytest.mark.files
def test_extract_hidden_linux_folder(tmp_path):
    hidden_folder_name = ".hidden_folder"
    with py7zr.SevenZipFile(testdata_path.joinpath("hidden_linux_folder.7z").open(mode="rb")) as archive:
        assert sorted(archive.getnames()) == [
            hidden_folder_name,
        ]
        archive.extractall(path=tmp_path)
        assert tmp_path.joinpath(hidden_folder_name).exists()


@pytest.mark.files
def test_extract_hidden_linux_file(tmp_path):
    hidden_file_name = ".hidden_file.txt"
    with py7zr.SevenZipFile(testdata_path.joinpath("hidden_linux_file.7z").open(mode="rb")) as archive:
        assert sorted(archive.getnames()) == [
            hidden_file_name,
        ]
        archive.extractall(path=tmp_path)
        assert tmp_path.joinpath(hidden_file_name).exists()


@pytest.mark.files
def test_extract_root_path_arcname(tmp_path):
    # This test checks the extraction of a file with a arcname like
    # "/a/b/test.txt" which shouldn't fail.
    filename_7z = testdata_path.joinpath("root_path_arcname.7z")
    content = bytes("This is a test", "ascii")
    filename = "a/b/test.txt"  # expected arcname

    with py7zr.SevenZipFile(filename_7z, "r") as archive:
        iterations = archive.getnames()
        assert len(iterations) == 1

        factory = py7zr.io.BytesIOFactory(32)
        archive.extract(targets=iterations, factory=factory)
        assert len(factory.products) == 1
        assert filename in factory.products.keys()
        assert factory.products[filename].read() == content

    with py7zr.SevenZipFile(filename_7z, "r") as archive:
        archive.extractall(path=tmp_path)
        assert tmp_path.joinpath(filename).exists()


@pytest.mark.files
def test_extract_target_parent_folder(tmp_path):
    target_path = pathlib.Path(os.path.relpath(tmp_path, os.getcwd()))
    f = "solid.7z"
    archive = py7zr.SevenZipFile(testdata_path.joinpath(f).open(mode="rb"))
    check_archive(archive, target_path, False)


@pytest.mark.unit
@pytest.mark.parametrize(
    "filters",
    [
        [{"id": py7zr.FILTER_LZMA2, "preset": 1}],
        [{"id": py7zr.FILTER_LZMA, "preset": 1}],
    ],
    ids=["lzma2", "lzma"],
)
def test_extract_solid_does_not_read_ahead_of_decoder(tmp_path, monkeypatch, filters):
    block_size = 64 * 1024
    monkeypatch.setattr(py7zr.compressor, "get_default_blocksize", lambda: block_size)
    path = tmp_path.joinpath("solid_random.7z")
    rnd = random.Random(626)
    with py7zr.SevenZipFile(path, "w", filters=filters) as archive:
        for i in range(64):
            archive.writestr(rnd.randbytes(16 * 1024), f"member{i:04d}.bin")
    written = 0
    max_ahead = 0

    class TrackingIO(py7zr.io.NullIO):
        def write(self, data):
            nonlocal written, max_ahead
            written += len(data)
            max_ahead = max(max_ahead, folder.decompressor.consumed - written)
            return len(data)

    class TrackingFactory(py7zr.io.WriterFactory):
        def create(self, filename):
            return TrackingIO()

    with py7zr.SevenZipFile(path, "r") as archive:
        folder = archive.header.main_streams.unpackinfo.folders[0]
        archive.extractall(factory=TrackingFactory())
    assert written == 64 * 16 * 1024
    assert max_ahead <= 2 * block_size


@pytest.mark.unit
@pytest.mark.parametrize("filter_id", [py7zr.FILTER_LZMA2, py7zr.FILTER_LZMA], ids=["lzma2", "lzma"])
def test_extract_solid_member_ending_at_read_boundary(tmp_path, monkeypatch, filter_id):
    block_size = 64 * 1024
    monkeypatch.setattr(py7zr.compressor, "get_default_blocksize", lambda: block_size)
    filters = [{"id": filter_id, "preset": 1}]
    data = random.Random(626).randbytes(4 * block_size)
    packed = lzma.compress(data, format=lzma.FORMAT_RAW, filters=filters)
    # first.bin ends where the decoder runs out of the first block of packed input.
    split = len(lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=filters).decompress(packed[:block_size]))
    path = tmp_path.joinpath("boundary.7z")
    with py7zr.SevenZipFile(path, "w", filters=filters) as archive:
        archive.writestr(data[:split], "first.bin")
        archive.writestr(data[split:], "second.bin")
    with py7zr.SevenZipFile(path, "r") as archive:
        archive.extractall(path=tmp_path)
    assert tmp_path.joinpath("first.bin").read_bytes() == data[:split]
    assert tmp_path.joinpath("second.bin").read_bytes() == data[split:]


@pytest.mark.unit
def test_extract_solid_bcj_lzma1_small_members(tmp_path, monkeypatch):
    monkeypatch.setattr(py7zr.compressor, "get_default_blocksize", lambda: 64 * 1024)
    monkeypatch.setattr(py7zr.py7zr, "get_memory_limit", lambda: 65530)
    filters = [{"id": py7zr.FILTER_X86}, {"id": py7zr.FILTER_LZMA, "preset": 1}]
    rnd = random.Random(626)
    members = {f"member{i}.bin": rnd.randbytes(size) for i, size in enumerate([1, 250000, 3, 5, 100000])}
    path = tmp_path.joinpath("bcj_lzma1.7z")
    with py7zr.SevenZipFile(path, "w", filters=filters) as archive:
        for name, data in members.items():
            archive.writestr(data, name)
    with py7zr.SevenZipFile(path, "r") as archive:
        archive.extractall(path=tmp_path)
    for name, data in members.items():
        assert tmp_path.joinpath(name).read_bytes() == data


@pytest.mark.unit
@pytest.mark.parametrize("corrupt_crc", [False, True], ids=["valid_crc", "bad_crc"])
@pytest.mark.parametrize("block_size", [64 * 1024, 32 * 1024], ids=["one_block", "two_blocks"])
def test_extract_solid_reads_packed_tail_for_folder_crc(tmp_path, monkeypatch, block_size, corrupt_crc):
    monkeypatch.setattr(py7zr.compressor, "get_default_blocksize", lambda: block_size)
    monkeypatch.setattr(py7zr.py7zr, "get_memory_limit", lambda: block_size)
    # Raw LZMA2: one uncompressed chunk of 65533 bytes plus the end marker, 1 byte more than whole blocks.
    packed = b"\x01\xff\xfc" + b"A" * 65533 + b"\x00"
    assert len(packed) % block_size == 1
    folder_crc = binascii.crc32(b"A" * 65533) ^ (0xFFFFFFFF if corrupt_crc else 0)
    # One folder with a folder CRC, two members of 1 and 65532 bytes without member CRCs.
    header = (
        b"\x01\x04\x06\x00\x01\x09\xc1\x01\x00\x00"
        + b"\x07\x0b\x01\x00\x01\x21\x21\x01\x18\x0c\xc0\xfd\xff"
        + b"\x0a\x01"
        + folder_crc.to_bytes(4, "little")
        + b"\x00\x08\x0d\x02\x09\x01\x00\x00"
        + b"\x05\x02\x11\x09\x00a\x00\x00\x00b\x00\x00\x00\x00\x00"
    )
    next_header = len(packed).to_bytes(8, "little") + len(header).to_bytes(8, "little")
    next_header += binascii.crc32(header).to_bytes(4, "little")
    start_header = b"\x00\x04" + binascii.crc32(next_header).to_bytes(4, "little") + next_header
    path = tmp_path.joinpath("folder_crc_only.7z")
    path.write_bytes(b"7z\xbc\xaf\x27\x1c" + start_header + packed + header)
    with py7zr.SevenZipFile(path, "r") as archive:
        assert [f.crc32 for f in archive.files] == [None, None]
        if corrupt_crc:
            with pytest.raises(CrcError):
                archive.extractall(path=tmp_path)
        else:
            archive.extractall(path=tmp_path)
            assert tmp_path.joinpath("a").read_bytes() == b"A"
            assert tmp_path.joinpath("b").read_bytes() == b"A" * 65532
