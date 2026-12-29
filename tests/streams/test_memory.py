from __future__ import annotations

import gc
from contextlib import suppress
from typing import TYPE_CHECKING, NoReturn

import pytest

from anyio import (
    BrokenResourceError,
    CancelScope,
    ClosedResourceError,
    EndOfStream,
    WouldBlock,
    create_memory_object_stream,
    create_task_group,
    get_cancelled_exc_class,
    wait_all_tasks_blocked,
)
from anyio.lowlevel import checkpoint
from anyio.streams.memory import (
    MemoryObjectReceiveStream,
    MemoryObjectSendStream,
    _MemoryObjectItemReceiver,
)

from ..conftest import asyncio_params

if TYPE_CHECKING:
    from anyio.abc import ObjectReceiveStream, ObjectSendStream, TaskStatus


def test_invalid_max_buffer() -> None:
    pytest.raises(ValueError, create_memory_object_stream, 1.0).match(
        "max_buffer_size must be either an integer or math.inf"
    )


def test_negative_max_buffer() -> None:
    pytest.raises(ValueError, create_memory_object_stream, -1).match(
        "max_buffer_size cannot be negative"
    )


async def test_receive_then_send() -> None:
    async def receiver() -> None:
        received_objects.append(await receive.receive())
        received_objects.append(await receive.receive())

    send, receive = create_memory_object_stream[str](0)
    received_objects: list[str] = []
    async with send, receive, create_task_group() as tg:
        tg.start_soon(receiver)
        await wait_all_tasks_blocked()
        await send.send("hello")
        await send.send("anyio")

    assert received_objects == ["hello", "anyio"]


async def test_receive_then_send_nowait() -> None:
    async def receiver() -> None:
        received_objects.append(await receive.receive())

    send, receive = create_memory_object_stream[str](0)
    received_objects: list[str] = []
    async with send, receive, create_task_group() as tg:
        tg.start_soon(receiver)
        tg.start_soon(receiver)
        await wait_all_tasks_blocked()
        send.send_nowait("hello")
        send.send_nowait("anyio")

    assert sorted(received_objects, reverse=True) == ["hello", "anyio"]


async def test_send_then_receive_nowait() -> None:
    send, receive = create_memory_object_stream[str](0)
    async with send, receive, create_task_group() as tg:
        tg.start_soon(send.send, "hello")
        await wait_all_tasks_blocked()
        assert receive.receive_nowait() == "hello"


async def test_send_is_unblocked_after_receive_nowait() -> None:
    send, receive = create_memory_object_stream[str](1)
    send.send_nowait("hello")
    with send, receive:
        async with create_task_group() as tg:
            tg.start_soon(send.send, "anyio")
            await wait_all_tasks_blocked()
            assert receive.receive_nowait() == "hello"

        assert receive.receive_nowait() == "anyio"


async def test_send_nowait_then_receive_nowait() -> None:
    send, receive = create_memory_object_stream[str](2)
    with send, receive:
        send.send_nowait("hello")
        send.send_nowait("anyio")
        assert receive.receive_nowait() == "hello"
        assert receive.receive_nowait() == "anyio"


async def test_iterate() -> None:
    async def receiver() -> None:
        received_objects.extend([item async for item in receive])

    send, receive = create_memory_object_stream[str]()
    received_objects: list[str] = []
    async with send, receive, create_task_group() as tg:
        tg.start_soon(receiver)
        await send.send("hello")
        await send.send("anyio")
        await send.aclose()

    assert received_objects == ["hello", "anyio"]


async def test_receive_send_closed_send_stream() -> None:
    send, receive = create_memory_object_stream[None]()
    await send.aclose()
    with receive:
        with pytest.raises(EndOfStream):
            receive.receive_nowait()

        with pytest.raises(ClosedResourceError):
            await send.send(None)


async def test_receive_send_closed_receive_stream() -> None:
    send, receive = create_memory_object_stream[None]()
    await receive.aclose()
    with send:
        with pytest.raises(ClosedResourceError):
            receive.receive_nowait()

        with pytest.raises(BrokenResourceError):
            await send.send(None)


async def test_close_receive_clone_while_receiving() -> None:
    send, receive1 = create_memory_object_stream[str](1)
    receive2 = receive1.clone()
    with send, receive2:
        with pytest.RaisesGroup(ClosedResourceError):
            async with create_task_group() as tg:
                tg.start_soon(receive1.receive)
                await wait_all_tasks_blocked()
                # Send before the woken receiver task gets a chance to run
                receive1.close()
                send.send_nowait("hello")

        assert receive2.receive_nowait() == "hello"


