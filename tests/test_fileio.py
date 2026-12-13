from __future__ import annotations

import os
import pathlib
import platform
import socket
import stat
import sys
from collections.abc import AsyncIterable

import pytest
from _pytest.fixtures import FixtureRequest
from _pytest.tmpdir import TempPathFactory

from anyio import (
    AsyncFile,
    CancelScope,
    CapacityLimiter,
    Path,
    open_file,
    wrap_file,
)


@pytest.fixture(params=[False, True])
async def limiter(request: FixtureRequest) -> CapacityLimiter | None:
    return CapacityLimiter(10) if request.param else None


class TestAsyncFile:
    @pytest.fixture(scope="class")
    @classmethod
    def testdata(cls) -> bytes:
        return b"".join(bytes([i] * 1000) for i in range(10))

    @pytest.fixture
    def testdatafile(
        self, tmp_path_factory: TempPathFactory, testdata: bytes
    ) -> pathlib.Path:
        file = tmp_path_factory.mktemp("file").joinpath("testdata")
        file.write_bytes(testdata)
        return file

    async def test_open_close(
        self, testdatafile: pathlib.Path, limiter: CapacityLimiter | None
    ) -> None:
        f = await open_file(testdatafile, limiter=limiter)
        assert f.limiter is limiter
        await f.aclose()

    async def test_read(self, testdatafile: pathlib.Path, testdata: bytes) -> None:
        async with await open_file(testdatafile, "rb") as f:
            data = await f.read()

        assert f.closed
        assert data == testdata

    async def test_readline_size(self, tmp_path: pathlib.Path) -> None:
        testpath = tmp_path.joinpath("testfile")
        testpath.write_bytes(b"alpha line\nbeta line\n")
        async with await open_file(testpath, "rb") as f:
            assert await f.readline(3) == b"alp"
            assert await f.readline() == b"ha line\n"

    async def test_readlines_hint(self, tmp_path: pathlib.Path) -> None:
        testpath = tmp_path.joinpath("testfile")
        testpath.write_bytes(b"alpha line\nbeta line\ngamma line\n")
        async with await open_file(testpath, "rb") as f:
            assert await f.readlines(6) == [b"alpha line\n"]
            assert await f.readlines() == [b"beta line\n", b"gamma line\n"]

    async def test_readinto(self, testdatafile: pathlib.Path, testdata: bytes) -> None:
        buffer = bytearray(100)
        async with await open_file(testdatafile, "rb") as f:
            assert await f.readinto(buffer) == 100
            assert bytes(buffer) == testdata[:100]

    async def test_readinto1(self, testdatafile: pathlib.Path, testdata: bytes) -> None:
        buffer = bytearray(100)
        async with await open_file(testdatafile, "rb") as f:
            assert await f.readinto1(buffer) == 100
            assert bytes(buffer) == testdata[:100]

    async def test_write(self, testdatafile: pathlib.Path, testdata: bytes) -> None:
        async with await open_file(testdatafile, "ab") as f:
            await f.write(b"f" * 1000)

        assert testdatafile.stat().st_size == len(testdata) + 1000

    async def test_async_iteration(self, tmp_path: pathlib.Path) -> None:
        lines = ["blah blah\n", "foo foo\n", "bar bar"]
        testpath = tmp_path.joinpath("testfile")
        testpath.write_text("".join(lines), "ascii")
        async with await open_file(str(testpath)) as f:
            lines_i = iter(lines)
            async for line in f:
                assert line == next(lines_i)

    async def test_wrap_file(
        self, tmp_path: pathlib.Path, limiter: CapacityLimiter | None
    ) -> None:
        path = tmp_path / "testdata"
        with path.open("w") as fp:
            wrapped = wrap_file(fp, limiter=limiter)
            assert wrapped.limiter is limiter
            await wrapped.write("dummydata")

        assert path.read_text() == "dummydata"

    async def test_shielded_aclose(self, tmp_path: pathlib.Path) -> None:
        async with await open_file(tmp_path / "foo", "wb") as f:
            with CancelScope() as scope:
                scope.cancel()
                await f.aclose()

            assert f.closed


