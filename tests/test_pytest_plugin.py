from __future__ import annotations

import errno
import socket
from collections.abc import Sequence
from typing import TYPE_CHECKING

import pytest
from _pytest.logging import LogCaptureFixture
from _pytest.pytester import Pytester

from anyio import get_available_backends

if TYPE_CHECKING:
    from unittest.mock import MagicMock

    from pytest_mock import MockerFixture

    from anyio.pytest_plugin import FreePortFactory

pytestmark = [
    pytest.mark.filterwarnings(
        "ignore:The TerminalReporter.writer attribute is deprecated"
        ":pytest.PytestDeprecationWarning:"
    )
]

pytest_args = "-v", "-p", "anyio", "-p", "no:asyncio", "-p", "no:trio"


def test_plugin(testdir: Pytester) -> None:
    testdir.makeconftest(
        """
        from contextvars import ContextVar
        import pytest

        from anyio import sleep
        from anyio._core._eventloop import current_async_library

        var = ContextVar("var")


        @pytest.fixture
        async def async_fixture():
            await sleep(0)
            return current_async_library()


        @pytest.fixture
        async def context_variable():
            token = var.set("testvalue")
            yield var
            var.reset(token)


        @pytest.fixture
        async def some_feature():
            yield None
            await sleep(0)
        """
    )

    testdir.makepyfile(
        """
        import pytest
        from hypothesis import strategies, given

        from anyio import get_all_backends, sleep
        from anyio._core._eventloop import current_async_library


        @pytest.mark.anyio
        async def test_marked_test() -> None:
            # Test that tests marked with @pytest.mark.anyio are run
            pass

        @pytest.mark.anyio
        async def test_async_fixture_from_marked_test(async_fixture):
            # Test that async functions can use async fixtures
            assert async_fixture in get_all_backends()

        def test_async_fixture_from_sync_test(anyio_backend_name, async_fixture):
            # Test that regular functions can use async fixtures too
            assert async_fixture == anyio_backend_name

        @pytest.mark.anyio
        async def test_skip_inline(some_feature):
            # Test for github #214
            pytest.skip("Test that skipping works")

        @pytest.mark.anyio
        async def test_contextvar(context_variable):
            # Test that a contextvar set in an async fixture is visible to the test
            assert context_variable.get() == "testvalue"
        """
    )

    result = testdir.runpytest(*pytest_args)
    result.assert_outcomes(
        passed=4 * len(get_available_backends()), skipped=len(get_available_backends())
    )


def test_asyncio(testdir: Pytester, caplog: LogCaptureFixture) -> None:
    testdir.makeconftest(
        """
        import asyncio
        import pytest
        import threading


        @pytest.fixture(scope='class')
        def anyio_backend():
            return 'asyncio'

        @pytest.fixture
        async def setup_fail_fixture():
            def callback():
                raise RuntimeError('failing fixture setup')

            asyncio.get_running_loop().call_soon(callback)
            await asyncio.sleep(0)
            yield None

        @pytest.fixture
        async def teardown_fail_fixture():
            def callback():
                raise RuntimeError('failing fixture teardown')

            yield None
            asyncio.get_running_loop().call_soon(callback)
            await asyncio.sleep(0)

        @pytest.fixture
        def no_thread_leaks_fixture():
            # this has to be non-async fixture so that it wraps up
            # after the event loop gets closed
            threads_before = threading.enumerate()
            yield
            threads_after = threading.enumerate()
            leaked_threads = set(threads_after) - set(threads_before)
            assert not leaked_threads
        """
    )

    testdir.makepyfile(
        """
        import asyncio

        import pytest

        pytestmark = pytest.mark.anyio


        class TestClassFixtures:
            @pytest.fixture(scope='class')
            @classmethod
            async def async_class_fixture(cls, anyio_backend):
                await asyncio.sleep(0)
                return anyio_backend

            def test_class_fixture_in_test_method(
                self,
                async_class_fixture,
                anyio_backend_name
            ):
                assert anyio_backend_name == 'asyncio'
                assert async_class_fixture == 'asyncio'

        async def test_callback_exception_during_test() -> None:
            def callback():
                nonlocal started
                started = True
                raise Exception('foo')

            started = False
            asyncio.get_running_loop().call_soon(callback)
            await asyncio.sleep(0)
            assert started

        async def test_callback_exception_during_setup(setup_fail_fixture):
            pass

        async def test_callback_exception_during_teardown(teardown_fail_fixture):
            pass

        async def test_exception_handler_no_exception():
            asyncio.get_event_loop().call_exception_handler(
                {"message": "bogus error"}
            )
            await asyncio.sleep(0.1)

        async def test_shutdown_default_executor(no_thread_leaks_fixture):
            # Test for github #503
            asyncio.get_event_loop().run_in_executor(None, lambda: 1)
        """
    )

    result = testdir.runpytest(*pytest_args)
    result.assert_outcomes(passed=4, failed=1, errors=2)
    assert len(caplog.messages) == 1
    assert caplog.messages[0] == "bogus error"