async def test_close_send_clone_while_sending() -> None:
    send1, receive = create_memory_object_stream[str]()
    send2 = send1.clone()
    with send1, send2, receive:
        with pytest.RaisesGroup(ClosedResourceError):
            async with create_task_group() as tg:
                tg.start_soon(send1.send, "withdrawn")
                await wait_all_tasks_blocked()
                send1.close()
                with pytest.raises(WouldBlock):
                    receive.receive_nowait()

        async with create_task_group() as tg:
            tg.start_soon(send2.send, "hello")
            assert await receive.receive() == "hello"


async def test_cancel_receive() -> None:
    send, receive = create_memory_object_stream[str]()
    with send, receive:
        async with create_task_group() as tg:
            tg.start_soon(receive.receive)
            await wait_all_tasks_blocked()
            tg.cancel_scope.cancel()

        with pytest.raises(WouldBlock):
            send.send_nowait("hello")


async def test_cancel_send() -> None:
    send, receive = create_memory_object_stream[str]()
    with send, receive:
        async with create_task_group() as tg:
            tg.start_soon(send.send, "hello")
            await wait_all_tasks_blocked()
            tg.cancel_scope.cancel()

        with pytest.raises(WouldBlock):
            receive.receive_nowait()


async def test_clone() -> None:
    send1, receive1 = create_memory_object_stream[str](1)
    send2 = send1.clone()
    receive2 = receive1.clone()
    await send1.aclose()
    await receive1.aclose()
    with send2, receive2:
        send2.send_nowait("hello")
        assert receive2.receive_nowait() == "hello"


async def test_clone_closed() -> None:
    send, receive = create_memory_object_stream[NoReturn](1)
    await send.aclose()
    await receive.aclose()
    pytest.raises(ClosedResourceError, send.clone)
    pytest.raises(ClosedResourceError, receive.clone)


async def test_close_send_while_receiving() -> None:
    send, receive = create_memory_object_stream[NoReturn](1)
    with send, receive, pytest.RaisesGroup(EndOfStream):
        async with create_task_group() as tg:
            tg.start_soon(receive.receive)
            await wait_all_tasks_blocked()
            await send.aclose()


async def test_close_send_while_sending() -> None:
    send, receive = create_memory_object_stream[None]()
    with receive, pytest.RaisesGroup(ClosedResourceError, EndOfStream):
        async with create_task_group() as tg:
            tg.start_soon(send.send, None)
            await wait_all_tasks_blocked()
            send.close()
            receive.receive_nowait()


async def test_close_receive_while_receiving() -> None:
    send, receive = create_memory_object_stream[NoReturn](1)
    with send, pytest.RaisesGroup(ClosedResourceError):
        async with create_task_group() as tg:
            tg.start_soon(receive.receive)
            await wait_all_tasks_blocked()
            await receive.aclose()


async def test_close_receive_while_sending() -> None:
    # We send None here as a regression test for #731
    send, receive = create_memory_object_stream[None](0)
    with send, pytest.RaisesGroup(BrokenResourceError):
        async with create_task_group() as tg:
            tg.start_soon(send.send, None)
            await wait_all_tasks_blocked()
            await receive.aclose()


async def test_close_send_after_item_received() -> None:
    send, receive = create_memory_object_stream[None]()
    with receive:
        async with create_task_group() as tg:
            tg.start_soon(send.send, None)
            await wait_all_tasks_blocked()
            # Close before the woken sender task gets a chance to run
            assert receive.receive_nowait() is None
            send.close()


async def test_close_receive_after_item_sent() -> None:
    received: list[str] = []

    async def receiver() -> None:
        received.append(await receive.receive())

    send, receive = create_memory_object_stream[str]()
    with send:
        async with create_task_group() as tg:
            tg.start_soon(receiver)
            await wait_all_tasks_blocked()
            # Close before the woken receiver task gets a chance to run
            send.send_nowait("hello")
            receive.close()

    assert received == ["hello"]


async def test_receive_after_send_closed() -> None:
    send, receive = create_memory_object_stream[str](1)
    with receive:
        await send.send("hello")
        await send.aclose()
        assert await receive.receive() == "hello"


