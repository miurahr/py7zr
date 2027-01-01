import binascii
import ctypes
import errno
import filecmp
import hashlib
import io
import lzma
import os
import pathlib
import shutil
import stat
import sys
from datetime import datetime, timezone

import pytest

import py7zr.archiveinfo
import py7zr.compressor
import py7zr.helpers
import py7zr.properties
from py7zr import SevenZipFile, pack_7zarchive
from py7zr.py7zr import FILE_ATTRIBUTE_UNIX_EXTENSION

from . import libarchive_extract, ltime, p7zip_test

testdata_path = os.path.join(os.path.dirname(__file__), "data")


def check_bit(val, mask):
    return val & mask == mask


@pytest.mark.basic
def test_writeall_tempdir(tmp_path):
    source = tmp_path / "source"
    target = tmp_path / "target.7z"
    dest = tmp_path / "extract"
    source.mkdir()
    dest.mkdir()
    test_file = source / "test.txt"
    test_file.write_text("hello")
    # TemporaryDirectory usually has 0o700 permissions
    with SevenZipFile(target, "w") as szf:
        szf.writeall(source, "foo")

    with SevenZipFile(target, "r") as szf:
        szf.extractall(path=dest)

    extracted_dir = dest / "foo"
    extracted_file = extracted_dir / "test.txt"
    assert extracted_dir.is_dir()
    assert extracted_file.is_file()
    assert extracted_file.read_text() == "hello"
    # Check permissions if on posix
    if os.name == "posix":
        # It should have at least read permission for owner
        assert (extracted_file.stat().st_mode & stat.S_IRUSR) != 0
        assert (extracted_file.stat().st_mode & stat.S_IWUSR) != 0
        assert (extracted_dir.stat().st_mode & stat.S_IRUSR) != 0
        assert (extracted_dir.stat().st_mode & stat.S_IWUSR) != 0
        assert (extracted_dir.stat().st_mode & stat.S_IXUSR) != 0


@pytest.mark.basic
def test_compress_single_encoded_header(capsys, tmp_path):
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w")
    archive.set_encoded_header_mode(True)
    archive.writeall(os.path.join(testdata_path, "test1.txt"), "test1.txt")
    assert len(archive.files) == 1
    archive.close()
    with target.open("rb") as target_archive:
        val = target_archive.read(1000)
        assert val.startswith(py7zr.properties.MAGIC_7Z)
    archive = py7zr.SevenZipFile(target, "r")
    assert archive.testzip() is None
    archive.close()
    mtime = datetime.fromtimestamp(pathlib.Path(os.path.join(testdata_path, "test1.txt")).stat().st_mtime, timezone.utc)
    expected = (
        "total 1 files and directories in archive\n"
        "   Date      Time    Attr         Size   Compressed  Name\n"
        "------------------- ----- ------------ ------------  ------------------------\n"
    )
    expected += "{} ....A           33           37  test1.txt\n".format(ltime(mtime))
    expected += "------------------- ----- ------------ ------------  ------------------------\n"
    cli = py7zr.cli.Cli()
    cli.run(["l", str(target)])
    out, err = capsys.readouterr()
    assert expected == out
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.basic
def test_compress_directory_encoded_header(tmp_path):
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w")
    archive.set_encoded_header_mode(True)
    archive.writeall(os.path.join(testdata_path, "src"), "src")
    assert len(archive.files) == 2
    archive._write_flush()
    assert archive.header.main_streams.packinfo.numstreams == 1
    assert archive.header.main_streams.packinfo.packsizes == [17]
    assert archive.header.main_streams.unpackinfo.numfolders == 1
    assert len(archive.header.main_streams.unpackinfo.folders) == 1
    assert len(archive.header.main_streams.unpackinfo.folders[0].coders) == 2
    assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numinstreams"] == 1
    assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numoutstreams"] == 1
    assert archive.header.main_streams.substreamsinfo.unpacksizes == [11]
    assert len(archive.header.files_info.files) == 2
    archive._fpclose()
    with target.open("rb") as target_archive:
        val = target_archive.read(1000)
        assert val.startswith(py7zr.properties.MAGIC_7Z)
    archive = py7zr.SevenZipFile(target, "r")
    assert archive.testzip() is None
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.files
def test_compress_files_encoded_header(tmp_path):
    tmp_path.joinpath("src").mkdir()
    tmp_path.joinpath("tgt").mkdir()
    py7zr.unpack_7zarchive(os.path.join(testdata_path, "test_1.7z"), path=tmp_path.joinpath("src"))
    target = tmp_path.joinpath("target.7z")
    os.chdir(tmp_path.joinpath("src"))
    archive = py7zr.SevenZipFile(target, "w")
    archive.set_encoded_header_mode(True)
    archive.writeall(".")
    archive._write_flush()
    assert len(archive.files) == 4
    assert len(archive.header.files_info.files) == 4
    expected = [True, False, False, False]
    for i, f in enumerate(archive.header.files_info.files):
        f["emptystream"] = expected[i]
    assert archive.header.files_info.emptyfiles == [True, False, False, False]
    assert archive.header.files_info.files[3]["emptystream"] is False
    expected_attributes = stat.FILE_ATTRIBUTE_ARCHIVE | 0x8000 | (stat.S_IFREG << 16)
    if os.name == "posix":
        expected_attributes |= 0o644 << 16
    assert archive.header.files_info.files[3]["attributes"] == expected_attributes
    assert archive.header.files_info.files[3]["maxsize"] == 441
    assert archive.header.files_info.files[3]["uncompressed"] == 559
    assert archive.header.main_streams.packinfo.numstreams == 1
    assert archive.header.main_streams.packinfo.packsizes == [441]
    assert archive.header.main_streams.substreamsinfo.num_unpackstreams_folders == [3]
    assert archive.header.main_streams.substreamsinfo.digestsdefined == [
        True,
        True,
        True,
    ]
    assert archive.header.main_streams.substreamsinfo.digests == [
        3010113243,
        3703540999,
        2164028094,
    ]
    assert archive.header.main_streams.substreamsinfo.unpacksizes == [111, 58, 559]
    assert len(archive.header.main_streams.unpackinfo.folders) == 1
    assert len(archive.header.main_streams.unpackinfo.folders[0].coders) == 2
    assert archive.header.main_streams.unpackinfo.numfolders == 1
    assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numinstreams"] == 1
    assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numoutstreams"] == 1
    assert archive.header.main_streams.unpackinfo.folders[0].solid
    assert len(archive.header.main_streams.unpackinfo.folders[0].bindpairs) == 1
    assert archive.header.main_streams.unpackinfo.folders[0].solid is True
    assert archive.header.main_streams.unpackinfo.folders[0].unpacksizes == [
        728,
        728,
    ]  # 728 = 111 + 58 + 559
    assert archive.header.main_streams.unpackinfo.folders[0].digestdefined is False
    assert archive.header.main_streams.unpackinfo.folders[0].crc is None
    archive._fpclose()
    reader = py7zr.SevenZipFile(target, "r")
    reader.extractall(path=tmp_path.joinpath("tgt"))
    reader.close()
    m = hashlib.sha256()
    m.update((tmp_path / "tgt" / "setup.py").open("rb").read())
    assert m.digest() == binascii.unhexlify("b916eed2a4ee4e48c51a2b51d07d450de0be4dbb83d20e67f6fd166ff7921e49")
    m = hashlib.sha256()
    m.update((tmp_path / "tgt" / "scripts" / "py7zr").open("rb").read())
    assert m.digest() == binascii.unhexlify("b0385e71d6a07eb692f5fb9798e9d33aaf87be7dfff936fd2473eab2a593d4fd")
    dc = filecmp.dircmp(tmp_path.joinpath("src"), tmp_path.joinpath("tgt"))
    assert dc.diff_files == []
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.basic
def test_compress_file_0(capsys, tmp_path):
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w")
    archive.set_encoded_header_mode(False)
    archive.writeall(os.path.join(testdata_path, "test1.txt"), "test1.txt")
    assert len(archive.files) == 1
    archive.close()
    with target.open("rb") as target_archive:
        val = target_archive.read(1000)
        assert val.startswith(py7zr.properties.MAGIC_7Z)
    archive = py7zr.SevenZipFile(target, "r")
    assert archive.header.main_streams.substreamsinfo.num_unpackstreams_folders[0] == 1
    assert archive.testzip() is None
    mtime = datetime.fromtimestamp(pathlib.Path(os.path.join(testdata_path, "test1.txt")).stat().st_mtime, timezone.utc)
    expected = (
        "total 1 files and directories in archive\n"
        "   Date      Time    Attr         Size   Compressed  Name\n"
        "------------------- ----- ------------ ------------  ------------------------\n"
    )
    expected += "{} ....A           33           37  test1.txt\n".format(ltime(mtime))
    expected += "------------------- ----- ------------ ------------  ------------------------\n"
    cli = py7zr.cli.Cli()
    cli.run(["l", str(target)])
    out, err = capsys.readouterr()
    archive.close()
    assert expected == out