def test_asyncio_callback_exception_message(testdir: Pytester) -> None:
    testdir.makepyfile(
        """
        import asyncio

        import pytest


        @pytest.fixture
        def anyio_backend():
            return "asyncio"

        @pytest.mark.anyio
        async def test_callback_exception():
            loop = asyncio.get_running_loop()
            future = loop.create_future()
            future.set_result(None)
            loop.call_soon(future.set_result, None)
            await asyncio.sleep(0)
        """
    )

    result = testdir.runpytest(*pytest_args)
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(
        [
            # CPython 3.11 raises "invalid state"; PyPy 3.11 tracks a newer
            # CPython and raises "FINISHED: <Future finished result=None>".
            "*InvalidStateError*",
            "*Exception in callback Future.set_result(*)*",
        ]
    )


def test_autouse_async_fixture(testdir: Pytester) -> None:
    testdir.makeconftest(
        """
        import pytest

        autouse_backend = None


        @pytest.fixture(autouse=True)
        async def autouse_async_fixture(anyio_backend_name):
            global autouse_backend
            autouse_backend = anyio_backend_name

        @pytest.fixture
        def autouse_backend_name():
            return autouse_backend
        """
    )

    testdir.makepyfile(
        """
        import pytest

        from anyio import get_all_backends, sleep


        def test_autouse_backend(autouse_backend_name):
            # Test that async autouse fixtures are triggered
            assert autouse_backend_name in get_all_backends()
        """
    )

    result = testdir.runpytest_subprocess(*pytest_args)
    result.assert_outcomes(passed=len(get_available_backends()))


def test_cancel_scope_in_asyncgen_fixture(testdir: Pytester) -> None:
    testdir.makepyfile(
        """
        import pytest

        from anyio import create_task_group, sleep


        @pytest.fixture
        async def asyncgen_fixture():
            async with create_task_group() as tg:
                tg.cancel_scope.cancel()
                await sleep(1)

            yield 1


        @pytest.mark.anyio
        async def test_cancel_in_asyncgen_fixture(asyncgen_fixture):
            assert asyncgen_fixture == 1
        """
    )

    result = testdir.runpytest_subprocess(*pytest_args)
    result.assert_outcomes(passed=len(get_available_backends()))


def test_module_scoped_task_group_fixture(testdir: Pytester) -> None:
    testdir.makeconftest(
        """
        import pytest

        from anyio import (
            CancelScope,
            create_memory_object_stream,
            create_task_group,
            get_available_backends,
        )


        @pytest.fixture(scope="module", params=get_available_backends())
        def anyio_backend():
            return 'asyncio'


        @pytest.fixture(scope="module")
        async def task_group():
            async with create_task_group() as tg:
                yield tg


        @pytest.fixture
        async def streams(task_group):
            async def echo_messages(*, task_status):
                with CancelScope() as cancel_scope:
                    task_status.started(cancel_scope)
                    async for obj in receive1:
                        await send2.send(obj)

            send1, receive1 = create_memory_object_stream()
            send2, receive2 = create_memory_object_stream()
            cancel_scope = await task_group.start(echo_messages)
            yield send1, receive2
            cancel_scope.cancel()
        """
    )

    testdir.makepyfile(
        """
        import pytest


        @pytest.mark.anyio
        async def test_task_group(streams):
            send1, receive2 = streams
            await send1.send("hello")
            assert await receive2.receive() == "hello"
        """
    )

    result = testdir.runpytest_subprocess(*pytest_args)
    result.assert_outcomes(passed=len(get_available_backends()))


