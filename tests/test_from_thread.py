from __future__ import annotations

import asyncio
import math
import threading
from collections.abc import AsyncGenerator, Callable, Coroutine
from concurrent import futures
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Literal, NoReturn, TypeVar
from unittest.mock import Mock

import pytest
from pytest import LogCaptureFixture

from anyio import (
    CancelScope,
    Event,
    NoEventLoopError,
    RunFinishedError,
    create_task_group,
    fail_after,
    from_thread,
    get_available_backends,
    get_cancelled_exc_class,
    get_current_task,
    run,
    sleep,
    to_thread,
    wait_all_tasks_blocked,
)
from anyio._core._eventloop import current_async_library
from anyio.from_thread import (
    BlockingPortal,
    BlockingPortalProvider,
    start_blocking_portal,
)
from anyio.lowlevel import EventLoopToken, checkpoint, current_token

from .conftest import asyncio_params, return_non_coro_awaitable

if TYPE_CHECKING:
    from anyio.abc import TaskStatus


T = TypeVar("T")


async def async_add(a: int, b: int) -> int:
    assert threading.current_thread() is threading.main_thread()
    return a + b


async def asyncgen_add(a: int, b: int) -> AsyncGenerator[int, Any]:
    yield a + b


def sync_add(a: int, b: int) -> int:
    assert threading.current_thread() is threading.main_thread()
    return a + b


def thread_worker_async(func: Callable[..., Coroutine[Any, Any, T]], *args: Any) -> T:
    assert threading.current_thread() is not threading.main_thread()
    return from_thread.run(func, *args)


def thread_worker_sync(func: Callable[..., T], *args: Any) -> T:
    assert threading.current_thread() is not threading.main_thread()
    return from_thread.run_sync(func, *args)


async def test_thread_cancelled() -> None:
    event = threading.Event()
    started = finished = False

    def sync_function() -> None:
        nonlocal started, finished
        started = True
        event.wait(3)
        from_thread.check_cancelled()
        finished = True

    async def canceller() -> None:
        await wait_all_tasks_blocked()
        tg.cancel_scope.cancel()
        event.set()

    async with create_task_group() as tg:
        tg.start_soon(canceller)
        await to_thread.run_sync(sync_function)

    assert started
    assert not finished


async def test_thread_cancelled_and_abandoned() -> None:
    event = threading.Event()
    thread_finished_future: Future[None] = Future()

    def sync_function() -> None:
        event.wait(3)
        try:
            from_thread.check_cancelled()
        except BaseException as exc:
            thread_finished_future.set_exception(exc)
        else:
            thread_finished_future.set_result(None)

    async with create_task_group() as tg:
        tg.start_soon(lambda: to_thread.run_sync(sync_function, abandon_on_cancel=True))
        await wait_all_tasks_blocked()
        tg.cancel_scope.cancel()

    event.set()
    with pytest.raises(get_cancelled_exc_class()):
        thread_finished_future.result(3)


def test_thread_cancelled_not_in_worker_thread() -> None:
    with pytest.raises(
        NoEventLoopError,
        match="This function can only be called inside an AnyIO worker thread",
    ):
        from_thread.check_cancelled()


async def test_cancelscope_propagation() -> None:
    async def async_time_bomb() -> None:
        cancel_scope.cancel()
        with fail_after(1):
            await sleep(3)

    with CancelScope() as cancel_scope:
        await to_thread.run_sync(from_thread.run, async_time_bomb)

    assert cancel_scope.cancelled_caught


async def test_cancelscope_propagation_when_abandoned() -> None:
    host_cancelled_event = Event()
    completed_event = Event()

    async def async_time_bomb() -> None:
        cancel_scope.cancel()
        with fail_after(3):
            await host_cancelled_event.wait()

        completed_event.set()

    with CancelScope() as cancel_scope:
        await to_thread.run_sync(
            from_thread.run, async_time_bomb, abandon_on_cancel=True
        )

    assert cancel_scope.cancelled_caught
    host_cancelled_event.set()
    with fail_after(3):
        await completed_event.wait()