@pytest.mark.basic
def test_compress_directory(tmp_path):
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w")
    archive.set_encoded_header_mode(False)
    archive.writeall(os.path.join(testdata_path, "src"), "src")
    assert len(archive.files) == 2
    archive._write_flush()
    assert archive.header.main_streams.packinfo.numstreams == 1
    assert archive.header.main_streams.packinfo.packsizes == [17]
    assert archive.header.main_streams.unpackinfo.numfolders == 1
    assert len(archive.header.main_streams.unpackinfo.folders) == 1
    assert len(archive.header.main_streams.unpackinfo.folders[0].coders) == 2
    assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numinstreams"] == 1
    assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numoutstreams"] == 1
    assert archive.header.main_streams.substreamsinfo.unpacksizes == [11]
    assert len(archive.header.files_info.files) == 2
    archive._fpclose()
    with target.open("rb") as target_archive:
        val = target_archive.read(1000)
        assert val.startswith(py7zr.properties.MAGIC_7Z)
    archive = py7zr.SevenZipFile(target, "r")
    assert archive.testzip() is None
    archive.close()
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.files
def test_compress_files_1(tmp_path):
    tmp_path.joinpath("src").mkdir()
    tmp_path.joinpath("tgt").mkdir()
    py7zr.unpack_7zarchive(os.path.join(testdata_path, "test_1.7z"), path=tmp_path.joinpath("src"))
    target = tmp_path.joinpath("target.7z")
    os.chdir(tmp_path.joinpath("src"))
    archive = py7zr.SevenZipFile(target, "w")
    archive.set_encoded_header_mode(False)
    archive.writeall(".")
    archive._write_flush()
    assert len(archive.files) == 4
    assert len(archive.header.files_info.files) == 4
    expected = [True, False, False, False]
    for i, f in enumerate(archive.header.files_info.files):
        f["emptystream"] = expected[i]
    assert archive.header.files_info.emptyfiles == [True, False, False, False]
    assert archive.header.files_info.files[3]["emptystream"] is False
    expected_attributes = stat.FILE_ATTRIBUTE_ARCHIVE | 0x8000 | (stat.S_IFREG << 16)
    if os.name == "posix":
        expected_attributes |= 0o644 << 16
    assert archive.header.files_info.files[3]["attributes"] == expected_attributes
    assert archive.header.files_info.files[3]["maxsize"] == 441
    assert archive.header.files_info.files[3]["uncompressed"] == 559
    assert archive.header.files_info.files[1]["filename"] == "scripts/py7zr"
    assert archive.header.files_info.files[3]["filename"] == "setup.py"
    assert archive.header.main_streams.packinfo.numstreams == 1
    assert archive.header.main_streams.packinfo.packsizes == [441]
    assert archive.header.main_streams.substreamsinfo.num_unpackstreams_folders == [3]
    assert archive.header.main_streams.substreamsinfo.digestsdefined == [
        True,
        True,
        True,
    ]
    assert archive.header.main_streams.substreamsinfo.digests == [
        3010113243,
        3703540999,
        2164028094,
    ]
    assert archive.header.main_streams.substreamsinfo.unpacksizes == [111, 58, 559]
    assert len(archive.header.main_streams.unpackinfo.folders) == 1
    assert len(archive.header.main_streams.unpackinfo.folders[0].coders) == 2
    assert archive.header.main_streams.unpackinfo.numfolders == 1
    assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numinstreams"] == 1
    assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numoutstreams"] == 1
    assert archive.header.main_streams.unpackinfo.folders[0].solid
    assert len(archive.header.main_streams.unpackinfo.folders[0].bindpairs) == 1
    assert archive.header.main_streams.unpackinfo.folders[0].solid is True
    assert archive.header.main_streams.unpackinfo.folders[0].unpacksizes == [
        728,
        728,
    ]  # 728 = 111 + 58 + 559
    assert archive.header.main_streams.unpackinfo.folders[0].digestdefined is False
    assert archive.header.main_streams.unpackinfo.folders[0].crc is None
    archive._fpclose()
    reader = py7zr.SevenZipFile(target, "r")
    reader.extractall(path=tmp_path.joinpath("tgt"))
    reader.close()
    m = hashlib.sha256()
    m.update((tmp_path / "tgt" / "setup.py").open("rb").read())
    assert m.digest() == binascii.unhexlify("b916eed2a4ee4e48c51a2b51d07d450de0be4dbb83d20e67f6fd166ff7921e49")
    m = hashlib.sha256()
    m.update((tmp_path / "tgt" / "scripts" / "py7zr").open("rb").read())
    assert m.digest() == binascii.unhexlify("b0385e71d6a07eb692f5fb9798e9d33aaf87be7dfff936fd2473eab2a593d4fd")
    dc = filecmp.dircmp(tmp_path.joinpath("src"), tmp_path.joinpath("tgt"))
    assert dc.diff_files == []
    #
    with py7zr.SevenZipFile(target, "r") as archive:
        assert archive.test() is None
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.api
def test_register_archive_format(tmp_path):
    tmp_path.joinpath("src").mkdir()
    tmp_path.joinpath("tgt").mkdir()
    # Prepare test data
    py7zr.unpack_7zarchive(os.path.join(testdata_path, "test_1.7z"), path=tmp_path.joinpath("src"))
    #
    shutil.register_archive_format("7zip", pack_7zarchive, description="7zip archive")
    shutil.make_archive(str(tmp_path.joinpath("target")), "7zip", str(tmp_path.joinpath("src")))
    # check result
    archive = SevenZipFile(tmp_path.joinpath("target.7z"), "r")
    archive.extractall(path=tmp_path.joinpath("tgt"))
    archive.close()
    m = hashlib.sha256()
    m.update((tmp_path / "tgt" / "setup.py").open("rb").read())
    assert m.digest() == binascii.unhexlify("b916eed2a4ee4e48c51a2b51d07d450de0be4dbb83d20e67f6fd166ff7921e49")
    m = hashlib.sha256()
    m.update((tmp_path / "tgt" / "scripts" / "py7zr").open("rb").read())
    assert m.digest() == binascii.unhexlify("b0385e71d6a07eb692f5fb9798e9d33aaf87be7dfff936fd2473eab2a593d4fd")