async def test_receive_when_cancelled() -> None:
    """
    Test that calling receive() in a cancelled scope prevents it from going through with
    the operation.

    """
    send, receive = create_memory_object_stream[str]()
    async with send, receive, create_task_group() as tg:
        tg.start_soon(send.send, "hello")
        await wait_all_tasks_blocked()
        tg.start_soon(send.send, "world")
        await wait_all_tasks_blocked()

        with CancelScope() as scope:
            scope.cancel()
            await receive.receive()

        assert await receive.receive() == "hello"
        assert await receive.receive() == "world"


async def test_send_when_cancelled() -> None:
    """
    Test that calling send() in a cancelled scope prevents it from going through with
    the operation.

    """

    async def receiver() -> None:
        received.append(await receive.receive())

    received: list[str] = []
    send, receive = create_memory_object_stream[str]()
    async with send, receive, create_task_group() as tg:
        tg.start_soon(receiver)
        with CancelScope() as scope:
            scope.cancel()
            await send.send("hello")

        await send.send("world")

    assert received == ["world"]


async def test_cancel_during_receive() -> None:
    """
    Test that cancelling a pending receive() operation does not cause an item in the
    stream to be lost.

    """

    async def scoped_receiver(task_status: TaskStatus[CancelScope]) -> None:
        with CancelScope() as cancel_scope:
            task_status.started(cancel_scope)
            received.append(await receive.receive())

        assert cancel_scope.cancel_called

    received: list[str] = []
    send, receive = create_memory_object_stream[str]()
    with send, receive:
        async with create_task_group() as tg:
            receiver_scope = await tg.start(scoped_receiver)
            await wait_all_tasks_blocked()
            send.send_nowait("hello")
            receiver_scope.cancel()

    assert received == ["hello"]


async def test_cancel_during_receive_buffered() -> None:
    """
    Test that sending an item to a memory object stream when the receiver that is next
    in line has been cancelled will not result in the item being lost.
    """

    async def scoped_receiver(
        receive: MemoryObjectReceiveStream[str], task_status: TaskStatus[CancelScope]
    ) -> None:
        with CancelScope() as cancel_scope:
            task_status.started(cancel_scope)
            await receive.receive()

    send, receive = create_memory_object_stream[str](1)
    with send, receive:
        async with create_task_group() as tg:
            cancel_scope = await tg.start(scoped_receiver, receive)
            await wait_all_tasks_blocked()
            cancel_scope.cancel()
            send.send_nowait("item")

        # Since the item was not sent to the cancelled task, it should be available here
        assert receive.receive_nowait() == "item"


async def test_cancel_during_send() -> None:
    """
    Test that receiving from a memory object stream when the sender that is next in
    line has been cancelled does not consume the item of that sender.

    """

    async def scoped_sender(task_status: TaskStatus[CancelScope]) -> None:
        with CancelScope() as cancel_scope:
            task_status.started(cancel_scope)
            await send.send("item")

        assert cancel_scope.cancel_called

    send, receive = create_memory_object_stream[str]()
    with send, receive:
        async with create_task_group() as tg:
            sender_scope = await tg.start(scoped_sender)
            await wait_all_tasks_blocked()
            sender_scope.cancel()
            with pytest.raises(WouldBlock):
                receive.receive_nowait()


async def test_cancel_during_send_buffered() -> None:
    """
    Test that receiving from a full memory object stream when the sender that is next
    in line has been cancelled does not move the item of that sender to the buffer.

    """

    async def scoped_sender(task_status: TaskStatus[CancelScope]) -> None:
        with CancelScope() as cancel_scope:
            task_status.started(cancel_scope)
            await send.send("cancelled")

    send, receive = create_memory_object_stream[str](1)
    with send, receive:
        send.send_nowait("first")
        async with create_task_group() as tg:
            sender_scope = await tg.start(scoped_sender)
            await wait_all_tasks_blocked()
            sender_scope.cancel()
            assert receive.receive_nowait() == "first"

        with pytest.raises(WouldBlock):
            receive.receive_nowait()


