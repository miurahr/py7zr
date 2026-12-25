import pytest

import py7zr
from py7zr.exceptions import DecompressionBombError

DATA_SIZE = 1000
LIMIT = 500


@pytest.fixture
def archive(tmp_path):
    target = tmp_path / "data.7z"
    with py7zr.SevenZipFile(target, "w") as z:
        z.writestr(b"\0" * DATA_SIZE, "a.bin")
        z.writestr(b"\0" * DATA_SIZE, "b.bin")
    return target


def test_extractall_honours_max_extract_size(archive, tmp_path):
    with py7zr.SevenZipFile(archive, "r", max_extract_size=LIMIT) as z:
        with pytest.raises(DecompressionBombError):
            z.extractall(path=tmp_path / "out")


def test_testzip_honours_max_extract_size(archive):
    with py7zr.SevenZipFile(archive, "r", max_extract_size=LIMIT) as z:
        with pytest.raises(DecompressionBombError):
            z.testzip()


def test_testzip_after_reset_honours_max_extract_size(archive):
    with py7zr.SevenZipFile(archive, "r", max_extract_size=LIMIT) as z:
        z.reset()
        with pytest.raises(DecompressionBombError):
            z.testzip()


def test_testzip_within_limit(archive):
    with py7zr.SevenZipFile(archive, "r", max_extract_size=DATA_SIZE * 2) as z:
        assert z.testzip() is None