@pytest.mark.api
def test_register_archive_format_dry_run(tmp_path):
    # shutil.make_archive() documents that "If dry_run is true, no archive is
    # created, but the operations that would be executed are logged", and its
    # own zip/tar archivers honor that. pack_7zarchive() must do the same
    # instead of writing the archive anyway.
    tmp_path.joinpath("src").mkdir()
    py7zr.unpack_7zarchive(os.path.join(testdata_path, "test_1.7z"), path=tmp_path.joinpath("src"))
    #
    shutil.register_archive_format("7zip", pack_7zarchive, description="7zip archive")
    target = tmp_path.joinpath("target")
    result = shutil.make_archive(str(target), "7zip", str(tmp_path.joinpath("src")), dry_run=True)
    # the reported would-be filename is still returned...
    assert result == str(target) + ".7z"
    # ...but nothing is actually written to disk.
    assert not os.path.exists(result)


@pytest.mark.api
def test_compress_with_simple_filter(tmp_path):
    my_filters = [
        {"id": py7zr.FILTER_LZMA2, "preset": py7zr.PRESET_DEFAULT},
    ]
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w", filters=my_filters)
    archive.writeall(os.path.join(testdata_path, "src"), "src")
    archive.close()
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.api
def test_compress_with_custom_filter(tmp_path):
    my_filters = [
        {"id": py7zr.FILTER_DELTA, "dist": 5},
        {"id": py7zr.FILTER_LZMA2, "preset": 7 | py7zr.PRESET_EXTREME},
    ]
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w", filters=my_filters)
    archive.set_encoded_header_mode(True)
    archive.writeall(os.path.join(testdata_path, "src"), "src")
    archive.header.main_streams.packinfo.enable_digests = True
    archive.close()
    #
    with py7zr.SevenZipFile(target, "r") as arc:
        assert arc.test()
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.files
def test_compress_files_2(tmp_path):
    tmp_path.joinpath("src").mkdir()
    tmp_path.joinpath("tgt").mkdir()
    py7zr.unpack_7zarchive(os.path.join(testdata_path, "test_2.7z"), path=tmp_path.joinpath("src"))
    target = tmp_path.joinpath("target.7z")
    os.chdir(str(tmp_path.joinpath("src")))
    archive = py7zr.SevenZipFile(target, "w")
    archive.set_encoded_header_mode(False)
    archive.writeall(".")
    archive.close()
    reader = py7zr.SevenZipFile(target, "r")
    reader.extractall(path=tmp_path.joinpath("tgt"))
    reader.close()
    dc = filecmp.dircmp(tmp_path.joinpath("src"), tmp_path.joinpath("tgt"))
    assert dc.diff_files == []
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.files
@pytest.mark.skipif(
    sys.platform.startswith("win") and (ctypes.windll.shell32.IsUserAnAdmin() == 0),
    reason="Administrator rights is required to make symlink on windows",
)
def test_compress_files_3(tmp_path):
    tmp_path.joinpath("src").mkdir()
    tmp_path.joinpath("tgt").mkdir()
    py7zr.unpack_7zarchive(os.path.join(testdata_path, "test_3.7z"), path=tmp_path.joinpath("src"))
    target = tmp_path.joinpath("target.7z")
    os.chdir(tmp_path.joinpath("src"))
    archive = py7zr.SevenZipFile(target, "w")
    archive.set_encoded_header_mode(False)
    archive.writeall(".")
    archive.close()
    reader = py7zr.SevenZipFile(target, "r")
    reader.extractall(path=tmp_path.joinpath("tgt"))
    reader.close()
    dc = filecmp.dircmp(tmp_path.joinpath("src"), tmp_path.joinpath("tgt"))
    assert dc.diff_files == []
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.files
@pytest.mark.skipif(
    sys.platform.startswith("win") and (ctypes.windll.shell32.IsUserAnAdmin() == 0),
    reason="Administrator rights is required to make symlink on windows",
)
def test_compress_symlink(tmp_path):
    tmp_path.joinpath("src").mkdir()
    tmp_path.joinpath("tgt").mkdir()
    py7zr.unpack_7zarchive(os.path.join(testdata_path, "symlink.7z"), path=tmp_path.joinpath("src"))
    target = tmp_path.joinpath("target.7z")
    os.chdir(tmp_path.joinpath("src"))
    filters = [
        {"id": lzma.FILTER_LZMA2, "preset": 7 | lzma.PRESET_EXTREME},
    ]
    archive = py7zr.SevenZipFile(target, "w", filters=filters)
    archive.set_encoded_header_mode(False)
    archive.writeall(".")
    archive._write_flush()
    assert len(archive.header.files_info.files) == 6
    assert archive.header.main_streams.substreamsinfo.num_unpackstreams_folders == [5]
    assert len(archive.files) == 6
    assert len(archive.header.files_info.files) == 6
    expected = [True, False, False, False, False, False]
    for i, f in enumerate(archive.header.files_info.files):
        f["emptystream"] = expected[i]
    assert archive.header.files_info.files[5]["maxsize"] == 1543
    assert archive.header.main_streams.packinfo.packsizes == [1543]
    assert archive.header.files_info.files[4]["uncompressed"] == 6536
    assert archive.header.files_info.files[1]["filename"] == "lib/libabc.so"
    assert archive.header.files_info.files[2]["filename"] == "lib/libabc.so.1"
    if os.name == "nt":
        assert check_bit(
            archive.header.files_info.files[2]["attributes"],
            stat.FILE_ATTRIBUTE_REPARSE_POINT,
        )
    else:
        assert check_bit(
            archive.header.files_info.files[2]["attributes"],
            FILE_ATTRIBUTE_UNIX_EXTENSION,
        )
        assert stat.S_ISLNK(archive.header.files_info.files[2]["attributes"] >> 16)
    assert archive.header.main_streams.packinfo.numstreams == 1
    assert archive.header.main_streams.substreamsinfo.digestsdefined == [
        True,
        True,
        True,
        True,
        True,
    ]
    assert archive.header.main_streams.substreamsinfo.unpacksizes == [
        11,
        13,
        15,
        6536,
        3,
    ]
    assert archive.header.main_streams.substreamsinfo.digests == [
        4262439050,
        2607345479,
        2055456646,
        437637236,
        2836347852,
    ]
    assert archive.header.main_streams.substreamsinfo.num_unpackstreams_folders == [5]
    assert len(archive.header.main_streams.unpackinfo.folders) == 1
    assert len(archive.header.main_streams.unpackinfo.folders[0].coders) == 1
    assert archive.header.main_streams.unpackinfo.numfolders == 1
    assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numinstreams"] == 1
    assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numoutstreams"] == 1
    assert archive.header.main_streams.unpackinfo.folders[0].solid
    assert archive.header.main_streams.unpackinfo.folders[0].bindpairs == []
    assert archive.header.main_streams.unpackinfo.folders[0].solid is True
    assert archive.header.main_streams.unpackinfo.folders[0].unpacksizes == [6578]
    assert archive.header.main_streams.unpackinfo.folders[0].digestdefined is False
    assert archive.header.main_streams.unpackinfo.folders[0].crc is None
    archive._fpclose()
    reader = py7zr.SevenZipFile(target, "r")
    reader.extractall(path=tmp_path.joinpath("tgt"))
    reader.close()