@pytest.mark.parametrize("max_buffer_size", [0, 1, 3])
async def test_cancel_during_send_live_sender_behind(max_buffer_size: int) -> None:
    """
    Test that receiving skips a cancelled sender but still takes the item of a live
    sender queued behind it, exactly once.

    """

    async def scoped_sender(task_status: TaskStatus[CancelScope]) -> None:
        with CancelScope() as cancel_scope:
            task_status.started(cancel_scope)
            try:
                await send.send("cancelled")
            except get_cancelled_exc_class():
                cancelled.append(True)
                raise

    async def live_sender() -> None:
        await send.send("live")
        sent.append(True)

    cancelled: list[bool] = []
    sent: list[bool] = []
    received: list[str] = []
    send, receive = create_memory_object_stream[str](max_buffer_size)
    with send, receive:
        for _ in range(max_buffer_size):
            send.send_nowait("first")

        async with create_task_group() as tg:
            sender_scope = await tg.start(scoped_sender)
            tg.start_soon(live_sender)
            await wait_all_tasks_blocked()
            assert send.statistics().tasks_waiting_send == 2
            sender_scope.cancel()
            received.extend(
                receive.receive_nowait() for _ in range(max_buffer_size + 1)
            )

            # Checked inside the task group so that a wrong pick fails here instead
            # of leaving the live sender waiting forever
            assert received == ["first"] * max_buffer_size + ["live"]

        assert cancelled == [True]
        assert sent == [True]
        assert send.statistics().tasks_waiting_send == 0
        with pytest.raises(WouldBlock):
            receive.receive_nowait()


async def test_cancel_during_send_shield_restored() -> None:
    """
    Test that if receive_nowait() is called while the cancellation of the sender that
    is next in line is pending, and the sender's shield is then restored, its item is
    either received and sent, or not received and the sender is cancelled (but never
    both or neither).

    """

    async def shielded_sender() -> None:
        with shield_scope:
            try:
                await send.send("item")
            except get_cancelled_exc_class():
                outcome.append("cancelled")
                raise

            outcome.append("sent")

    outcome: list[str] = []
    received: list[str] = []
    shield_scope = CancelScope(shield=True)
    send, receive = create_memory_object_stream[str]()
    with send, receive:
        with CancelScope() as outer_scope:
            async with create_task_group() as tg:
                tg.start_soon(shielded_sender)
                await wait_all_tasks_blocked()
                outer_scope.cancel()
                shield_scope.shield = False
                with pytest.raises(WouldBlock):
                    receive.receive_nowait()

                shield_scope.shield = True
                try:
                    # Receive once right away and, if that finds nothing, again once
                    # the sender has had a chance to react
                    with suppress(WouldBlock):
                        received.append(receive.receive_nowait())

                    with CancelScope(shield=True):
                        await wait_all_tasks_blocked()
                        if not received:
                            with suppress(WouldBlock):
                                received.append(receive.receive_nowait())

                        await wait_all_tasks_blocked()

                    assert (received, outcome) in [
                        (["item"], ["sent"]),
                        ([], ["cancelled"]),
                    ]
                finally:
                    # Lets a stranded sender be cancelled instead of hanging the test
                    shield_scope.shield = False


async def test_cancel_during_send_polling_receiver() -> None:
    """
    Test that a receiver polling with receive_nowait() does not keep a sender with a
    pending cancellation from being cancelled.

    """

    async def sender() -> None:
        with shield_scope:
            try:
                await send.send("item")
            except get_cancelled_exc_class():
                cancelled.append(True)
                raise

    cancelled: list[bool] = []
    shield_scope = CancelScope(shield=True)
    send, receive = create_memory_object_stream[str]()
    with send, receive:
        with CancelScope() as outer_scope:
            async with create_task_group() as tg:
                tg.start_soon(sender)
                await wait_all_tasks_blocked()
                outer_scope.cancel()
                shield_scope.shield = False
                with CancelScope(shield=True):
                    for _ in range(5):
                        with suppress(WouldBlock):
                            receive.receive_nowait()

                        await checkpoint()

                    assert cancelled == [True]


async def test_close_receive_after_send() -> None:
    async def send() -> None:
        async with send_stream:
            await send_stream.send("test")

    async def receive() -> None:
        async with receive_stream:
            assert await receive_stream.receive() == "test"

    send_stream, receive_stream = create_memory_object_stream[str]()
    async with send_stream, receive_stream, create_task_group() as tg:
        tg.start_soon(send)
        tg.start_soon(receive)