class TestRunAsyncFromThread:
    async def test_run_corofunc_from_thread(self) -> None:
        result = await to_thread.run_sync(thread_worker_async, async_add, 1, 2)
        assert result == 3

    async def test_run_asyncgen_from_thread(self) -> None:
        gen = asyncgen_add(1, 2)
        try:
            result = await to_thread.run_sync(thread_worker_async, gen.__anext__)
            assert result == 3
        finally:
            await gen.aclose()

    async def test_run_sync_from_thread(self) -> None:
        result = await to_thread.run_sync(thread_worker_sync, sync_add, 1, 2)
        assert result == 3

    async def test_run_async_from_unclaimed_thread(self) -> None:
        async def asyncfunc() -> int:
            event.set()
            return 7

        def externalthread() -> int:
            return from_thread.run(asyncfunc, token=token)

        event = Event()
        token = current_token()
        with ThreadPoolExecutor(1) as executor:
            future = executor.submit(externalthread)
            await event.wait()
            result = await to_thread.run_sync(future.result)

        assert result == 7

    def test_run_sync_from_thread_pooling(self) -> None:
        async def main() -> threading.Thread:
            threads = [
                await to_thread.run_sync(threading.current_thread) for _ in range(5)
            ]
            assert all(thread is threads[0] for thread in threads)
            assert threads[0] is not threading.current_thread()
            return threads[0]

        # The global pool reuses workers across independent event loops.
        worker = run(main, backend="asyncio")
        assert run(main, backend="asyncio") is worker

    async def test_run_async_from_thread_exception(self) -> None:
        with pytest.raises(TypeError) as exc:
            await to_thread.run_sync(thread_worker_async, async_add, 1, "foo")

        exc.match("unsupported operand type")

    async def test_run_sync_from_thread_exception(self) -> None:
        with pytest.raises(TypeError) as exc:
            await to_thread.run_sync(thread_worker_sync, sync_add, 1, "foo")

        exc.match("unsupported operand type")

    async def test_run_anyio_async_func_from_thread(self) -> None:
        def worker(delay: float) -> Literal[True]:
            from_thread.run(sleep, delay)
            return True

        assert await to_thread.run_sync(worker, 0)

    def test_run_async_no_event_loop(self) -> None:
        exc = pytest.raises(RuntimeError, from_thread.run, sleep, 0.1)
        exc.match(
            "Not running inside an AnyIO worker thread, and no event loop token was "
            "provided"
        )

    def test_run_async_closed_event_loop(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        async def get_token() -> EventLoopToken:
            return current_token()

        token = run(
            get_token, backend=anyio_backend_name, backend_options=anyio_backend_options
        )
        with pytest.raises(RunFinishedError):
            from_thread.run(sleep, 0.1, token=token)

    async def test_contextvar_propagation(self, anyio_backend_name: str) -> None:
        var = ContextVar("var", default=1)

        async def async_func() -> int:
            await checkpoint()
            return var.get()

        def worker() -> int:
            var.set(6)
            return from_thread.run(async_func)

        assert await to_thread.run_sync(worker) == 6

    async def test_sniffio(self, anyio_backend_name: str) -> None:
        sniffio = pytest.importorskip("sniffio", reason="sniffio is not installed")

        async def async_func() -> str:
            return sniffio.current_async_library()

        def worker() -> str:
            sniffio.current_async_library_cvar.set("something invalid for async_func")
            return from_thread.run(async_func)

        assert await to_thread.run_sync(worker) == anyio_backend_name


class TestRunSyncFromThread:
    @pytest.mark.parametrize("worker_backend", get_available_backends())
    @pytest.mark.parametrize("explicit_token", [False, True])
    @pytest.mark.usefixtures("deactivate_blockbuster")
    async def test_from_async_worker(
        self, anyio_backend_name: str, worker_backend: str, explicit_token: bool
    ) -> None:
        var = ContextVar("var", default=1)
        token = current_token()
        target_thread_id = threading.get_ident()
        error = ValueError("callback failed")

        def callback(value: int) -> int:
            assert threading.get_ident() == target_thread_id
            assert current_async_library() == anyio_backend_name
            assert var.get() == 6
            return value + 1

        def raise_error() -> NoReturn:
            raise error

        async def worker() -> None:
            var.set(6)
            target_token = token if explicit_token else None
            assert from_thread.run_sync(callback, 41, token=target_token) == 42
            with pytest.raises(ValueError) as exc:
                from_thread.run_sync(raise_error, token=target_token)

            assert exc.value is error
            assert var.get() == 6
            assert current_async_library() == worker_backend

        await to_thread.run_sync(lambda: run(worker, backend=worker_backend))
        assert var.get() == 1

    @pytest.mark.skipif(
        "trio" not in get_available_backends(), reason="Trio is not installed"
    )
    @pytest.mark.parametrize("anyio_backend", ["trio"])
    @pytest.mark.usefixtures("deactivate_blockbuster")
    async def test_async_callable_from_async_worker(self) -> None:
        token = current_token()

        async def callback() -> None:
            pass

        async def worker() -> None:
            with pytest.raises(TypeError, match="expected a synchronous function"):
                _ = from_thread.run_sync(callback, token=token)

        await to_thread.run_sync(lambda: run(worker, backend="trio"))

    @pytest.mark.skipif(
        "trio" not in get_available_backends(), reason="Trio is not installed"
    )
    @pytest.mark.parametrize("anyio_backend", ["trio"])
    async def test_from_same_event_loop(self) -> None:
        callback = Mock()
        with pytest.raises(RuntimeError, match="call it from a thread"):
            from_thread.run_sync(callback, token=current_token())

        callback.assert_not_called()

    @pytest.mark.skipif(
        "trio" not in get_available_backends(), reason="Trio is not installed"
    )
    @pytest.mark.usefixtures("deactivate_blockbuster")
    async def test_closed_event_loop_from_async(self) -> None:
        async def get_token() -> EventLoopToken:
            return current_token()

        token = await to_thread.run_sync(lambda: run(get_token, backend="trio"))
        callback = Mock()
        with pytest.raises(RunFinishedError):
            from_thread.run_sync(callback, token=token)

        callback.assert_not_called()

    async def test_run_sync_from_unclaimed_thread(self) -> None:
        def external_thread() -> int:
            from_thread.run_sync(event.set, token=token)
            return 7

        event = Event()
        token = current_token()
        with ThreadPoolExecutor(1) as executor:
            future = executor.submit(external_thread)
            await event.wait()
            result = await to_thread.run_sync(future.result)

        assert result == 7

    def test_run_sync_from_unclaimed_thread_no_token(self) -> None:
        def foo() -> None:
            pass

        exc = pytest.raises(RuntimeError, from_thread.run_sync, foo)
        exc.match(
            "Not running inside an AnyIO worker thread, and no event loop token was provided"
        )

    def test_run_sync_closed_event_loop(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        async def get_token() -> EventLoopToken:
            return current_token()

        token = run(
            get_token, backend=anyio_backend_name, backend_options=anyio_backend_options
        )
        with pytest.raises(RunFinishedError):
            from_thread.run_sync(current_token, token=token)

    async def test_contextvar_propagation(self) -> None:
        var = ContextVar("var", default=1)

        def worker() -> int:
            var.set(6)
            return from_thread.run_sync(var.get)

        assert await to_thread.run_sync(worker) == 6

    async def test_sniffio(self, anyio_backend_name: str) -> None:
        sniffio = pytest.importorskip("sniffio")

        def worker() -> str:
            sniffio.current_async_library_cvar.set("something invalid for async_func")
            return from_thread.run_sync(sniffio.current_async_library)

        assert await to_thread.run_sync(worker) == anyio_backend_name

    @pytest.mark.parametrize("anyio_backend", asyncio_params)
    async def test_get_current_task(self) -> None:
        """
        Regression test for #773: get_current_task() must raise a clear
        RuntimeError, not an opaque weakref TypeError, when called from a
        callback scheduled via loop.call_soon_threadsafe() (as from_thread.run_sync
        does), where asyncio.current_task() is legitimately None.
        """

        def worker() -> None:
            from_thread.run_sync(get_current_task)

        with pytest.raises(RuntimeError, match="There is no task currently running"):
            await to_thread.run_sync(worker)


@pytest.mark.parametrize("close_during_schedule", [False, True])
def test_try_run_sync_soon_closed_event_loop(close_during_schedule: bool) -> None:
    from anyio._backends._asyncio import AsyncIOBackend

    loop = asyncio.new_event_loop()
    callback = Mock()
    original_call_soon_threadsafe = loop.call_soon_threadsafe

    def call_soon_threadsafe(*args: Any, **kwargs: Any) -> None:
        loop.close()
        original_call_soon_threadsafe(*args, **kwargs)

    if close_during_schedule:
        loop.call_soon_threadsafe = Mock(  # type: ignore[method-assign]
            side_effect=call_soon_threadsafe
        )
    else:
        loop.close()

    try:
        with pytest.raises(RunFinishedError):
            AsyncIOBackend.try_run_sync_soon(callback, (), loop)
    finally:
        loop.close()

    callback.assert_not_called()


class TestBlockingPortal:
    class AsyncCM:
        def __init__(self, ignore_error: bool):
            self.ignore_error = ignore_error

        async def __aenter__(self) -> Literal["test"]:
            return "test"

        async def __aexit__(
            self, exc_type: object, exc_val: object, exc_tb: object
        ) -> bool:
            return self.ignore_error

    async def test_call_corofunc(self) -> None:
        async with BlockingPortal() as portal:
            result = await to_thread.run_sync(portal.call, async_add, 1, 2)
            assert result == 3

    @pytest.mark.parametrize("target_backend", get_available_backends())
    async def test_call_async_corofunc(self, target_backend: str) -> None:
        async def get_backend_and_add(a: int, b: int) -> tuple[str, int]:
            await checkpoint()
            backend = current_async_library()
            assert backend is not None
            return backend, a + b

        portal_cm = start_blocking_portal(backend=target_backend)
        portal = await to_thread.run_sync(portal_cm.__enter__)
        try:
            result = await portal.call_async(get_backend_and_add, 1, 2)
        finally:
            await to_thread.run_sync(portal_cm.__exit__, None, None, None)

        assert result == (target_backend, 3)

    async def test_call_async_exception(self) -> None:
        def raise_exception() -> NoReturn:
            raise ValueError("test")

        portal_cm = start_blocking_portal()
        portal = await to_thread.run_sync(portal_cm.__enter__)
        try:
            with pytest.raises(ValueError, match="test"):
                await portal.call_async(raise_exception)
        finally:
            await to_thread.run_sync(portal_cm.__exit__, None, None, None)

    @pytest.mark.parametrize("target_backend", get_available_backends())
    async def test_call_async_context_variable(self, target_backend: str) -> None:
        var = ContextVar[str]("var")

        async def read_var() -> str:
            await checkpoint()
            return var.get()

        portal_cm = start_blocking_portal(backend=target_backend)
        portal = await to_thread.run_sync(portal_cm.__enter__)
        try:
            var.set("value")
            assert await portal.call_async(read_var) == "value"
        finally:
            await to_thread.run_sync(portal_cm.__exit__, None, None, None)

    @pytest.mark.parametrize("target_backend", get_available_backends())
    async def test_call_async_cancellation(self, target_backend: str) -> None:
        started = threading.Event()
        finished = threading.Event()

        async def wait_forever() -> None:
            started.set()
            try:
                await sleep(math.inf)
            finally:
                finished.set()

        async def cancel_when_started(scope: CancelScope) -> None:
            await to_thread.run_sync(started.wait)
            scope.cancel()

        portal_cm = start_blocking_portal(backend=target_backend)
        portal = await to_thread.run_sync(portal_cm.__enter__)
        try:
            with CancelScope() as scope:
                async with create_task_group() as tg:
                    tg.start_soon(cancel_when_started, scope)
                    await portal.call_async(wait_forever)

            assert await to_thread.run_sync(finished.wait, 1)
        finally:
            await to_thread.run_sync(portal_cm.__exit__, None, None, None)

    @pytest.mark.parametrize("target_backend", get_available_backends())
    @pytest.mark.parametrize("abandon_on_cancel", [False, True])
    @pytest.mark.parametrize("cleanup_raises", [False, True])
    async def test_call_async_cancellation_cleanup(
        self, target_backend: str, abandon_on_cancel: bool, cleanup_raises: bool
    ) -> None:
        started = threading.Event()
        cleanup_started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        returned = Event()
        errors: list[ValueError] = []

        async def target() -> None:
            started.set()
            try:
                await sleep(math.inf)
            finally:
                cleanup_started.set()
                with CancelScope(shield=True):
                    assert await to_thread.run_sync(release.wait, 5)

                finished.set()
                if cleanup_raises:
                    raise ValueError("cleanup failed")

        async def caller(*, task_status: TaskStatus[CancelScope]) -> None:
            try:
                with CancelScope() as scope:
                    task_status.started(scope)
                    await portal.call_async(target, abandon_on_cancel=abandon_on_cancel)

                assert scope.cancelled_caught
            except ValueError as exc:
                errors.append(exc)
            finally:
                returned.set()

        portal_cm = start_blocking_portal(backend=target_backend)
        portal = await to_thread.run_sync(portal_cm.__enter__)
        try:
            async with create_task_group() as tg:
                scope = await tg.start(caller)
                try:
                    assert await to_thread.run_sync(started.wait, 5)
                    scope.cancel()
                    assert await to_thread.run_sync(cleanup_started.wait, 5)
                    await wait_all_tasks_blocked()
                    assert returned.is_set() == abandon_on_cancel
                finally:
                    release.set()

            assert await to_thread.run_sync(finished.wait, 5)
            assert [str(exc) for exc in errors] == (
                ["cleanup failed"] if cleanup_raises and not abandon_on_cancel else []
            )
            assert await portal.call_async(lambda: "still running") == "still running"
        finally:
            release.set()
            await to_thread.run_sync(portal_cm.__exit__, None, None, None)

    @pytest.mark.parametrize("target_backend", get_available_backends())
    @pytest.mark.usefixtures("deactivate_blockbuster")
    async def test_call_async_cancellation_does_not_block(
        self, target_backend: str
    ) -> None:
        started = threading.Event()
        release = threading.Event()
        released_by_caller = False

        async def block_event_loop() -> None:
            nonlocal released_by_caller
            started.set()
            released_by_caller = release.wait(2)
            await checkpoint()

        async def cancel_when_started(scope: CancelScope) -> None:
            await to_thread.run_sync(started.wait)
            scope.cancel()

        portal_cm = start_blocking_portal(backend=target_backend)
        portal = await to_thread.run_sync(portal_cm.__enter__)
        try:
            with CancelScope() as scope:
                async with create_task_group() as tg:
                    tg.start_soon(cancel_when_started, scope)
                    await portal.call_async(block_event_loop, abandon_on_cancel=True)
        finally:
            release.set()
            await to_thread.run_sync(portal_cm.__exit__, None, None, None)

        assert scope.cancelled_caught
        assert released_by_caller

    @pytest.mark.parametrize("target_backend", get_available_backends())
    @pytest.mark.usefixtures("deactivate_blockbuster")
    async def test_future_cancellation_does_not_block(
        self, target_backend: str
    ) -> None:
        started = threading.Event()
        release = threading.Event()
        released_by_caller = False

        async def block_event_loop() -> None:
            nonlocal released_by_caller
            started.set()
            released_by_caller = release.wait(2)
            await sleep(math.inf)

        portal_cm = start_blocking_portal(backend=target_backend)
        portal = await to_thread.run_sync(portal_cm.__enter__)
        try:
            future = await to_thread.run_sync(portal.start_task_soon, block_event_loop)
            await to_thread.run_sync(started.wait)
            # Future callbacks run synchronously in the thread calling cancel().
            # The portal cannot process cancellation until this loop releases it.
            assert future.cancel()
        finally:
            release.set()
            await to_thread.run_sync(portal_cm.__exit__, None, None, None)

        assert released_by_caller

    async def test_call_non_corofunc(self) -> None:
        async with BlockingPortal() as portal:
            result = await to_thread.run_sync(
                portal.call, return_non_coro_awaitable(async_add), 1, 2
            )
            assert result == 3

    async def test_call_anext(self) -> None:
        gen = asyncgen_add(1, 2)
        try:
            async with BlockingPortal() as portal:
                result = await to_thread.run_sync(portal.call, gen.__anext__)
                assert result == 3
        finally:
            await gen.aclose()

    async def test_aexit_with_exception(self) -> None:
        """
        Test that when the portal exits with an exception, all tasks are cancelled.

        """

        def external_thread() -> None:
            try:
                portal.call(sleep, 3)
            except BaseException as exc:
                results.append(exc)
            else:
                results.append(None)

        results: list[BaseException | None] = []
        with suppress(Exception):
            async with BlockingPortal() as portal:
                thread1 = threading.Thread(target=external_thread)
                thread1.start()
                thread2 = threading.Thread(target=external_thread)
                thread2.start()
                await sleep(0.1)
                assert not results
                raise Exception

        await to_thread.run_sync(thread1.join)
        await to_thread.run_sync(thread2.join)

        assert len(results) == 2
        assert isinstance(results[0], CancelledError)
        assert isinstance(results[1], CancelledError)

    async def test_aexit_without_exception(self) -> None:
        """Test that when the portal exits, it waits for all tasks to finish."""

        def external_thread() -> None:
            try:
                portal.call(sleep, 0.2)
            except BaseException as exc:
                results.append(exc)
            else:
                results.append(None)

        results: list[BaseException | None] = []
        async with BlockingPortal() as portal:
            thread1 = threading.Thread(target=external_thread)
            thread1.start()
            thread2 = threading.Thread(target=external_thread)
            thread2.start()
            await sleep(0.1)
            assert not results

        await to_thread.run_sync(thread1.join)
        await to_thread.run_sync(thread2.join)

        assert results == [None, None]

    async def test_call_portal_from_event_loop_thread(self) -> None:
        async with BlockingPortal() as portal:
            exc = pytest.raises(RuntimeError, portal.call, threading.get_ident)
            exc.match("This method cannot be called from the event loop thread")

    def test_start_with_new_event_loop(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        async def async_get_thread_id() -> int:
            return threading.get_ident()

        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            thread_id = portal.call(async_get_thread_id)

        assert isinstance(thread_id, int)
        assert thread_id != threading.get_ident()

    def test_start_with_thread_name(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        with start_blocking_portal(
            anyio_backend_name, anyio_backend_options, name="foo"
        ) as portal:
            assert portal.call(lambda: threading.current_thread().name) == "foo"

    def test_start_without_thread_name(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            assert portal.call(lambda: threading.current_thread().name) == (
                f"{anyio_backend_name}-portal-{id(portal):x}"
            )

    def test_start_with_nonexistent_backend(self) -> None:
        with pytest.raises(LookupError) as exc, start_blocking_portal("foo"):
            pass

        exc.match("No such backend: foo")

    def test_call_stopped_portal(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            pass

        pytest.raises(RuntimeError, portal.call, threading.get_ident).match(
            "This portal is not running"
        )

    def test_start_task_soon(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        async def event_waiter() -> Literal["test"]:
            await event1.wait()
            event2.set()
            return "test"

        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            event1 = portal.call(Event)
            event2 = portal.call(Event)
            future = portal.start_task_soon(event_waiter)
            portal.call(event1.set)
            portal.call(event2.wait)
            assert future.result() == "test"

    def test_start_task_soon_non_corofunc(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        @return_non_coro_awaitable
        async def taskfunc() -> Literal["test"]:
            return "test"

        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            future = portal.start_task_soon(taskfunc)
        assert future.result() == "test"

    def test_start_task_soon_cancel_later(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        async def noop() -> None:
            await sleep(2)

        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            future = portal.start_task_soon(noop)
            portal.call(wait_all_tasks_blocked)
            future.cancel()

        assert future.cancelled()

    def test_start_task_soon_cancel_immediately(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        cancelled = False
        done_event = threading.Event()

        async def event_waiter() -> None:
            nonlocal cancelled
            try:
                await sleep(3)
            except get_cancelled_exc_class():
                cancelled = True
            finally:
                done_event.set()

        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            future = portal.start_task_soon(event_waiter)
            future.cancel()
            done_event.wait(10)

        assert cancelled

    @pytest.mark.parametrize(
        "raises", [pytest.param(False, id="result"), pytest.param(True, id="exception")]
    )
    async def test_cancel_during_completion(
        self, monkeypatch: pytest.MonkeyPatch, raises: bool
    ) -> None:
        class RacingFuture(Future[Any]):
            def set_result(self, result: Any) -> None:
                self.cancel()
                super().set_result(result)

            def set_exception(self, exception: BaseException | None) -> None:
                self.cancel()
                super().set_exception(exception)

        async def func() -> str:
            if raises:
                raise ValueError("foo")

            return "foo"

        monkeypatch.setattr(from_thread, "Future", RacingFuture)
        async with BlockingPortal() as portal:
            if raises:
                with pytest.raises(ValueError, match="foo"):
                    await to_thread.run_sync(portal.call, func)
            else:
                assert await to_thread.run_sync(portal.call, func) == "foo"

    def test_start_task_soon_cancel_after_stop(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        cancelled = False
        done_event = threading.Event()

        async def event_waiter() -> None:
            nonlocal cancelled
            try:
                await sleep(10)
            except get_cancelled_exc_class():
                cancelled = True
            finally:
                done_event.set()

        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            future = portal.start_task_soon(event_waiter)
            portal.call(wait_all_tasks_blocked)
            portal.call(portal.stop)
            future.cancel()
            done_event.wait(5)

        assert cancelled

    def test_start_task_soon_with_name(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        task_name = None

        async def taskfunc() -> None:
            nonlocal task_name
            task_name = get_current_task().name

        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            portal.start_task_soon(taskfunc, name="testname")

        assert task_name == "testname"

    def test_async_context_manager_success(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            with portal.wrap_async_context_manager(
                TestBlockingPortal.AsyncCM(False)
            ) as cm:
                assert cm == "test"

    def test_async_context_manager_error(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            with pytest.raises(Exception) as exc:
                with portal.wrap_async_context_manager(
                    TestBlockingPortal.AsyncCM(False)
                ) as cm:
                    assert cm == "test"
                    raise Exception("should NOT be ignored")

                exc.match("should NOT be ignored")

    def test_async_context_manager_error_ignore(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            with portal.wrap_async_context_manager(
                TestBlockingPortal.AsyncCM(True)
            ) as cm:
                assert cm == "test"
                raise Exception("should be ignored")

    def test_async_context_manager_exception_in_task_group(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        """Regression test for #381."""

        async def failing_func() -> None:
            raise ZeroDivisionError

        @asynccontextmanager
        async def run_in_context() -> AsyncGenerator[None, None]:
            async with create_task_group() as tg:
                tg.start_soon(failing_func)
                yield

        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            with pytest.raises(ExceptionGroup) as exc:
                with portal.wrap_async_context_manager(run_in_context()):
                    pass

            assert len(exc.value.exceptions) == 1
            assert isinstance(exc.value.exceptions[0], ZeroDivisionError)

    def test_start_no_value(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        async def taskfunc(*, task_status: TaskStatus) -> None:
            task_status.started()

        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            future, value = portal.start_task(taskfunc)
            assert value is None
            assert future.result() is None

    def test_start_with_value(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        async def taskfunc(*, task_status: TaskStatus[str]) -> None:
            task_status.started("foo")

        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            future, value = portal.start_task(taskfunc)
            assert value == "foo"
            assert future.result() is None

    def test_start_non_corofunc(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        @return_non_coro_awaitable
        async def taskfunc(*, task_status: TaskStatus[str]) -> None:
            task_status.started("foo")

        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            future, value = portal.start_task(taskfunc)
            assert value == "foo"
            assert future.result() is None

    def test_start_crash_before_started_call(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        async def taskfunc(*, task_status: object) -> NoReturn:
            raise Exception("foo")

        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            with pytest.raises(Exception, match="foo"):
                portal.start_task(taskfunc)

    def test_start_crash_after_started_call(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        async def taskfunc(*, task_status: TaskStatus[int]) -> NoReturn:
            task_status.started(2)
            raise Exception("foo")

        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            future, value = portal.start_task(taskfunc)
            assert value == 2
            with pytest.raises(Exception, match="foo"):
                future.result()

    def test_start_no_started_call(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        async def taskfunc(*, task_status: TaskStatus) -> None:
            pass

        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            with pytest.raises(RuntimeError, match="Task exited"):
                portal.start_task(taskfunc)

    def test_start_started_twice(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        async def taskfunc(*, task_status: TaskStatus[int]) -> None:
            task_status.started(1)
            task_status.started(2)

        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            future, value = portal.start_task(taskfunc)
            assert value == 1
            with pytest.raises(
                RuntimeError, match="called 'started' twice on the same task status"
            ):
                future.result()

    def test_start_with_name(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        async def taskfunc(*, task_status: TaskStatus[str | None]) -> None:
            task_status.started(get_current_task().name)

        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            _future, start_value = portal.start_task(taskfunc, name="testname")
            assert start_value == "testname"

    def test_contextvar_propagation_sync(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        var = ContextVar("var", default=1)
        var.set(6)
        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            propagated_value = portal.call(var.get)

        assert propagated_value == 6

    def test_contextvar_propagation_async(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        var = ContextVar("var", default=1)
        var.set(6)

        async def get_var() -> int:
            await checkpoint()
            return var.get()

        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            propagated_value = portal.call(get_var)

        assert propagated_value == 6

    @pytest.mark.parametrize("anyio_backend", asyncio_params)
    async def test_asyncio_run_sync_called(self, caplog: LogCaptureFixture) -> None:
        """Regression test for #357."""

        async def in_loop() -> None:
            raise CancelledError

        async with BlockingPortal() as portal:
            await to_thread.run_sync(portal.start_task_soon, in_loop)

        assert not caplog.text

    @pytest.mark.skip("This test is known to hang often on CI")
    def test_raise_baseexception_from_task(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        """
        Test that when a task raises a BaseException, it does not trigger additional
        exceptions when trying to close the portal.
        """

        async def raise_baseexception() -> None:
            assert threading.current_thread().daemon
            raise BaseException("fatal error")

        with start_blocking_portal(anyio_backend_name, anyio_backend_options) as portal:
            with pytest.raises(BaseException, match="fatal error") as exc:
                portal.call(raise_baseexception)

            assert exc.value.__context__ is None

    @pytest.mark.parametrize("portal_backend_name", get_available_backends())
    @pytest.mark.usefixtures("deactivate_blockbuster")
    async def test_from_async(
        self, anyio_backend_name: str, portal_backend_name: str
    ) -> None:
        """
        Test that portals don't deadlock when started/used from async code.

        Note: This test will deadlock if there is a regression. A deadlock should be
        treated as a failure. See also
        https://github.com/agronholm/anyio/pull/524#discussion_r1183080886.

        """
        with start_blocking_portal(portal_backend_name) as portal:
            portal.call(checkpoint)

    async def test_cancel_portal_future(self) -> None:
        """Regression test for #575."""
        event = Event()

        def sync_thread() -> None:
            fs = [portal.start_task_soon(sleep, math.inf)]
            from_thread.run_sync(event.set)
            _done, not_done = futures.wait(
                fs, timeout=5, return_when=futures.FIRST_COMPLETED
            )
            assert not not_done

        async with from_thread.BlockingPortal() as portal:
            async with create_task_group() as tg:
                tg.start_soon(to_thread.run_sync, sync_thread)
                # Ensure thread has time to start the task
                await event.wait()
                await portal.stop(cancel_remaining=True)


class TestBlockingPortalProvider:
    def test_exception_passed_to_portal_cm(
        self, anyio_backend_name: str, anyio_backend_options: dict[str, Any]
    ) -> None:
        provider = BlockingPortalProvider(anyio_backend_name, anyio_backend_options)
        with pytest.raises(RuntimeError, match="boom"):
            with provider as portal:
                future = portal.start_task_soon(sleep, 10)
                portal.call(wait_all_tasks_blocked)
                raise RuntimeError("boom")

        assert future.cancelled()