@pytest.mark.files
def test_compress_zerofile(tmp_path):
    tmp_path.joinpath("src").mkdir()
    tmp_path.joinpath("tgt").mkdir()
    with tmp_path.joinpath("src", "f").open(mode="w") as f:
        f.write("")
    target = tmp_path.joinpath("target.7z")
    os.chdir(tmp_path.joinpath("src"))
    archive = py7zr.SevenZipFile(target, "w")
    archive.set_encoded_header_mode(False)
    archive.writeall(".")
    archive._write_flush()
    assert len(archive.header.files_info.files) == 1
    assert archive.header.main_streams.substreamsinfo.num_unpackstreams_folders == [1]
    assert len(archive.files) == 1
    assert len(archive.header.files_info.files) == 1
    expected = [True]
    for i, f in enumerate(archive.header.files_info.files):
        f["emptystream"] = expected[i]
    archive._fpclose()
    reader = py7zr.SevenZipFile(target, "r")
    reader.extractall(path=tmp_path.joinpath("tgt"))
    reader.close()
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.files
def test_compress_directories(tmp_path):
    tmp_path.joinpath("src").mkdir()
    tmp_path.joinpath("tgt1").mkdir()
    tmp_path.joinpath("tgt2").mkdir()
    # target files
    tmp_path.joinpath("src", "dir1").mkdir()
    tmp_path.joinpath("src", "dir2").mkdir()
    tmp_path.joinpath("src", "dir3").mkdir()
    tmp_path.joinpath("src", "dir4").mkdir()
    tmp_path.joinpath("src", "dir5").mkdir()
    tmp_path.joinpath("src", "dir6").mkdir()
    tmp_path.joinpath("src", "dir7").mkdir()
    tmp_path.joinpath("src", "dir8").mkdir()
    target = tmp_path.joinpath("target.7z")
    os.chdir(tmp_path.joinpath("src"))
    archive = py7zr.SevenZipFile(target, "w")
    archive.set_encoded_header_mode(False)
    archive.writeall(".")
    archive._write_flush()
    for i, f in enumerate(archive.header.files_info.files):
        f["emptystream"] = True
    archive._fpclose()
    reader = py7zr.SevenZipFile(target, "r")
    reader.extractall(path=tmp_path.joinpath("tgt1"))
    reader.close()
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.files
@pytest.mark.skipif(
    sys.platform.startswith("win") and (ctypes.windll.shell32.IsUserAnAdmin() == 0),
    reason="Administrator rights is required to make symlink on windows",
)
def test_compress_absolute_symlink_as_relative(tmp_path):
    # test case derived by github issue#112
    src = tmp_path / "src"
    # create symbolic link and actual file
    src.mkdir()
    src.joinpath("rel").mkdir()
    origin = src / "Original1.txt"
    with origin.open("w") as f:
        f.write("Original1.txt")
    s = src / "rel" / "link_to_Original1.txt"
    s.symlink_to(origin, False)
    # create archive with symlink
    target = tmp_path / "symb_2.7z"
    with py7zr.SevenZipFile(target, "w") as archive:
        for fname, arcname in [
            (origin, "Original1.txt"),
            (s.parent, "rel"),
            (s, "rel/link_to_Original1.txt"),
        ]:
            archive.write(fname, arcname)
    # extract archive
    with py7zr.SevenZipFile(target, "r") as archive:
        archive.extractall(path=tmp_path.joinpath("tgt"))
    # check link
    tpath = py7zr.helpers.readlink(tmp_path / "tgt" / "rel" / "link_to_Original1.txt")
    assert pathlib.Path(tpath).as_posix() == "../Original1.txt"


@pytest.mark.files
@pytest.mark.skipif(
    sys.platform.startswith("win") and (ctypes.windll.shell32.IsUserAnAdmin() == 0),
    reason="Administrator rights is required to make symlink on windows",
)
def test_compress_files_deref(tmp_path):
    tmp_path.joinpath("src").mkdir()
    tmp_path.joinpath("tgt").mkdir()
    py7zr.unpack_7zarchive(os.path.join(testdata_path, "symlink.7z"), path=tmp_path.joinpath("src"))
    target = tmp_path.joinpath("target.7z")
    os.chdir(tmp_path.joinpath("src"))
    with py7zr.SevenZipFile(target, "w", dereference=True) as archive:
        archive.writeall(".")
    with py7zr.SevenZipFile(target, "r") as reader:
        reader.extractall(path=tmp_path.joinpath("tgt"))
    assert tmp_path.joinpath("tgt").joinpath("lib64").is_dir()
    assert tmp_path.joinpath("tgt").joinpath("lib/libabc.so").is_file()
    assert tmp_path.joinpath("tgt").joinpath("lib64/libabc.so").is_file()


@pytest.mark.files
@pytest.mark.skipif(
    sys.platform.startswith("win") and (ctypes.windll.shell32.IsUserAnAdmin() == 0),
    reason="Administrator rights is required to make symlink on windows",
)
def test_compress_files_deref_writeall_override(tmp_path):
    # writeall(dereference=True) must override the constructor default (False) for every member.
    tmp_path.joinpath("src").mkdir()
    py7zr.unpack_7zarchive(os.path.join(testdata_path, "symlink.7z"), path=tmp_path.joinpath("src"))
    target = tmp_path.joinpath("target.7z")
    with py7zr.SevenZipFile(target, "w") as archive:
        archive.writeall(tmp_path.joinpath("src"), "src", dereference=True)
    with py7zr.SevenZipFile(target, "r") as reader:
        assert not any(f.is_symlink for f in reader.list())