def test_async_fixture_teardown_after_sync_test(testdir: Pytester) -> None:
    # Regression test for #619
    testdir.makepyfile(
        """
        import pytest

        from anyio import create_task_group, sleep

        @pytest.fixture(scope="session")
        def anyio_backend():
            return "asyncio"


        @pytest.fixture(scope="module")
        async def bbbbbb():
            yield ""


        @pytest.fixture(scope="module")
        async def aaaaaa():
            yield ""


        @pytest.mark.anyio
        async def test_1(bbbbbb):
            pass


        @pytest.mark.anyio
        async def test_2(aaaaaa, bbbbbb):
            pass
        """
    )

    result = testdir.runpytest_subprocess(*pytest_args)
    result.assert_outcomes(passed=2)


def test_hypothesis_module_mark(testdir: Pytester) -> None:
    testdir.makepyfile(
        """
        import pytest
        from hypothesis import given
        from hypothesis.strategies import just

        pytestmark = pytest.mark.anyio


        @given(x=just(1))
        async def test_hypothesis_wrapper(x):
            assert isinstance(x, int)


        @given(x=just(1))
        def test_hypothesis_wrapper_regular(x):
            assert isinstance(x, int)


        @pytest.mark.xfail(strict=True)
        @given(x=just(1))
        async def test_hypothesis_wrapper_failing(x):
            pytest.fail('This test failed successfully')
        """
    )

    result = testdir.runpytest(*pytest_args)
    result.assert_outcomes(
        passed=len(get_available_backends()) + 1, xfailed=len(get_available_backends())
    )


def test_hypothesis_function_mark(testdir: Pytester) -> None:
    testdir.makepyfile(
        """
        import pytest
        from hypothesis import given
        from hypothesis.strategies import just


        @pytest.mark.anyio
        @given(x=just(1))
        async def test_anyio_mark_first(x):
            assert isinstance(x, int)


        @given(x=just(1))
        @pytest.mark.anyio
        async def test_anyio_mark_last(x):
            assert isinstance(x, int)


        @pytest.mark.xfail(strict=True)
        @pytest.mark.anyio
        @given(x=just(1))
        async def test_anyio_mark_first_fail(x):
            pytest.fail('This test failed successfully')


        @given(x=just(1))
        @pytest.mark.xfail(strict=True)
        @pytest.mark.anyio
        async def test_anyio_mark_last_fail(x):
            pytest.fail('This test failed successfully')
        """
    )

    result = testdir.runpytest(*pytest_args)
    result.assert_outcomes(
        passed=2 * len(get_available_backends()),
        xfailed=2 * len(get_available_backends()),
    )


def test_hypothesis_multiple_backends(testdir: Pytester) -> None:
    testdir.makepyfile(
        """
        import pytest
        from hypothesis import given
        from hypothesis.strategies import just

        from anyio._core._eventloop import current_async_library


        @pytest.mark.anyio
        @given(x=just(1))
        async def test_hypothesis_backends(x, anyio_backend):
            assert current_async_library() == anyio_backend
        """
    )

    result = testdir.runpytest(*pytest_args)
    result.assert_outcomes(passed=len(get_available_backends()))


def test_hypothesis_multiple_backends_in_class(testdir: Pytester) -> None:
    testdir.makepyfile(
        """
        import pytest
        from hypothesis import given
        from hypothesis.strategies import just

        from anyio._core._eventloop import current_async_library


        class TestHypothesis:
            @pytest.mark.anyio
            @given(x=just(1))
            async def test_hypothesis_backends(self, x, anyio_backend):
                assert current_async_library() == anyio_backend
        """
    )

    result = testdir.runpytest(*pytest_args)
    result.assert_outcomes(passed=len(get_available_backends()))


@pytest.mark.parametrize("anyio_backend_name", get_available_backends())
def test_debugger_exit_in_taskgroup(testdir: Pytester, anyio_backend_name: str) -> None:
    testdir.makepyfile(
        f"""
        import pytest
        from _pytest.outcomes import Exit
        from anyio import create_task_group

        @pytest.fixture
        def anyio_backend():
            return {anyio_backend_name!r}

        @pytest.mark.anyio
        async def test_debugger_exit():
            async with create_task_group() as tg:
                raise Exit('Quitting debugger')
        """
    )

    result = testdir.runpytest(*pytest_args)
    result.assert_outcomes()