class TestPath:
    @pytest.fixture
    async def populated_tmpdir(
        self, tmp_path: pathlib.Path, limiter: CapacityLimiter | None
    ) -> Path:
        path = Path(tmp_path, limiter=limiter)

        await (path / "testfile").touch()
        await (path / "testfile2").touch()

        subdir = path / "subdir"
        sibdir = path / "sibdir"

        for subpath in (subdir, sibdir):
            await subpath.mkdir()
            await (subpath / "dummyfile1.txt").touch()
            await (subpath / "dummyfile2.txt").touch()

        await (subdir / "symlink").symlink_to(sibdir)

        return path

    async def test_properties(self) -> None:
        """
        Ensure that all public properties and methods are available on the async Path
        class.

        """
        path = pathlib.Path("/test/path/another/part")
        stdlib_properties = {
            p for p in dir(path) if p.startswith("__") or not p.startswith("_")
        }
        stdlib_properties.discard("link_to")
        stdlib_properties.discard("__class_getitem__")
        stdlib_properties.discard("__enter__")
        stdlib_properties.discard("__exit__")
        stdlib_properties.discard("__firstlineno__")
        stdlib_properties.discard("__open_rb__")
        stdlib_properties.discard("__open_wb__")

        async_path = Path(path)
        anyio_properties = {
            p for p in dir(async_path) if p.startswith("__") or not p.startswith("_")
        }

        missing = stdlib_properties - anyio_properties
        assert not missing

    def test_repr(self) -> None:
        assert repr(Path("/foo")) == "Path('/foo')"

    def test_bytes(self) -> None:
        assert bytes(Path("/foo-åäö")) == os.fsencode(f"{os.path.sep}foo-åäö")

    def test_hash(self) -> None:
        assert hash(Path("/foo")) == hash(pathlib.Path("/foo"))

    def test_comparison(self) -> None:
        path1 = Path("/foo1")
        path2 = Path("/foo2")
        assert path1 < path2
        assert path1 <= path2
        assert path2 > path1
        assert path2 >= path1

    async def test_truediv(self, limiter: CapacityLimiter | None) -> None:
        result = Path("/foo", limiter=limiter) / "bar"
        assert isinstance(result, Path)
        assert result.limiter is limiter
        assert result == pathlib.Path("/foo/bar")

    async def test_truediv_preserve_subclass(
        self, limiter: CapacityLimiter | None
    ) -> None:
        """
        Test for #1130:
        Ensure that __truediv__ preserves the subclass type when called on a Path subclass.
        """

        class SomeClass(Path):
            pass

        result = SomeClass("/foo", limiter=limiter) / "bar"
        assert isinstance(result, SomeClass)
        assert result.limiter is limiter
        assert result == pathlib.Path("/foo/bar")

    async def test_rtruediv(self, limiter: CapacityLimiter | None) -> None:
        result = "/foo" / Path("bar", limiter=limiter)
        assert isinstance(result, Path)
        assert result.limiter is limiter
        assert result == pathlib.Path("/foo/bar")

    async def test_rtruediv_preserve_subclass(
        self, limiter: CapacityLimiter | None
    ) -> None:
        """
        Test for #1130:
        Ensure that __rtruediv__ preserves the subclass type when called on a Path subclass.
        """

        class SomeClass(Path):
            pass

        result = "/foo" / SomeClass("bar", limiter=limiter)
        assert isinstance(result, SomeClass)
        assert result.limiter is limiter
        assert result == pathlib.Path("/foo/bar")

    def test_parts_property(self) -> None:
        assert Path("/abc/xyz/foo.txt").parts == (os.path.sep, "abc", "xyz", "foo.txt")

    @pytest.mark.skipif(
        platform.system() != "Windows", reason="Drive only makes sense on Windows"
    )
    def test_drive_property(self) -> None:
        assert Path("c:\\abc\\xyz").drive == "c:"

    def test_root_property(self) -> None:
        assert Path("/abc/xyz/foo.txt").root == os.path.sep

    def test_anchor_property(self) -> None:
        assert Path("/abc/xyz/foo.txt.zip").anchor == os.path.sep

    async def test_parents_property(self, limiter: CapacityLimiter | None) -> None:
        parents = Path("/abc/xyz/foo.txt", limiter=limiter).parents
        assert len(parents) == 3
        assert all(isinstance(parent, Path) for parent in parents)
        assert all(parent.limiter is limiter for parent in parents)
        assert str(parents[0]) == f"{os.path.sep}abc{os.path.sep}xyz"
        assert str(parents[1]) == f"{os.path.sep}abc"
        assert str(parents[2]) == os.path.sep

    async def test_parent_property(self, limiter: CapacityLimiter | None) -> None:
        parent = Path("/abc/xyz/foo.txt", limiter=limiter).parent
        assert isinstance(parent, Path)
        assert parent.limiter is limiter
        assert str(parent) == f"{os.path.sep}abc{os.path.sep}xyz"

    def test_name_property(self) -> None:
        assert Path("/abc/xyz/foo.txt.zip").name == "foo.txt.zip"

    def test_suffix_property(self) -> None:
        assert Path("/abc/xyz/foo.txt.zip").suffix == ".zip"

    def test_suffixes_property(self) -> None:
        assert Path("/abc/xyz/foo.tar.gz").suffixes == [".tar", ".gz"]

    def test_stem_property(self) -> None:
        assert Path("/abc/xyz/foo.txt.zip").stem == "foo.txt"

    async def test_absolute(self, limiter: CapacityLimiter | None) -> None:
        result = await Path("../foo/bar", limiter=limiter).absolute()
        assert isinstance(result, Path)
        assert result.limiter is limiter
        assert result == pathlib.Path.cwd() / "../foo/bar"

    @pytest.mark.skipif(
        platform.system() != "Windows", reason="Only makes sense on Windows"
    )
    def test_as_posix(self) -> None:
        assert Path("c:\\foo\\bar").as_posix() == "c:/foo/bar"

    def test_as_uri(self) -> None:
        if platform.system() == "Windows":
            assert Path("c:\\foo\\bar").as_uri() == "file:///c:/foo/bar"
        else:
            assert Path("/foo/bar").as_uri() == "file:///foo/bar"

    @pytest.mark.skipif(
        sys.version_info < (3, 13),
        reason="Path.from_uri() is only available on Python 3.13+",
    )
    async def test_from_uri(self, limiter: CapacityLimiter | None) -> None:
        if platform.system() == "Windows":
            uri = "file:///C:/foo/bar"
        else:
            uri = "file:///foo/bar"

        path = Path.from_uri(uri, limiter=limiter)
        assert path.limiter is limiter
        assert isinstance(path, Path)
        assert path.as_uri() == uri

    async def test_cwd(self) -> None:
        result = await Path.cwd()
        assert isinstance(result, Path)
        assert result == pathlib.Path.cwd()

    async def test_exists(self, tmp_path: pathlib.Path) -> None:
        assert not await Path("~/btelkbee").exists()
        assert await Path(tmp_path).exists()

    async def test_expanduser(self, limiter: CapacityLimiter | None) -> None:
        result = await Path("~/btelkbee", limiter=limiter).expanduser()
        assert isinstance(result, Path)
        assert result.limiter is limiter
        assert str(result) == os.path.expanduser(f"~{os.path.sep}btelkbee")

    async def test_home(self, limiter: CapacityLimiter | None) -> None:
        result = await Path.home(limiter=limiter)
        assert isinstance(result, Path)
        assert result.limiter is limiter
        assert result == pathlib.Path.home()

    @pytest.mark.parametrize(
        "arg, result",
        [
            ("c:/xyz" if platform.system() == "Windows" else "/xyz", True),
            ("../xyz", False),
        ],
    )
    def test_is_absolute(self, arg: str, result: bool) -> None:
        assert Path(arg).is_absolute() == result

    @pytest.mark.skipif(
        platform.system() == "Windows",
        reason="Block devices are not available on Windows",
    )
    async def test_is_block_device(self) -> None:
        assert not await Path("/btelkbee").is_block_device()
        with os.scandir("/dev") as iterator:
            for entry in iterator:
                if stat.S_ISBLK(entry.stat(follow_symlinks=False).st_mode):
                    assert await Path(entry.path).is_block_device()
                    break
            else:
                pytest.skip("Could not find a suitable block device")

    @pytest.mark.skipif(
        platform.system() == "Windows",
        reason="Character devices are not available on Windows",
    )
    async def test_is_char_device(self) -> None:
        assert not await Path("/btelkbee").is_char_device()
        assert await Path("/dev/random").is_char_device()

    async def test_is_dir(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "somedir"
        assert not await Path(path).is_dir()
        path.mkdir()
        assert await Path(path).is_dir()

    @pytest.mark.skipif(
        platform.system() == "Windows", reason="mkfifo() is not available on Windows"
    )
    async def test_is_fifo(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "somefifo"
        assert not await Path(path).is_fifo()
        os.mkfifo(path)
        assert await Path(path).is_fifo()

    async def test_is_file(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "somefile"
        assert not await Path(path).is_file()
        path.touch()
        assert await Path(path).is_file()

    @pytest.mark.skipif(
        sys.version_info < (3, 12),
        reason="Path.exists(follow_symlinks=...) is only available on Python 3.12+",
    )
    async def test_exists_follow_symlinks(self, tmp_path: pathlib.Path) -> None:
        link = tmp_path / "link"
        link.symlink_to(tmp_path / "missing")
        assert await Path(link).exists(follow_symlinks=False)
        assert not await Path(link).exists(follow_symlinks=True)

    @pytest.mark.skipif(
        sys.version_info < (3, 13),
        reason="Path.is_file(follow_symlinks=...) is only available on Python 3.13+",
    )
    async def test_is_file_follow_symlinks(self, tmp_path: pathlib.Path) -> None:
        target = tmp_path / "target"
        target.touch()
        link = tmp_path / "link"
        link.symlink_to(target)
        assert await Path(link).is_file(follow_symlinks=True)
        assert not await Path(link).is_file(follow_symlinks=False)

    @pytest.mark.skipif(
        sys.version_info < (3, 13),
        reason="Path.is_dir(follow_symlinks=...) is only available on Python 3.13+",
    )
    async def test_is_dir_follow_symlinks(self, tmp_path: pathlib.Path) -> None:
        target = tmp_path / "target"
        target.mkdir()
        link = tmp_path / "link"
        link.symlink_to(target, target_is_directory=True)
        assert await Path(link).is_dir(follow_symlinks=True)
        assert not await Path(link).is_dir(follow_symlinks=False)

    @pytest.mark.skipif(
        sys.version_info < (3, 13),
        reason="Path.read_text(newline=...) is only available on Python 3.13+",
    )
    async def test_read_text_newline(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "textfile"
        path.write_bytes(b"a\r\nb")
        assert await Path(path).read_text(newline="") == "a\r\nb"
        assert await Path(path).read_text() == "a\nb"

    @pytest.mark.skipif(
        sys.version_info < (3, 12),
        reason="Path.is_junction() is only available on Python 3.12+",
    )
    async def test_is_junction(self, tmp_path: pathlib.Path) -> None:
        assert not await Path(tmp_path).is_junction()

    async def test_is_mount(self) -> None:
        assert not await Path("/gfobj4ewiotj").is_mount()
        assert await Path("/").is_mount()

    @pytest.mark.skipif(
        sys.version_info >= (3, 15),
        reason="is_reserved() was removed in Python 3.15",
    )
    @pytest.mark.filterwarnings("ignore::DeprecationWarning")
    def test_is_reserved(self) -> None:
        expected_result = platform.system() == "Windows"
        assert Path("nul").is_reserved() == expected_result

    @pytest.mark.skipif(
        platform.system() == "Windows",
        reason="UNIX sockets are not available on Windows",
    )
    async def test_is_socket(self, tmp_path_factory: TempPathFactory) -> None:
        path = tmp_path_factory.mktemp("unix").joinpath("socket")
        assert not await Path(path).is_socket()
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(path))
            assert await Path(path).is_socket()

    @pytest.mark.skipif(
        platform.system() == "Windows",
        reason="symbolic links are not supported on Windows",
    )
    async def test_is_symlink(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "testfile"
        assert not await Path(path).is_symlink()
        path.symlink_to("/foo")
        assert await Path(path).is_symlink()

    @pytest.mark.parametrize("arg, result", [("/xyz/abc", True), ("/xyz/baz", False)])
    def test_is_relative_to(self, arg: str, result: bool) -> None:
        assert Path("/xyz/abc/foo").is_relative_to(arg) == result

    @pytest.mark.skipif(
        sys.version_info < (3, 14),
        reason="Path.copy() is only available on Python 3.14+",
    )
    async def test_copy(
        self, tmp_path: pathlib.Path, limiter: CapacityLimiter | None
    ) -> None:
        source_path = Path(tmp_path, limiter=limiter) / "source"
        destination_path = Path(tmp_path) / "destination"
        await source_path.write_text("hello")
        result = await source_path.copy(destination_path)
        assert result.limiter is limiter
        assert await result.read_text() == "hello"

    @pytest.mark.skipif(
        sys.version_info < (3, 14),
        reason="Path.copy() is only available on Python 3.14+",
    )
    async def test_copy_into(
        self, tmp_path: pathlib.Path, limiter: CapacityLimiter | None
    ) -> None:
        source_path = Path(tmp_path, limiter=limiter) / "source"
        destination_path = Path(tmp_path) / "destination"
        await destination_path.mkdir()
        await source_path.write_text("hello")
        result = await source_path.copy_into(destination_path)
        assert result.limiter is limiter
        assert await result.read_text() == "hello"

    @pytest.mark.skipif(
        sys.version_info < (3, 14),
        reason="Path.copy() is only available on Python 3.14+",
    )
    async def test_move(
        self, tmp_path: pathlib.Path, limiter: CapacityLimiter | None
    ) -> None:
        source_path = Path(tmp_path, limiter=limiter) / "source"
        destination_path = Path(tmp_path) / "destination"
        await source_path.write_text("hello")
        result = await source_path.move(destination_path)
        assert result.limiter is limiter
        assert await result.read_text() == "hello"
        assert not await source_path.exists()

    @pytest.mark.skipif(
        sys.version_info < (3, 14),
        reason="Path.copy() is only available on Python 3.14+",
    )
    async def test_move_into(
        self, tmp_path: pathlib.Path, limiter: CapacityLimiter | None
    ) -> None:
        source_path = Path(tmp_path, limiter=limiter) / "source"
        destination_path = Path(tmp_path) / "destination"
        await destination_path.mkdir()
        await source_path.write_text("hello")
        result = await source_path.move_into(destination_path)
        assert result.limiter is limiter
        assert await result.read_text() == "hello"
        assert not await source_path.exists()

    async def test_glob(
        self, populated_tmpdir: Path, limiter: CapacityLimiter | None
    ) -> None:
        all_paths = []
        async for path in populated_tmpdir.glob("**/*.txt"):
            assert isinstance(path, Path)
            assert path.limiter is limiter
            all_paths.append(path.relative_to(populated_tmpdir))

        all_paths.sort()
        assert all_paths == [
            Path("sibdir") / "dummyfile1.txt",
            Path("sibdir") / "dummyfile2.txt",
            Path("subdir") / "dummyfile1.txt",
            Path("subdir") / "dummyfile2.txt",
        ]

    async def _relpath_list(
        self, real_path: Path, path: AsyncIterable[Path]
    ) -> list[Path]:
        return [path.relative_to(real_path) async for path in path]

    @pytest.mark.skipif(
        sys.version_info < (3, 12),
        reason="Path.glob() case_sensitive parameter is only available on Python 3.12+",
    )
    async def test_glob_case_sensitive(self, populated_tmpdir: Path) -> None:
        # glob added case_sensitive parameter in 3.12
        match_glob = "**/DUMMY*.txt"
        # expect no paths with case-sensitive matching
        sensitive_paths = [
            path.relative_to(populated_tmpdir)
            async for path in populated_tmpdir.glob(match_glob, case_sensitive=True)
        ]
        assert len(sensitive_paths) == 0

        insensitive_paths = [
            path.relative_to(populated_tmpdir)
            async for path in populated_tmpdir.glob(match_glob, case_sensitive=False)
        ]

        expected_paths = [
            Path("sibdir") / "dummyfile1.txt",
            Path("sibdir") / "dummyfile2.txt",
            Path("subdir") / "dummyfile1.txt",
            Path("subdir") / "dummyfile2.txt",
        ]
        assert sorted(insensitive_paths) == sorted(expected_paths)

    @pytest.mark.skipif(
        sys.version_info < (3, 13),
        reason="Path.glob() recurse_symlinks parameter is only available on Python 3.13+",
    )
    async def test_glob_recurse_symlinks(self, populated_tmpdir: Path) -> None:
        found_paths = [
            path.relative_to(populated_tmpdir)
            async for path in populated_tmpdir.glob("**/*.txt", recurse_symlinks=True)  # type: ignore[call-arg]
        ]

        expected_paths = [
            Path("sibdir") / "dummyfile1.txt",
            Path("sibdir") / "dummyfile2.txt",
            Path("subdir") / "dummyfile1.txt",
            Path("subdir") / "dummyfile2.txt",
            Path("subdir") / "symlink" / "dummyfile1.txt",
            Path("subdir") / "symlink" / "dummyfile2.txt",
        ]
        assert sorted(found_paths) == sorted(expected_paths)

    async def test_rglob(
        self, populated_tmpdir: Path, limiter: CapacityLimiter | None
    ) -> None:
        all_paths = []
        async for path in populated_tmpdir.rglob("*.txt"):
            assert isinstance(path, Path)
            assert path.limiter is limiter
            all_paths.append(path.relative_to(populated_tmpdir))

        all_paths.sort()
        assert all_paths == [
            Path("sibdir") / "dummyfile1.txt",
            Path("sibdir") / "dummyfile2.txt",
            Path("subdir") / "dummyfile1.txt",
            Path("subdir") / "dummyfile2.txt",
        ]

    @pytest.mark.skipif(
        sys.version_info < (3, 12),
        reason="Path.rglob() case_sensitive parameter is only available on Python 3.12+",
    )
    async def test_rglob_case_sensitive(self, populated_tmpdir: Path) -> None:
        # glob added case_sensitive parameter in 3.12
        match_glob_uppercase = "*.TXT"

        # expect no paths with case-sensitive matching
        sensitive_paths = [
            path.relative_to(populated_tmpdir)
            async for path in populated_tmpdir.rglob(
                match_glob_uppercase, case_sensitive=True
            )
        ]
        assert len(sensitive_paths) == 0

        insensitive_paths = [
            path.relative_to(populated_tmpdir)
            async for path in populated_tmpdir.rglob(
                match_glob_uppercase, case_sensitive=False
            )
        ]

        expected_paths = [
            Path("sibdir") / "dummyfile1.txt",
            Path("sibdir") / "dummyfile2.txt",
            Path("subdir") / "dummyfile1.txt",
            Path("subdir") / "dummyfile2.txt",
        ]
        assert sorted(insensitive_paths) == sorted(expected_paths)

    @pytest.mark.skipif(
        sys.version_info < (3, 13),
        reason="Path.rglob() recurse_symlinks parameter is only available on Python 3.13+",
    )
    async def test_rglob_recurse_symlinks(self, populated_tmpdir: Path) -> None:
        found_paths = [
            path.relative_to(populated_tmpdir)
            async for path in populated_tmpdir.rglob("**/*.txt", recurse_symlinks=True)  # type: ignore[call-arg]
        ]

        expected_paths = [
            Path("sibdir") / "dummyfile1.txt",
            Path("sibdir") / "dummyfile2.txt",
            Path("subdir") / "dummyfile1.txt",
            Path("subdir") / "dummyfile2.txt",
            Path("subdir") / "symlink" / "dummyfile1.txt",
            Path("subdir") / "symlink" / "dummyfile2.txt",
        ]
        assert sorted(found_paths) == sorted(expected_paths)

    async def test_iterdir(
        self, populated_tmpdir: Path, limiter: CapacityLimiter | None
    ) -> None:
        all_paths = []
        async for path in populated_tmpdir.iterdir():
            assert isinstance(path, Path)
            assert path.limiter is limiter
            all_paths.append(path.name)

        all_paths.sort()
        assert all_paths == ["sibdir", "subdir", "testfile", "testfile2"]

    async def test_joinpath(self, limiter: CapacityLimiter | None) -> None:
        path = Path("/foo", limiter=limiter).joinpath("bar")
        assert path == Path("/foo/bar")
        assert path.limiter is limiter

    @pytest.mark.skipif(
        sys.version_info < (3, 13),
        reason="Path.full_match() is only available on Python 3.13+",
    )
    def test_fullmatch(self) -> None:
        assert Path("/foo/bar").full_match("/foo/*")
        assert not Path("/foo/bar").full_match("/baz/*")

    def test_match(self) -> None:
        assert Path("/foo/bar").match("/foo/*")
        assert not Path("/foo/bar").match("/baz/*")

    @pytest.mark.skipif(
        sys.version_info < (3, 12),
        reason="Path.match() case_sensitive parameter is only available on Python 3.12+",
    )
    def test_match_case_sensitive(self) -> None:
        assert Path("foo/bar.py").match("FOO/*.PY", case_sensitive=False)

    @pytest.mark.skipif(
        platform.system() == "Windows", reason="chmod() is not available on Windows"
    )
    async def test_chmod(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "testfile"
        path.touch(0o666)
        await Path(path).chmod(0o444)
        assert path.stat().st_mode & 0o777 == 0o444

    @pytest.mark.skipif(
        platform.system() == "Windows", reason="hard links are not supported on Windows"
    )
    async def test_hardlink_to(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "testfile"
        target = tmp_path / "link"
        target.touch()
        await Path(path).hardlink_to(Path(target))
        assert path.stat().st_nlink == 2
        assert target.stat().st_nlink == 2

    @pytest.mark.skipif(
        platform.system() == "Windows", reason="lchmod() does not work on Windows"
    )
    @pytest.mark.skipif(
        not hasattr(os, "lchmod"), reason="os.lchmod() is not available"
    )
    async def test_lchmod(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "testfile"
        path.symlink_to("/foo/bar/baz")
        await Path(path).lchmod(0o600)
        assert path.lstat().st_mode & 0o777 == 0o600

    @pytest.mark.skipif(
        platform.system() == "Windows",
        reason="symbolic links are not supported on Windows",
    )
    async def test_lstat(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path.joinpath("testfile")
        path.symlink_to("/foo/bar/baz")
        result = await Path(path).lstat()
        assert isinstance(result, os.stat_result)

    @pytest.mark.skipif(
        platform.system() == "Windows",
        reason="owner and group are not supported on Windows",
    )
    async def test_group(self, tmp_path: pathlib.Path) -> None:
        import grp

        group_name = grp.getgrgid(os.getegid()).gr_name
        assert await Path(tmp_path).group() == group_name

    @pytest.mark.skipif(
        platform.system() == "Windows",
        reason="owner and group are not supported on Windows",
    )
    @pytest.mark.skipif(
        sys.version_info < (3, 13),
        reason="Path.group(follow_symlinks=...) is only available on Python 3.13+",
    )
    async def test_group_follow_symlinks(self, tmp_path: pathlib.Path) -> None:
        import grp

        group_name = grp.getgrgid(os.getegid()).gr_name
        link = tmp_path / "link"
        link.symlink_to(tmp_path / "missing")
        assert await Path(link).group(follow_symlinks=False) == group_name
        with pytest.raises(FileNotFoundError):
            await Path(link).group(follow_symlinks=True)

    async def test_mkdir(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "testdir"
        await Path(path).mkdir()
        assert path.is_dir()

    async def test_open(
        self, tmp_path: pathlib.Path, limiter: CapacityLimiter | None
    ) -> None:
        path = tmp_path / "testfile"
        path.write_bytes(b"bibbitibobbitiboo")
        fp = await Path(path, limiter=limiter).open("rb")
        assert isinstance(fp, AsyncFile)
        assert fp.limiter is limiter
        assert fp.name == str(path)
        await fp.aclose()

    @pytest.mark.skipif(
        platform.system() == "Windows",
        reason="owner and group are not supported on Windows",
    )
    async def test_owner(self, tmp_path: pathlib.Path) -> None:
        import pwd

        user_name = pwd.getpwuid(os.geteuid()).pw_name
        assert await Path(tmp_path).owner() == user_name

    @pytest.mark.skipif(
        platform.system() == "Windows",
        reason="owner and group are not supported on Windows",
    )
    @pytest.mark.skipif(
        sys.version_info < (3, 13),
        reason="Path.owner(follow_symlinks=...) is only available on Python 3.13+",
    )
    async def test_owner_follow_symlinks(self, tmp_path: pathlib.Path) -> None:
        import pwd

        user_name = pwd.getpwuid(os.geteuid()).pw_name
        link = tmp_path / "link"
        link.symlink_to(tmp_path / "missing")
        assert await Path(link).owner(follow_symlinks=False) == user_name
        with pytest.raises(FileNotFoundError):
            await Path(link).owner(follow_symlinks=True)

    @pytest.mark.skipif(
        platform.system() == "Windows",
        reason="symbolic links are not supported on Windows",
    )
    async def test_readlink(
        self, tmp_path: pathlib.Path, limiter: CapacityLimiter | None
    ) -> None:
        path = tmp_path.joinpath("testfile")
        path.symlink_to("/foo/bar/baz")
        link_target = await Path(path, limiter=limiter).readlink()
        assert isinstance(link_target, Path)
        assert link_target.limiter is limiter
        assert str(link_target) == "/foo/bar/baz"

    async def test_read_bytes(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "testfile"
        path.write_bytes(b"bibbitibobbitiboo")
        assert await Path(path).read_bytes() == b"bibbitibobbitiboo"

    async def test_read_text(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "testfile"
        path.write_text("some text åäö", encoding="utf-8")
        assert await Path(path).read_text(encoding="utf-8") == "some text åäö"

    async def test_relative_to_subpath(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "subdir"
        assert path.relative_to(tmp_path) == Path("subdir")

    @pytest.mark.skipif(
        sys.version_info < (3, 12),
        reason="Path.relative_to(walk_up=<bool>) is only available on Python 3.12+",
    )
    async def test_relative_to_sibling(
        self,
        populated_tmpdir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        subdir = populated_tmpdir / "subdir"
        sibdir = populated_tmpdir / "sibdir"

        with pytest.raises(ValueError):
            subdir.relative_to(sibdir, walk_up=False)

        monkeypatch.chdir(sibdir)
        relpath = subdir.relative_to(sibdir, walk_up=True) / "dummyfile1.txt"
        assert os.access(relpath, os.R_OK)

    async def test_rename(
        self, tmp_path: pathlib.Path, limiter: CapacityLimiter | None
    ) -> None:
        path = tmp_path / "somefile"
        path.touch()
        target = tmp_path / "anotherfile"
        result = await Path(path, limiter=limiter).rename(Path(target))
        assert isinstance(result, Path)
        assert result.limiter is limiter
        assert result == target

    async def test_replace(
        self, tmp_path: pathlib.Path, limiter: CapacityLimiter | None
    ) -> None:
        path = tmp_path / "somefile"
        path.write_text("hello")
        target = tmp_path / "anotherfile"
        target.write_text("world")
        result = await Path(path, limiter=limiter).replace(Path(target))
        assert isinstance(result, Path)
        assert result.limiter is limiter
        assert result == target
        assert target.read_text() == "hello"

    async def test_resolve(
        self, tmp_path: pathlib.Path, limiter: CapacityLimiter | None
    ) -> None:
        path = tmp_path / "somedir" / ".." / "somefile"
        result = await Path(path, limiter=limiter).resolve()
        assert result.limiter is limiter
        assert result == tmp_path / "somefile"

    async def test_rmdir(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "somedir"
        path.mkdir()
        await Path(path).rmdir()
        assert not path.exists()

    async def test_samefile(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "somefile"
        path.touch()
        assert await Path(tmp_path / "somefile").samefile(Path(path))

    async def test_stat(self, tmp_path: pathlib.Path) -> None:
        result = await Path(tmp_path).stat()
        assert isinstance(result, os.stat_result)

    async def test_touch(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "testfile"
        await Path(path).touch()
        assert path.is_file()

    @pytest.mark.skipif(
        platform.system() == "Windows",
        reason="symbolic links are not supported on Windows",
    )
    async def test_symlink_to(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "testfile"
        target = tmp_path / "link"
        await Path(path).symlink_to(Path(target))
        assert path.is_symlink()

    async def test_unlink(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "testfile"
        path.touch()
        await Path(path).unlink()
        assert not path.exists()

    async def test_unlink_missing_file(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "testfile"
        await Path(path).unlink(missing_ok=True)
        with pytest.raises(FileNotFoundError):
            await Path(path).unlink(missing_ok=False)

    @pytest.mark.skipif(
        sys.version_info < (3, 12),
        reason="Path.walk() is only available on Python 3.12+",
    )
    async def test_walk(
        self, tmp_path: pathlib.Path, limiter: CapacityLimiter | None
    ) -> None:
        subdir = tmp_path / "subdir"
        subdir.mkdir()
        subdir.joinpath("file1").touch()
        subdir.joinpath("file2").touch()

        path = Path(tmp_path)
        iterator = Path(tmp_path, limiter=limiter).walk().__aiter__()

        root, dirs, files = await iterator.__anext__()
        assert root.limiter is limiter
        assert root == path
        assert dirs == ["subdir"]
        assert files == []

        root, dirs, files = await iterator.__anext__()
        assert root.limiter is limiter
        assert root == path / "subdir"
        assert dirs == []
        assert sorted(files) == ["file1", "file2"]

        with pytest.raises(StopAsyncIteration):
            await iterator.__anext__()

    def test_with_name(self) -> None:
        assert Path("/xyz/foo.txt").with_name("bar").name == "bar"

    def test_with_stem(self) -> None:
        assert Path("/xyz/foo.txt").with_stem("bar").name == "bar.txt"

    def test_with_stem_empty_stem_with_suffix(self) -> None:
        # An empty stem on a path with a non-empty suffix is rejected by
        # pathlib (the resulting name would be just the suffix). anyio.Path
        # must match that behavior rather than silently producing e.g.
        # Path(".txt").
        with pytest.raises(ValueError, match="non-empty suffix"):
            Path("/xyz/foo.txt").with_stem("")

    def test_with_suffix(self) -> None:
        assert Path("/xyz/foo.txt.gz").with_suffix(".zip").name == "foo.txt.zip"

    @pytest.mark.parametrize(
        "data",
        [
            pytest.param(b"bibbitibobbitiboo", id="bytes"),
            pytest.param(bytearray(b"bibbitibobbitiboo"), id="bytearray"),
            pytest.param(memoryview(b"bibbitibobbitiboo"), id="memoryview"),
        ],
    )
    async def test_write_bytes(
        self, tmp_path: pathlib.Path, data: bytes | bytearray | memoryview
    ) -> None:
        path = tmp_path / "testfile"
        await Path(path).write_bytes(data)
        assert path.read_bytes() == b"bibbitibobbitiboo"

    async def test_write_text(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "testfile"
        await Path(path).write_text("some text åäö", encoding="utf-8")
        assert path.read_text(encoding="utf-8") == "some text åäö"
