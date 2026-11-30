from __future__ import annotations

import os
from io import FileIO
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from _pytest.fixtures import SubRequest
from _pytest.tmpdir import TempPathFactory

from anyio import (
    CancelScope,
    ClosedResourceError,
    EndOfStream,
    Event,
    create_task_group,
    from_thread,
    get_cancelled_exc_class,
)
from anyio.streams.file import FileReadStream, FileStreamAttribute, FileWriteStream

if TYPE_CHECKING:
    from anyio.abc import ByteReceiveStream


class TestFileReadStream:
    @pytest.fixture(scope="class")
    @classmethod
    def file_path(cls, tmp_path_factory: TempPathFactory) -> Path:
        path = tmp_path_factory.mktemp("filestream") / "data.txt"
        path.write_text("Hello")
        return path

    @pytest.fixture(params=[False, True], ids=["str", "path"])
    def file_path_or_str(self, request: SubRequest, file_path: Path) -> Path | str:
        return file_path if request.param else str(file_path)

    async def _run_filestream_test(self, stream: ByteReceiveStream) -> None:
        assert await stream.receive(3) == b"Hel"
        assert await stream.receive(3) == b"lo"
        with pytest.raises(EndOfStream):
            await stream.receive(1)

    async def test_read_file_as_path(self, file_path_or_str: Path | str) -> None:
        async with await FileReadStream.from_path(file_path_or_str) as stream:
            await self._run_filestream_test(stream)

    async def test_read_file(self, file_path: Path) -> None:
        with file_path.open("rb") as file:
            async with FileReadStream(file) as stream:
                await self._run_filestream_test(stream)

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires mkfifo")
    async def test_read_nonblocking_fifo(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fifo = tmp_path / "fifo"
        os.mkfifo(fifo)
        read_attempted = Event()
        with FileIO(
            fifo, opener=lambda path, flags: os.open(path, flags | os.O_NONBLOCK)
        ) as reader:
            read = reader.read

            def read_and_signal(size: int) -> bytes | None:
                data = read(size)
                if data is None:
                    from_thread.run_sync(read_attempted.set)

                return data

            monkeypatch.setattr(reader, "read", read_and_signal)
            async with FileReadStream(reader) as stream:

                async def receive() -> None:
                    assert await stream.receive() == b"Hello"

                with FileIO(fifo, "wb") as writer:
                    async with create_task_group() as tg:
                        tg.start_soon(receive)
                        await read_attempted.wait()
                        writer.write(b"Hello")

                with pytest.raises(EndOfStream):
                    await stream.receive()

    async def test_read_after_close(self, file_path: Path) -> None:
        async with await FileReadStream.from_path(file_path) as stream:
            pass

        with pytest.raises(ClosedResourceError):
            await stream.receive()

    async def test_close_on_cancel(self, file_path: Path) -> None:
        stream = await FileReadStream.from_path(file_path)
        file = stream.extra(FileStreamAttribute.file)
        try:
            with CancelScope() as scope:
                with pytest.raises(get_cancelled_exc_class()):
                    async with stream:
                        scope.cancel()

            assert file.closed
        finally:
            file.close()

    @pytest.mark.parametrize("max_bytes", [0, -1])
    async def test_receive_invalid_max_bytes(
        self, file_path: Path, max_bytes: int
    ) -> None:
        async with await FileReadStream.from_path(file_path) as stream:
            with pytest.raises(
                ValueError, match="max_bytes must be a positive integer"
            ):
                await stream.receive(max_bytes)

    async def test_seek(self, file_path: Path) -> None:
        with file_path.open("rb") as file:
            async with FileReadStream(file) as stream:
                await stream.seek(2)
                assert await stream.tell() == 2
                data = await stream.receive()
                assert data == b"llo"
                assert await stream.tell() == 5

    async def test_extra_attributes(self, file_path: Path) -> None:
        async with await FileReadStream.from_path(file_path) as stream:
            path = stream.extra(FileStreamAttribute.path)
            assert path == file_path

            fileno = stream.extra(FileStreamAttribute.fileno)
            assert fileno > 2

            file = stream.extra(FileStreamAttribute.file)
            assert file.fileno() == fileno


class TestFileWriteStream:
    @pytest.fixture
    def file_path(self, tmp_path: Path) -> Path:
        return tmp_path / "written_data.txt"

    async def test_write_file(self, file_path: Path) -> None:
        async with await FileWriteStream.from_path(file_path) as stream:
            await stream.send(b"Hel")
            await stream.send(b"lo")

        assert file_path.read_text() == "Hello"

    async def test_append_file(self, file_path: Path) -> None:
        file_path.write_text("Hello")
        async with await FileWriteStream.from_path(file_path, True) as stream:
            await stream.send(b", World!")

        assert file_path.read_text() == "Hello, World!"

    async def test_write_after_close(self, file_path: Path) -> None:
        async with await FileWriteStream.from_path(file_path, True) as stream:
            pass

        with pytest.raises(ClosedResourceError):
            await stream.send(b"foo")

    async def test_close_on_cancel(self, file_path: Path) -> None:
        stream = await FileWriteStream.from_path(file_path)
        file = stream.extra(FileStreamAttribute.file)
        try:
            with CancelScope() as scope:
                with pytest.raises(get_cancelled_exc_class()):
                    async with stream:
                        scope.cancel()

            assert file.closed
        finally:
            file.close()

    async def test_extra_attributes(self, file_path: Path) -> None:
        async with await FileWriteStream.from_path(file_path) as stream:
            path = stream.extra(FileStreamAttribute.path)
            assert path == file_path

            fileno = stream.extra(FileStreamAttribute.fileno)
            assert fileno > 2

            file = stream.extra(FileStreamAttribute.file)
            assert file.fileno() == fileno