@pytest.mark.parametrize("anyio_backend_name", get_available_backends())
@pytest.mark.parametrize("location", ["test", "fixture setup", "fixture teardown"])
def test_keyboardinterrupt_in_task_group(
    testdir: Pytester, anyio_backend_name: str, location: str
) -> None:
    raise_in_task_group = "await run_in_task_group()"
    testdir.makepyfile(
        f"""
        import pytest
        from anyio import create_task_group, sleep_forever

        @pytest.fixture
        def anyio_backend():
            return {anyio_backend_name!r}

        async def raise_exception():
            raise KeyboardInterrupt

        async def run_in_task_group():
            async with create_task_group() as tg:
                tg.start_soon(raise_exception)
                await sleep_forever()

        @pytest.fixture
        async def myfixture():
            {raise_in_task_group if location == "fixture setup" else "pass"}
            yield
            {raise_in_task_group if location == "fixture teardown" else "pass"}

        @pytest.mark.anyio
        async def test_first(myfixture):
            {raise_in_task_group if location == "test" else "pass"}
        """
    )

    result = testdir.runpytest_subprocess(*pytest_args, timeout=10)
    assert result.ret == pytest.ExitCode.INTERRUPTED


def test_keyboard_interrupt_does_not_resume_test(testdir: Pytester) -> None:
    # Regression test for #1060
    testdir.makepyfile(
        """
        import asyncio
        import signal

        import anyio
        import pytest

        @pytest.fixture
        def anyio_backend():
            return "asyncio"

        @pytest.fixture
        async def myfixture():
            yield

        @pytest.mark.anyio
        async def test_keyboard_interrupt(myfixture):
            loop = asyncio.get_running_loop()
            loop.call_soon(signal.raise_signal, signal.SIGINT)
            await anyio.sleep(5)
            print("RESUMED_AFTER_INTERRUPT")
        """
    )

    result = testdir.runpytest_subprocess(*pytest_args)
    assert result.ret == 2
    result.stdout.no_fnmatch_line("*RESUMED_AFTER_INTERRUPT*")
    result.stdout.fnmatch_lines(["*KeyboardInterrupt*"])


def test_outcome_exception_does_not_discard_runner_task(testdir: Pytester) -> None:
    # Regression test for #1179
    testdir.makepyfile(
        """
        import anyio
        import pytest

        @pytest.fixture(scope="session")
        def anyio_backend():
            return "asyncio"

        @pytest.fixture(scope="session")
        async def background_resource():
            async with anyio.create_task_group() as tg:
                tg.start_soon(anyio.sleep_forever)
                yield "resource"
                tg.cancel_scope.cancel()

        @pytest.mark.anyio
        async def test_uses_the_resource(background_resource: str) -> None:
            assert background_resource == "resource"

        @pytest.mark.anyio
        async def test_that_skips() -> None:
            pytest.skip("anything that raises pytest's OutcomeException.")
        """
    )

    result = testdir.runpytest(*pytest_args)
    result.assert_outcomes(passed=1, skipped=1)


def test_async_fixture_in_test_class(testdir: Pytester) -> None:
    # Regression test for #633
    testdir.makepyfile(
        """
        import pytest


        class TestAsyncFixtureMethod:
            is_same_instance = False

            @pytest.fixture(autouse=True)
            async def async_fixture_method(self):
                self.is_same_instance = True

            @pytest.mark.anyio
            async def test_async_fixture_method(self):
                assert self.is_same_instance
        """
    )

    result = testdir.runpytest_subprocess(*pytest_args)
    result.assert_outcomes(passed=len(get_available_backends()))


def test_asyncgen_fixture_in_test_class(testdir: Pytester) -> None:
    # Regression test for #633
    testdir.makepyfile(
        """
        import pytest


        class TestAsyncFixtureMethod:
            is_same_instance = False

            @pytest.fixture(autouse=True)
            async def async_fixture_method(self):
                self.is_same_instance = True
                yield

            @pytest.mark.anyio
            async def test_async_fixture_method(self):
                assert self.is_same_instance
        """
    )

    result = testdir.runpytest_subprocess(*pytest_args)
    result.assert_outcomes(passed=len(get_available_backends()))