@pytest.mark.files
@pytest.mark.skipif(
    sys.platform.startswith("win") and (ctypes.windll.shell32.IsUserAnAdmin() == 0),
    reason="Administrator rights is required to make symlink on windows",
)
@pytest.mark.parametrize("default, override", [(False, True), (True, False)])
def test_compress_file_deref_write_override(tmp_path, default, override):
    # write(dereference=...) must override the constructor default.
    tmp_path.joinpath("target.txt").write_bytes(b"target data")
    link = tmp_path.joinpath("link")
    link.symlink_to("target.txt")
    target = tmp_path.joinpath("target.7z")
    with py7zr.SevenZipFile(target, "w", dereference=default) as archive:
        archive.write(link, "link", dereference=override)
    with py7zr.SevenZipFile(target, "r") as reader:
        assert reader.getinfo("link").is_symlink is not override


@pytest.mark.basic
def test_compress_lzma2_bcj(tmp_path):
    my_filters = [{"id": py7zr.FILTER_X86}, {"id": py7zr.FILTER_LZMA2, "preset": 7}]
    tmp_path.joinpath("src").mkdir()
    tmp_path.joinpath("tgt").mkdir()
    py7zr.unpack_7zarchive(os.path.join(testdata_path, "lzma2bcj.7z"), path=tmp_path.joinpath("src"))
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w", filters=my_filters)
    archive.writeall(tmp_path / "src", "src")
    archive._write_flush()
    assert archive.header.main_streams.substreamsinfo.num_unpackstreams_folders == [12]
    assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numinstreams"] == 1
    assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numoutstreams"] == 1
    assert archive.header.main_streams.unpackinfo.folders[0].coders[1]["numinstreams"] == 1
    assert archive.header.main_streams.unpackinfo.folders[0].coders[1]["numoutstreams"] == 1
    assert archive.header.main_streams.unpackinfo.folders[0].solid
    assert archive.header.main_streams.unpackinfo.folders[0].bindpairs[0].incoder == 1
    assert archive.header.main_streams.unpackinfo.folders[0].bindpairs[0].outcoder == 0
    assert archive.header.main_streams.unpackinfo.folders[0].digestdefined is False
    assert archive.header.main_streams.unpackinfo.folders[0].crc is None
    archive._fpclose()
    #
    with py7zr.SevenZipFile(target, "r") as archive:
        assert archive.header.main_streams.substreamsinfo.num_unpackstreams_folders == [12]
        assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numinstreams"] == 1
        assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numoutstreams"] == 1
        assert archive.header.main_streams.unpackinfo.folders[0].coders[1]["numinstreams"] == 1
        assert archive.header.main_streams.unpackinfo.folders[0].coders[1]["numoutstreams"] == 1
        assert archive.header.main_streams.unpackinfo.folders[0].bindpairs[0].incoder == 1
        assert archive.header.main_streams.unpackinfo.folders[0].bindpairs[0].outcoder == 0
        assert archive.header.main_streams.unpackinfo.folders[0].digestdefined is False
        assert archive.header.main_streams.unpackinfo.folders[0].crc is None
        archive.extractall(path=tmp_path / "tgt")
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.files
@pytest.mark.skipif(
    sys.platform.startswith("win") and (ctypes.windll.shell32.IsUserAnAdmin() == 0),
    reason="Administrator rights is required to make symlink on windows",
)
@pytest.mark.skipif(
    sys.platform.startswith("win") and sys.version_info < (3, 7),
    reason="requires python3.7 or higher for windows",
)
def test_compress_files_deref_loop(tmp_path):
    tmp_path.joinpath("src").mkdir()
    tmp_path.joinpath("tgt").mkdir()
    py7zr.unpack_7zarchive(os.path.join(testdata_path, "symlink.7z"), path=tmp_path.joinpath("src"))
    target = tmp_path.joinpath("target.7z")
    os.chdir(str(tmp_path.joinpath("src")))
    # create symlink loop
    tmp_path.joinpath("src/lib/parent").symlink_to(tmp_path.joinpath("src/lib"), target_is_directory=True)
    with py7zr.SevenZipFile(target, "w", dereference=True) as archive:
        archive.writeall(".")


@pytest.mark.basic
def test_compress_writestr1(tmp_path):
    my_filters = [
        {"id": py7zr.FILTER_LZMA2, "preset": py7zr.PRESET_DEFAULT},
    ]
    target = tmp_path.joinpath("target.7z")
    data = b"this is data"
    with py7zr.SevenZipFile(target, "w", filters=my_filters) as archive:
        archive.writestr(data, "src.txt")
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.basic
def test_compress_writestr2(tmp_path):
    my_filters = [
        {"id": py7zr.FILTER_LZMA2, "preset": py7zr.PRESET_DEFAULT},
    ]
    target = tmp_path.joinpath("target.7z")
    data = "this is data"
    with py7zr.SevenZipFile(target, "w", filters=my_filters) as archive:
        archive.writestr(data, "src.txt")
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.basic
def test_compress_writef1(tmp_path):
    my_filters = [
        {"id": py7zr.FILTER_LZMA2, "preset": py7zr.PRESET_DEFAULT},
    ]
    target = tmp_path.joinpath("target.7z")
    data = b"this is data"
    with py7zr.SevenZipFile(target, "w", filters=my_filters) as archive:
        archive.writef(io.BytesIO(data), "src.txt")
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.basic
def test_compress_writef2(tmp_path):
    my_filters = [
        {"id": py7zr.FILTER_LZMA2, "preset": py7zr.PRESET_DEFAULT},
    ]
    target = tmp_path.joinpath("target.7z")
    with open(os.path.join(testdata_path, "test1.txt"), "rb") as src:
        with py7zr.SevenZipFile(target, "w", filters=my_filters) as archive:
            archive.writef(src, "test1.txt")
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.basic
def test_compress_writef3(tmp_path):
    my_filters = [
        {"id": py7zr.FILTER_LZMA2, "preset": py7zr.PRESET_DEFAULT},
    ]
    target = tmp_path.joinpath("target.7z")
    with pytest.raises(ValueError):
        with open(os.path.join(testdata_path, "test1.txt"), "r") as src:
            with py7zr.SevenZipFile(target, "w", filters=my_filters) as archive:
                archive.writef(src, "test1.txt")