async def test_statistics() -> None:
    send_stream, receive_stream = create_memory_object_stream[None](1)
    with send_stream, receive_stream:
        streams: list[
            MemoryObjectReceiveStream[None] | MemoryObjectSendStream[None]
        ] = [
            send_stream,
            receive_stream,
        ]
        for stream in streams:
            statistics = stream.statistics()
            assert statistics.max_buffer_size == 1
            assert statistics.current_buffer_used == 0
            assert statistics.open_send_streams == 1
            assert statistics.open_receive_streams == 1
            assert statistics.tasks_waiting_send == 0
            assert statistics.tasks_waiting_receive == 0

        for stream in streams:
            async with create_task_group() as tg:
                # Test tasks_waiting_send
                send_stream.send_nowait(None)
                assert stream.statistics().current_buffer_used == 1
                tg.start_soon(send_stream.send, None)
                await wait_all_tasks_blocked()
                assert stream.statistics().current_buffer_used == 1
                assert stream.statistics().tasks_waiting_send == 1
                receive_stream.receive_nowait()
                assert stream.statistics().current_buffer_used == 1
                assert stream.statistics().tasks_waiting_send == 0
                receive_stream.receive_nowait()
                assert stream.statistics().current_buffer_used == 0

                # Test tasks_waiting_receive
                tg.start_soon(receive_stream.receive)
                await wait_all_tasks_blocked()
                assert stream.statistics().tasks_waiting_receive == 1
                send_stream.send_nowait(None)
                assert stream.statistics().tasks_waiting_receive == 0

            async with create_task_group() as tg:
                # Test tasks_waiting_send
                send_stream.send_nowait(None)
                assert stream.statistics().tasks_waiting_send == 0
                for _ in range(3):
                    tg.start_soon(send_stream.send, None)

                await wait_all_tasks_blocked()
                assert stream.statistics().tasks_waiting_send == 3
                for i in range(2, -1, -1):
                    receive_stream.receive_nowait()
                    assert stream.statistics().tasks_waiting_send == i

                receive_stream.receive_nowait()

            assert stream.statistics().current_buffer_used == 0
            assert stream.statistics().tasks_waiting_send == 0
            assert stream.statistics().tasks_waiting_receive == 0


async def test_sync_close() -> None:
    send_stream, receive_stream = create_memory_object_stream[None](1)
    with send_stream, receive_stream:
        pass

    with pytest.raises(ClosedResourceError):
        send_stream.send_nowait(None)

    with pytest.raises(ClosedResourceError):
        receive_stream.receive_nowait()


async def test_type_variance() -> None:
    """
    This test does not do anything at run time, but since the test suite is also checked
    with a static type checker, it ensures that the memory object stream
    co/contravariance works as intended. If it doesn't, one or both of the following
    reassignments will trip the type checker.

    """
    send, receive = create_memory_object_stream[float]()
    with send, receive:
        receive1: MemoryObjectReceiveStream[complex] = receive  # noqa: F841
        receive2: ObjectReceiveStream[complex] = receive  # noqa: F841
        send1: MemoryObjectSendStream[int] = send  # noqa: F841
        send2: ObjectSendStream[int] = send  # noqa: F841


async def test_deprecated_item_type_parameter() -> None:
    with pytest.warns(DeprecationWarning, match="item_type argument has been "):
        send, receive = create_memory_object_stream(item_type=int)  # type: ignore[var-annotated]

        send.close()
        receive.close()


async def test_not_closed_warning() -> None:
    send, receive = create_memory_object_stream[int]()

    with pytest.warns(
        ResourceWarning, match="Unclosed <MemoryObjectSendStream at [0-9a-f]+>"
    ):
        del send
        gc.collect()

    with pytest.warns(
        ResourceWarning, match="Unclosed <MemoryObjectReceiveStream at [0-9a-f]+>"
    ):
        del receive
        gc.collect()


@pytest.mark.parametrize("anyio_backend", asyncio_params)
async def test_send_to_natively_cancelled_receiver() -> None:
    """
    Test that if a task waiting on receive.receive() is cancelled and then another
    task sends an item, said item is not delivered to the task with a pending
    cancellation, but rather to the next one in line.

    """
    from asyncio import CancelledError, create_task

    send, receive = create_memory_object_stream[str](1)
    with send, receive:
        receive_task = create_task(receive.receive())
        await wait_all_tasks_blocked()  # ensure that the task is waiting to receive
        receive_task.cancel()
        send.send_nowait("hello")
        with pytest.raises(CancelledError):
            await receive_task

        assert receive.receive_nowait() == "hello"


async def test_memory_object_item_receiver_repr() -> None:
    """
    Test the repr of `MemoryObjectItemReceiver`.
    Since when `item` is not set, the default dataclass repr raises an AttributeError.
    """
    receiver = _MemoryObjectItemReceiver[str]()

    assert str(receiver) is not None
    receiver_repr = repr(receiver)
    assert "item=None" in receiver_repr

    assert str(receiver) is not None
    receiver.item = "test_item"
    receiver_repr = repr(receiver)
    assert "item='test_item'" in receiver_repr