def test_async_fixture_params(testdir: Pytester) -> None:
    testdir.makepyfile(
        """
        import pytest

        @pytest.fixture(params=[1, 2])
        async def fixt(request):
            return request.param

        @pytest.mark.anyio
        async def test_params(fixt):
            assert fixt in (1, 2)
        """
    )

    result = testdir.runpytest(*pytest_args)
    result.assert_outcomes(passed=len(get_available_backends()) * 2)


def test_dynamic_async_fixture_access_does_not_hang(testdir: Pytester) -> None:
    """
    Test for a situation when an async test or fixture dynamically request an async fixture
    via request.getfixturevalue() from causing a re-entrant call into the test runner.
    on trio it will deadlock, on asyncio it raises RuntimeError. This test is to ensure
    both backends fail with a clear error.

    Regression test for https://github.com/agronholm/anyio/issues/1148
    """
    testdir.makepyfile(
        """
        import pytest

        @pytest.fixture
        async def f():
            return 1

        @pytest.mark.anyio
        async def test_something(request):
            value = request.getfixturevalue('f')
            assert value == 1
        """
    )

    result = testdir.runpytest_subprocess(*pytest_args, timeout=3)
    result.stdout.fnmatch_lines(
        [
            "*RuntimeError: Cannot schedule a coroutine in the test runner while another is already running;*"
        ]
    )
    result.assert_outcomes(failed=len(get_available_backends()))


def test_auto_mode(testdir: Pytester) -> None:
    testdir.makepyprojecttoml(
        """
        [tool.pytest.ini_options]
        anyio_mode = "auto"
        """
    )
    testdir.makepyfile(
        """
        import pytest

        @pytest.fixture
        async def fixt(request):
            return 1

        async def test_params(fixt):
            assert fixt == 1
        """
    )

    result = testdir.runpytest(*pytest_args)
    result.assert_outcomes(passed=len(get_available_backends()))


def test_auto_mode_cmdline(testdir: Pytester) -> None:
    testdir.makepyfile(
        """
            import pytest

            @pytest.fixture
            async def fixt(request):
                return 1

            async def test_params(fixt):
                assert fixt == 1
            """
    )

    result = testdir.runpytest(*pytest_args, "--anyio-mode=auto")
    result.assert_outcomes(passed=len(get_available_backends()))


def test_auto_mode_conflict_warning(testdir: Pytester) -> None:
    testdir.makepyprojecttoml(
        """
        [tool.pytest.ini_options]
        anyio_mode = "auto"
        asyncio_mode = "auto"
        asyncio_default_fixture_loop_scope = "function"
        """
    )
    testdir.makeconftest(
        """
        import pytest

        class FakeAsyncioPlugin:
            def pytest_addoption(self, parser, pluginmanager):
                parser.addini(
                    "asyncio_mode",
                    default="strict",
                    type="string",
                    help="dummy asyncio plugin"
                )

        def pytest_addhooks(pluginmanager):
            if not pluginmanager.has_plugin("asyncio"):
                pluginmanager.register(FakeAsyncioPlugin(), "asyncio")
        """
    )
    testdir.makepyfile(
        """
        import pytest

        @pytest.fixture
        async def fixt(request):
            return 1

        async def test_params(fixt):
            assert fixt == 1
        """
    )

    result = testdir.runpytest("-p", "anyio")
    result.assert_outcomes(passed=len(get_available_backends()))
    assert (
        "PytestConfigWarning: AnyIO auto mode has been enabled together with "
        "pytest-asyncio auto mode. This may cause unexpected behavior."
    ) in result.stdout.str()