@pytest.mark.basic
def test_compress_copy(tmp_path):
    my_filters = [{"id": py7zr.FILTER_COPY}]
    tmp_path.joinpath("src").mkdir()
    tmp_path.joinpath("tgt").mkdir()
    py7zr.unpack_7zarchive(os.path.join(testdata_path, "lzma2bcj.7z"), path=tmp_path.joinpath("src"))
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w", filters=my_filters)
    archive.writeall(tmp_path / "src", "src")
    archive._write_flush()
    assert archive.header.main_streams.substreamsinfo.num_unpackstreams_folders == [12]
    assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numinstreams"] == 1
    assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numoutstreams"] == 1
    assert archive.header.main_streams.unpackinfo.folders[0].solid
    assert archive.header.main_streams.unpackinfo.folders[0].digestdefined is False
    assert archive.header.main_streams.unpackinfo.folders[0].crc is None
    archive._fpclose()
    #
    with py7zr.SevenZipFile(target, "r") as archive:
        archive.extractall(path=tmp_path / "tgt")
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.basic
def test_compress_multi_filter_delta(tmp_path):
    my_filters = [{"id": py7zr.FILTER_DELTA}, {"id": py7zr.FILTER_LZMA2, "preset": 7}]
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w", filters=my_filters)
    archive.writeall(os.path.join(testdata_path, "src"), "src")
    assert archive.files is not None
    assert len(archive.files) == 2
    for f in archive.files:
        assert f.filename in ("src", pathlib.Path("src").joinpath("bra.txt").as_posix())
    archive.set_encoded_header_mode(False)
    archive._write_flush()
    assert len(archive.header.files_info.files) == 2
    assert archive.header.main_streams.substreamsinfo.num_unpackstreams_folders == [1]
    assert len(archive.header.files_info.files) == 2
    assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numinstreams"] == 1
    assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numoutstreams"] == 1
    assert archive.header.main_streams.unpackinfo.folders[0].coders[1]["numinstreams"] == 1
    assert archive.header.main_streams.unpackinfo.folders[0].coders[1]["numoutstreams"] == 1
    assert archive.header.main_streams.unpackinfo.folders[0].solid
    assert archive.header.main_streams.unpackinfo.folders[0].bindpairs[0].incoder == 1
    assert archive.header.main_streams.unpackinfo.folders[0].bindpairs[0].outcoder == 0
    assert archive.header.main_streams.unpackinfo.folders[0].digestdefined is False
    assert archive.header.main_streams.unpackinfo.folders[0].crc is None
    expected = [True, False]
    for i, f in enumerate(archive.header.files_info.files):
        f["emptystream"] = expected[i]
    archive._fpclose()
    #
    with py7zr.SevenZipFile(target, "r") as archive:
        assert len(archive.header.files_info.files) == 2
        assert archive.header.main_streams.substreamsinfo.num_unpackstreams_folders == [1]
        assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numinstreams"] == 1
        assert archive.header.main_streams.unpackinfo.folders[0].coders[0]["numoutstreams"] == 1
        assert archive.header.main_streams.unpackinfo.folders[0].coders[1]["numinstreams"] == 1
        assert archive.header.main_streams.unpackinfo.folders[0].coders[1]["numoutstreams"] == 1
        assert archive.header.main_streams.unpackinfo.folders[0].bindpairs[0].incoder == 1
        assert archive.header.main_streams.unpackinfo.folders[0].bindpairs[0].outcoder == 0
        assert archive.header.main_streams.unpackinfo.folders[0].digestdefined is False
        assert archive.header.main_streams.unpackinfo.folders[0].crc is None
        archive.extractall(path=tmp_path / "tgt")
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.basic
def test_compress_deflate(tmp_path):
    my_filters = [{"id": py7zr.FILTER_DEFLATE}]
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w", filters=my_filters)
    archive.writeall(os.path.join(testdata_path, "src"), "src")
    archive.close()
    #
    with py7zr.SevenZipFile(target, "r") as archive:
        archive.extractall(path=tmp_path / "tgt")
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.basic
def test_compress_deflate_bcj(tmp_path):
    my_filters = [{"id": py7zr.FILTER_X86}, {"id": py7zr.FILTER_DEFLATE}]
    tmp_path.joinpath("src").mkdir()
    py7zr.unpack_7zarchive(os.path.join(testdata_path, "lzma2bcj.7z"), path=tmp_path.joinpath("src"))
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w", filters=my_filters)
    archive.writeall(tmp_path.joinpath("src"), "src")
    archive.close()
    #
    with py7zr.SevenZipFile(target, "r") as archive:
        archive.extractall(path=tmp_path / "tgt")
    libarchive_extract(target, tmp_path.joinpath("tgt2"))


@pytest.mark.basic
def test_compress_bz2_bcj(tmp_path):
    my_filters = [{"id": py7zr.FILTER_X86}, {"id": py7zr.FILTER_BZIP2}]
    tmp_path.joinpath("src").mkdir()
    py7zr.unpack_7zarchive(os.path.join(testdata_path, "lzma2bcj.7z"), path=tmp_path.joinpath("src"))
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w", filters=my_filters)
    archive.writeall(tmp_path.joinpath("src"), "src")
    archive.close()
    #
    with py7zr.SevenZipFile(target, "r") as archive:
        archive.extractall(path=tmp_path / "tgt")
    #
    libarchive_extract(target, tmp_path.joinpath("tgt2"))


@pytest.mark.basic
def test_compress_zstd(tmp_path):
    my_filters = [{"id": py7zr.FILTER_ZSTD}]
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w", filters=my_filters)
    archive.writeall(os.path.join(testdata_path, "src"), "src")
    archive.close()
    #
    with py7zr.SevenZipFile(target, "r") as archive:
        archive.extractall(path=tmp_path / "tgt")
    #
    libarchive_extract(target, tmp_path.joinpath("tgt2"))


@pytest.mark.basic
def test_compress_zstd_2(tmp_path):
    my_filters = [{"id": py7zr.FILTER_ZSTD}]
    tmp_path.joinpath("src").mkdir()
    py7zr.unpack_7zarchive(os.path.join(testdata_path, "lzma2bcj.7z"), path=tmp_path.joinpath("src"))
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w", filters=my_filters)
    archive.writeall(tmp_path.joinpath("src"), "src")
    archive.close()
    #
    with py7zr.SevenZipFile(target, "r") as archive:
        archive.extractall(path=tmp_path / "tgt")


@pytest.mark.basic
def test_compress_arm64(tmp_path):
    my_filters = [{"id": py7zr.FILTER_ARM}, {"id": py7zr.FILTER_LZMA2, "preset": 7}]
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w", filters=my_filters)
    archive.write(os.path.join(testdata_path, "lib"), "lib")
    archive.writeall(os.path.join(testdata_path, "lib", "aarch64-linux-gnu"), "lib/aarch64-linux-gnu")
    archive.close()
    #
    with py7zr.SevenZipFile(target, "r") as archive:
        archive.extractall(path=tmp_path / "tgt")
    #
    p7zip_test(tmp_path / "target.7z")


@pytest.mark.basic
def test_compress_ppc(tmp_path):
    my_filters = [{"id": py7zr.FILTER_POWERPC}, {"id": py7zr.FILTER_LZMA2, "preset": 7}]
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w", filters=my_filters)
    archive.write(os.path.join(testdata_path, "lib"), "lib")
    archive.writeall(
        os.path.join(testdata_path, "lib", "powerpc64le-linux-gnu"),
        "lib/powerpc64le-linux-gnu",
    )
    archive.close()
    #
    with py7zr.SevenZipFile(target, "r") as archive:
        archive.extractall(path=tmp_path / "tgt")
    #
    p7zip_test(tmp_path / "target.7z")


@pytest.mark.basic
def test_compress_ia64(tmp_path):
    my_filters = [{"id": py7zr.FILTER_IA64}, {"id": py7zr.FILTER_LZMA2, "preset": 7}]
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w", filters=my_filters)
    archive.write(os.path.join(testdata_path, "lib"), "lib")
    archive.writeall(
        os.path.join(testdata_path, "lib", "powerpc64le-linux-gnu"),
        "lib/powerpc64le-linux-gnu",
    )
    archive.close()
    #
    with py7zr.SevenZipFile(target, "r") as archive:
        archive.extractall(path=tmp_path / "tgt")
    #
    p7zip_test(tmp_path / "target.7z")


@pytest.mark.basic
def test_compress_sparc(tmp_path):
    my_filters = [{"id": py7zr.FILTER_SPARC}, {"id": py7zr.FILTER_LZMA2, "preset": 7}]
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w", filters=my_filters)
    archive.write(os.path.join(testdata_path, "lib"), "lib")
    archive.writeall(
        os.path.join(testdata_path, "lib", "powerpc64le-linux-gnu"),
        "lib/powerpc64le-linux-gnu",
    )
    archive.close()
    #
    with py7zr.SevenZipFile(target, "r") as archive:
        archive.extractall(path=tmp_path / "tgt")
    #
    p7zip_test(tmp_path / "target.7z")


@pytest.mark.basic
def test_compress_armt(tmp_path):
    my_filters = [
        {"id": py7zr.FILTER_ARMTHUMB},
        {"id": py7zr.FILTER_LZMA2, "preset": 7},
    ]
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w", filters=my_filters)
    archive.write(os.path.join(testdata_path, "lib"), "lib")
    archive.writeall(os.path.join(testdata_path, "lib", "aarch64-linux-gnu"), "lib/aarch64-linux-gnu")
    archive.close()
    #
    with py7zr.SevenZipFile(target, "r") as archive:
        archive.extractall(path=tmp_path / "tgt")
    #
    p7zip_test(tmp_path / "target.7z")


@pytest.mark.basic
def test_compress_small_files(tmp_path):
    tmp_path.joinpath("t").mkdir()
    with tmp_path.joinpath("t/a").open("w") as f:
        f.write("1")
    with tmp_path.joinpath("t/b").open("w") as f:
        f.write("2")
    with py7zr.SevenZipFile(tmp_path.joinpath("target.7z"), "w") as archive:
        archive.writeall(tmp_path.joinpath("t"), "t")
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.files
def test_compress_append(tmp_path):
    target = tmp_path.joinpath("target.7z")
    shutil.copy(os.path.join(testdata_path, "test_1.7z"), target)
    archive = py7zr.SevenZipFile(target, mode="a")
    archive.encoded_header_mode = False
    archive.write(os.path.join(testdata_path, "test1.txt"), "test1.txt")
    archive._write_flush()
    archive._fpclose()
    #
    with py7zr.SevenZipFile(target, "r") as archive:
        archive.extractall(path=tmp_path / "tgt")
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.files
def test_compress_append_2(tmp_path):
    target = tmp_path.joinpath("target.7z")
    shutil.copy(os.path.join(testdata_path, "lzma2bcj.7z"), target)
    with py7zr.SevenZipFile(target, mode="a") as archive:
        archive.write(os.path.join(testdata_path, "test1.txt"), "test1.txt")
    #
    with py7zr.SevenZipFile(target, "r") as archive:
        archive.extractall(path=tmp_path / "tgt")
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.files
def test_append_files_2(tmp_path):
    tmp_path.joinpath("src").mkdir()
    tmp_path.joinpath("tgt").mkdir()
    py7zr.unpack_7zarchive(os.path.join(testdata_path, "test_2.7z"), path=tmp_path.joinpath("src"))
    target = tmp_path.joinpath("target.7z")
    shutil.copy(os.path.join(testdata_path, "test_1.7z"), target)
    os.chdir(str(tmp_path.joinpath("src")))
    with py7zr.SevenZipFile(target, "a") as archive:
        archive.writeall(".")
    #
    with py7zr.SevenZipFile(target, "r") as archive:
        archive.test()
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.files
def test_append_empty_files(tmp_path):
    tmp_path.joinpath("src").mkdir()
    tmp_path.joinpath("tgt").mkdir()
    with tmp_path.joinpath("src").joinpath("1.txt").open(mode="w") as _:
        pass
    with tmp_path.joinpath("src").joinpath("2.txt").open(mode="w") as _:
        pass
    target = tmp_path.joinpath("target.7z")
    os.chdir(str(tmp_path.joinpath("src")))
    with py7zr.SevenZipFile(target, "w") as archive:
        archive.write("1.txt")
    with py7zr.SevenZipFile(target, "a") as archive:
        archive.write("2.txt")
    #
    with py7zr.SevenZipFile(target, "r") as archive:
        archive.test()
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.files
def test_archive_emptyfile_1(tmp_path):
    tmp_path.joinpath("src").mkdir()
    with tmp_path.joinpath("src", "x").open(mode="wb") as f:
        f.write(b"")
    archive = py7zr.SevenZipFile(tmp_path.joinpath("target.7z"), "w")
    archive.write(tmp_path.joinpath("src", "x"), "y")
    archive.close()
    #
    with py7zr.SevenZipFile(tmp_path.joinpath("target.7z"), "r") as arc:
        arc.extractall(path=tmp_path / "tgt")
    #
    assert tmp_path.joinpath("tgt", "y").is_file()
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.basic
def test_compress_null_archive(tmp_path):
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w")
    assert len(archive.files) == 0
    archive.close()
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))
    #
    with py7zr.SevenZipFile(target, "r") as arc:
        arc.extractall(path=tmp_path / "tgt")


@pytest.mark.basic
def test_compress_append_archive(tmp_path):
    target = tmp_path.joinpath("target.7z")
    with py7zr.SevenZipFile(target, "w"):
        pass
    archive = py7zr.SevenZipFile(target, "a")
    archive.writeall(os.path.join(testdata_path, "test1.txt"), "test1.txt")
    assert len(archive.files) == 1
    archive.close()
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))
    #
    with py7zr.SevenZipFile(target, "r") as arc:
        arc.extractall(path=tmp_path / "tgt")


@pytest.mark.basic
def test_compress_append_writestr_archive(tmp_path):
    target = tmp_path.joinpath("target.7z")
    with py7zr.SevenZipFile(target, "w"):
        pass
    archive = py7zr.SevenZipFile(target, "a")
    archive.set_encoded_header_mode(False)
    archive.writestr("Test", arcname="Test/Test.txt")
    assert len(archive.files.files_list) == 1
    archive.close()
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))
    #
    with py7zr.SevenZipFile(target, "r") as arc:
        arc.extractall(path=tmp_path / "tgt")