class TestFreePortFactory:
    @pytest.mark.parametrize("kind", [socket.SOCK_STREAM, socket.SOCK_DGRAM])
    @pytest.mark.parametrize("family", [socket.AF_INET, socket.AF_INET6, None])
    @pytest.mark.parametrize("error_code", [errno.EACCES, errno.EADDRNOTAVAIL, None])
    def test_permanent_bind_error(
        self,
        mocker: MockerFixture,
        kind: socket.SocketKind,
        family: socket.AddressFamily | None,
        error_code: int | None,
    ) -> None:
        from anyio.pytest_plugin import FreePortFactory

        error = OSError(error_code, "cannot bind loopback")
        original_socket = socket.socket
        sockets: list[MagicMock] = []
        attempts = 0

        def bind(address: tuple[str, int]) -> None:
            nonlocal attempts
            if family is None and address[0] == "127.0.0.1":
                return

            attempts += 1
            if attempts > 1:
                raise AssertionError("permanent bind error was retried")

            raise error

        def make_socket(*args: object) -> MagicMock:
            sock = mocker.MagicMock(spec=original_socket)
            sock.__enter__.return_value = sock
            sock.__exit__.return_value = False
            sock.bind.side_effect = bind
            sock.getsockname.return_value = ("127.0.0.1", 12345)
            sockets.append(sock)
            return sock

        mocker.patch.object(socket, "has_ipv6", True)
        mocker.patch.object(socket, "socket", side_effect=make_socket)
        with pytest.raises(OSError) as exc_info:
            FreePortFactory(kind)(family)

        assert exc_info.value is error
        assert attempts == 1
        assert len(sockets) == (2 if family is None else 1)
        assert all(sock.__exit__.call_count == 1 for sock in sockets)

    @pytest.mark.parametrize("kind", [socket.SOCK_STREAM, socket.SOCK_DGRAM])
    def test_ephemeral_port_allocation_error(
        self, mocker: MockerFixture, kind: socket.SocketKind
    ) -> None:
        from anyio.pytest_plugin import FreePortFactory

        error = OSError(errno.EADDRINUSE, "no ephemeral port available")
        sock = mocker.MagicMock(spec=socket.socket)
        sock.__enter__.return_value = sock
        sock.__exit__.return_value = False
        sock.bind.side_effect = [error, AssertionError("allocation error was retried")]
        constructor = mocker.patch.object(socket, "socket", return_value=sock)
        with pytest.raises(OSError) as exc_info:
            FreePortFactory(kind)(socket.AF_INET)

        assert exc_info.value is error
        constructor.assert_called_once_with(socket.AF_INET, kind)
        sock.__exit__.assert_called_once()

    @pytest.mark.parametrize("kind", [socket.SOCK_STREAM, socket.SOCK_DGRAM])
    def test_cross_family_port_collision(
        self, mocker: MockerFixture, kind: socket.SocketKind
    ) -> None:
        from anyio.pytest_plugin import FreePortFactory

        sockets = [mocker.MagicMock(spec=socket.socket) for _ in range(4)]
        for index, sock in enumerate(sockets):
            sock.__enter__.return_value = sock
            sock.__exit__.return_value = False
            sock.getsockname.return_value = ("127.0.0.1", 12345 + index // 2)

        sockets[1].bind.side_effect = OSError(errno.EADDRINUSE, "port in use")
        mocker.patch.object(socket, "has_ipv6", True)
        constructor = mocker.patch.object(socket, "socket", side_effect=sockets)
        assert FreePortFactory(kind)() == 12346
        assert constructor.call_args_list == [
            mocker.call(socket.AF_INET, kind),
            mocker.call(socket.AF_INET6, kind),
            mocker.call(socket.AF_INET, kind),
            mocker.call(socket.AF_INET6, kind),
        ]
        assert all(sock.__exit__.call_count == 1 for sock in sockets)

    @pytest.fixture(scope="class")
    @classmethod
    def families(cls) -> Sequence[tuple[socket.AddressFamily, str]]:
        from .test_sockets import has_ipv6

        families: list[tuple[socket.AddressFamily, str]] = [
            (socket.AF_INET, "127.0.0.1")
        ]
        if has_ipv6:
            families.append((socket.AF_INET6, "::1"))

        return families

    async def test_tcp_factory(
        self,
        families: Sequence[tuple[socket.AddressFamily, str]],
        free_tcp_port_factory: FreePortFactory,
    ) -> None:
        generated_ports = {free_tcp_port_factory() for _ in range(5)}
        assert all(isinstance(port, int) for port in generated_ports)
        assert len(generated_ports) == 5
        for port in generated_ports:
            for family, addr in families:
                with socket.socket(family, socket.SOCK_STREAM) as sock:
                    try:
                        sock.bind((addr, port))
                    except OSError:
                        pass

    async def test_udp_factory(
        self,
        families: Sequence[tuple[socket.AddressFamily, str]],
        free_udp_port_factory: FreePortFactory,
    ) -> None:
        generated_ports = {free_udp_port_factory() for _ in range(5)}
        assert all(isinstance(port, int) for port in generated_ports)
        assert len(generated_ports) == 5
        for port in generated_ports:
            for family, addr in families:
                with socket.socket(family, socket.SOCK_DGRAM) as sock:
                    sock.bind((addr, port))

    async def test_free_tcp_port(
        self, families: Sequence[tuple[socket.AddressFamily, str]], free_tcp_port: int
    ) -> None:
        assert isinstance(free_tcp_port, int)
        for family, addr in families:
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                sock.bind((addr, free_tcp_port))

    async def test_free_udp_port(
        self, families: Sequence[tuple[socket.AddressFamily, str]], free_udp_port: int
    ) -> None:
        assert isinstance(free_udp_port, int)
        for family, addr in families:
            with socket.socket(family, socket.SOCK_DGRAM) as sock:
                sock.bind((addr, free_udp_port))


def test_programmatic_anyio_mark(testdir: Pytester) -> None:
    """Test that the anyio marker added programmatically via pytest_collection_modifyitems
    causes the test to be run (regression test for issue #422)."""
    testdir.makeconftest(
        """
        import inspect
        import pytest


        def pytest_collection_modifyitems(session, config, items):
            for item in items:
                if (
                    isinstance(item, pytest.Function)
                    and inspect.iscoroutinefunction(item.function)
                ):
                    item.add_marker(pytest.mark.anyio)
        """
    )
    testdir.makepyfile(
        """
        async def test_programmatically_marked():
            pass
        """
    )

    result = testdir.runpytest(*pytest_args)
    result.assert_outcomes(passed=len(get_available_backends()))


def test_func_as_parametrize_param_name(testdir: Pytester) -> None:
    """
    Test that "func" can be used as a parameter name in
    `pytest.mark.parametrize` when using the pytest plugin.
    """
    testdir.makepyfile(
        """
        import pytest

        @pytest.mark.parametrize("func", [1])
        @pytest.mark.anyio
        async def test_func_as_parametrize_param_name(func: int) -> None:
            pass
        """
    )

    result = testdir.runpytest(*pytest_args)
    result.assert_outcomes(passed=len(get_available_backends()))


def test_plugin_loads_with_filterwarnings_error(testdir: Pytester) -> None:
    """
    Regression test for Issue #1271: importing the plugin must not touch the
    deprecated ``_pytest.python.CallSpec2`` alias, which crashes pytest at startup
    on pytest >= 9.2 when ``filterwarnings = error`` is configured, as pytest applies
    the ini filters while importing plugins.
    """
    testdir.makeini(
        """
        [pytest]
        filterwarnings = error
        """
    )
    testdir.makepyfile(
        """
        def test_ok():
            assert True
        """
    )

    result = testdir.runpytest_subprocess(*pytest_args)
    result.assert_outcomes(passed=1)


def test_asyncio_runner_shutdown_exception(testdir: Pytester) -> None:
    """
    Test that exceptions reported during the shutdown of the asyncio test runner are
    raised, and don't affect the following tests. Regression test for #1534.
    """
    testdir.makepyfile(
        """
        import asyncio

        import pytest

        pytestmark = pytest.mark.anyio


        @pytest.fixture
        def anyio_backend():
            return "asyncio"


        async def fail_on_cancel():
            try:
                await asyncio.sleep(10)
            finally:
                raise ValueError("shutdown error")


        async def test_leftover_task():
            asyncio.create_task(fail_on_cancel())
            await asyncio.sleep(0)


        async def test_next():
            pass
        """
    )

    result = testdir.runpytest(*pytest_args)
    result.assert_outcomes(passed=1, failed=1)
    result.stdout.fnmatch_lines(["*ValueError: shutdown error"])


def test_asyncio_runner_shutdown_exception_after_skip(testdir: Pytester) -> None:
    """
    Test that exceptions reported during the shutdown of the asyncio test runner don't
    mask an exception already being raised from the test.
    """
    testdir.makepyfile(
        """
        import asyncio

        import pytest


        @pytest.fixture
        def anyio_backend():
            return "asyncio"


        async def fail_on_cancel():
            try:
                await asyncio.sleep(10)
            finally:
                raise ValueError("shutdown error")


        @pytest.mark.anyio
        async def test_skip():
            asyncio.create_task(fail_on_cancel())
            await asyncio.sleep(0)
            pytest.skip()
        """
    )

    result = testdir.runpytest(*pytest_args)
    result.assert_outcomes(skipped=1)