@pytest.mark.basic
def test_compress_simple_file_0(tmp_path):
    with tmp_path.joinpath("target.7z").open(mode="wb") as target:
        with py7zr.SevenZipFile(target, "w") as archive:
            archive.writeall(os.path.join(testdata_path, "src"), "src")


@pytest.mark.basic
def test_compress_append_archive_w_zerofile(tmp_path):
    tmp_path.joinpath("src").mkdir()
    with tmp_path.joinpath("src", "f").open(mode="w") as f:
        f.write("")
    target = tmp_path.joinpath("target.7z")
    with py7zr.SevenZipFile(target, "w") as archive:
        archive.write(os.path.join(testdata_path, "test1.txt"), "test1.txt")
        archive.write(tmp_path.joinpath("src", "f"), "f")
    with py7zr.SevenZipFile(target, "a") as archive:
        archive.writestr("Test", arcname="Test/Test.txt")
        assert len(archive.files.files_list) == 3
    archive = py7zr.SevenZipFile(target, "a")
    archive.set_encoded_header_mode(False)
    assert len(archive.files.files_list) == 3
    archive.close()
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))
    #
    with py7zr.SevenZipFile(target, "r") as arc:
        arc.extractall(path=tmp_path / "tgt")


@pytest.mark.basic
@pytest.mark.parametrize("kind", ["path", "file", "bytesio"])
def test_append_read_error_keeps_archive(tmp_path, monkeypatch, kind):
    class BrokenInput(io.BytesIO):
        def read(self, size=-1):
            raise OSError(errno.EIO, "input failed")

    def no_free_descriptor(fd):
        raise OSError(errno.EMFILE, "Too many open files")

    # The input can also fail because the process has no file descriptor left.
    monkeypatch.setattr(os, "dup", no_free_descriptor)

    target = tmp_path / "target.7z"
    with py7zr.SevenZipFile(target, "w") as archive:
        archive.writestr(b"old data", "old.txt")
    before = target.read_bytes()

    def append(file):
        with pytest.raises(OSError, match="input failed"):
            with py7zr.SevenZipFile(file, "a", filters=[{"id": py7zr.FILTER_COPY}]) as archive:
                archive.writestr(bytes(1000000), "new.bin")
                archive.writef(BrokenInput(b"data"), "broken.txt")

    if kind == "path":
        append(target)
    elif kind == "file":
        with target.open("r+b") as fp:
            append(fp)
    else:
        bio = io.BytesIO(before)
        append(bio)
        target.write_bytes(bio.getvalue())
    assert target.read_bytes() == before


@pytest.mark.basic
@pytest.mark.parametrize(
    "size, free, explicit_close",
    [
        (1000000, 0, False),
        (1000000, 500000, False),
        (10, 0, False),  # the data fits in the file buffer, so the error comes when the archive is closed
        (10, 10, False),
        (10, 0, True),
    ],
)
def test_append_disk_full_keeps_archive(tmp_path, monkeypatch, size, free, explicit_close):
    target = tmp_path / "target.7z"
    with py7zr.SevenZipFile(target, "w") as archive:
        archive.writestr(b"old data", "old.txt")
    before = target.read_bytes()

    class FullDisk(io.FileIO):
        """Write what fits and fail after that, as a full disk does."""

        def write(self, data):
            room = len(before) + free - self.tell()
            if room <= 0:
                raise OSError(errno.ENOSPC, "No space left on device")
            return super().write(bytes(data)[:room])

    def open_on_full_disk(file, mode):
        if file == str(target):
            return io.BufferedRandom(FullDisk(file, "r+"))
        return open(file, mode)

    monkeypatch.setattr(py7zr.py7zr, "open", open_on_full_disk, raising=False)
    with pytest.raises(OSError) as caught:
        with py7zr.SevenZipFile(target, "a", filters=[{"id": py7zr.FILTER_COPY}]) as archive:
            archive.writestr(bytes(size), "new.bin")
            if explicit_close:
                archive.close()
    assert caught.value.errno == errno.ENOSPC
    assert target.read_bytes() == before


@pytest.mark.basic
def test_append_failed_restore_keeps_original_error(tmp_path, monkeypatch):
    def fail_with(code):
        def fail():
            raise OSError(code, os.strerror(code))

        return fail

    target = tmp_path / "target.7z"
    with py7zr.SevenZipFile(target, "w") as archive:
        archive.writestr(b"old data", "old.txt")

    archive = py7zr.SevenZipFile(target, "a")
    archive.writestr(b"new data", "new.txt")
    monkeypatch.setattr(archive, "_write_flush", fail_with(errno.ENOSPC))
    monkeypatch.setattr(archive, "_undo_append", fail_with(errno.EIO))
    with pytest.raises(OSError) as caught:
        archive.close()
    assert caught.value.errno == errno.ENOSPC


@pytest.mark.files
def test_compress_absolute_arcname(tmp_path):
    tmp_path.joinpath("src").mkdir()
    tmp_path.joinpath("tgt").mkdir()
    py7zr.unpack_7zarchive(os.path.join(testdata_path, "test_2.7z"), path=tmp_path.joinpath("src"))
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w")
    archive.set_encoded_header_mode(False)
    archive.writeall(str(tmp_path.joinpath("src")), "/foo")
    archive.close()
    reader = py7zr.SevenZipFile(target, "r")
    reader.extractall(path=tmp_path.joinpath("tgt"))
    reader.close()
    dc = filecmp.dircmp(tmp_path.joinpath("src"), tmp_path.joinpath("tgt").joinpath("foo"))
    assert dc.diff_files == []
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.files
def test_compress_win32_absolute_arcname(tmp_path):
    tmp_path.joinpath("src").mkdir()
    tmp_path.joinpath("tgt").mkdir()
    py7zr.unpack_7zarchive(os.path.join(testdata_path, "test_2.7z"), path=tmp_path.joinpath("src"))
    target = tmp_path.joinpath("target.7z")
    archive = py7zr.SevenZipFile(target, "w")
    archive.set_encoded_header_mode(False)
    archive.writeall(str(tmp_path.joinpath("src")), "C:/foo")
    archive.close()
    reader = py7zr.SevenZipFile(target, "r")
    reader.extractall(path=tmp_path.joinpath("tgt"))
    reader.close()
    dc = filecmp.dircmp(tmp_path.joinpath("src"), tmp_path.joinpath("tgt").joinpath("foo"))
    assert dc.diff_files == []
    #
    p7zip_test(tmp_path / "target.7z")
    libarchive_extract(tmp_path / "target.7z", tmp_path.joinpath("tgt2"))


@pytest.mark.files
def test_empty_stream(tmp_path):
    archive = py7zr.SevenZipFile(file=tmp_path / "test.7z", mode="w")
    archive.writestr(data="", arcname="empty.txt")
    assert len(archive.files.files_list) == 1
    assert archive.header.files_info.files[0]["uncompressed"] == 0
    archive.close()
    p7zip_test(tmp_path / "test.7z")
