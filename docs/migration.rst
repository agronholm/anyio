Migrating from asyncio
======================

.. py:currentmodule:: anyio

AnyIO runs on top of asyncio, but it replaces asyncio's unstructured primitives with
structured, backend-neutral ones. This guide covers the most common translation
patterns for libraries that already use asyncio and want to run on both asyncio and
Trio.

The short version:

============================  =============================================
asyncio                       AnyIO
============================  =============================================
``asyncio.create_task()``     ``TaskGroup.start_soon()``
``asyncio.gather()``          a task group
``asyncio.wait_for()``        :func:`fail_after` / :func:`move_on_after`
``asyncio.sleep()``           :func:`sleep`
``asyncio.Lock()``            :class:`Lock`
``asyncio.Semaphore()``       :class:`Semaphore`
``asyncio.Condition()``       :class:`Condition`
``asyncio.Event()``           :class:`Event`
``asyncio.Queue()``           :func:`create_memory_object_stream`
``asyncio.to_thread()``       :func:`~anyio.to_thread.run_sync`
``asyncio.Protocol``          :class:`~anyio.abc.ByteStream`
============================  =============================================

Orphan tasks and structured concurrency
---------------------------------------

``asyncio.create_task()`` starts a task that nobody owns. If it raises, the exception
is only reported when the task is awaited or garbage collected, and if the surrounding
function exits the task keeps running. AnyIO replaces this with a task group: the
``async with`` block does not exit until every child task has finished, and an
exception in a child cancels its siblings and is raised from the block as an
exception group.

Consider a background poller that is cancelled when the main work finishes::

    async def main():
        task = asyncio.create_task(poll())
        try:
            await do_work()
        finally:
            task.cancel()
            await task

With AnyIO, the task group owns the task and cancels it when the block exits::

    async def main():
        async with anyio.create_task_group() as tg:
            tg.start_soon(poll)
            await do_work()
            tg.cancel_scope.cancel()

``start_soon()`` returns no task object. To collect a result, write it to a variable
from the child, send it through a memory object stream, or use a future from the
threading layer. If you only need to wait for a fixed set of independent operations,
replace ``asyncio.gather()`` with a task group and let the results be stored by the
child functions.

Since a task group always waits for its children, a task that should outlive the
current function belongs at a higher level of the call stack, or in an
`anyio.from_thread.BlockingPortal` when it must cross a thread boundary. Do not
"detach" a task by keeping a reference to the task object; that recreates the orphan
task problem AnyIO is designed to avoid.

Transports and protocols
------------------------

asyncio's transport/protocol API is callback based: a ``Protocol`` receives
``connection_made()``, ``data_received()`` and ``connection_lost()`` callbacks, and a
``Transport`` sends data. AnyIO exposes streams instead. A stream has ``send()``,
``receive()`` and ``aclose()`` methods and is read sequentially, which makes the
control flow explicit.

An asyncio echo client might look like this::

    class EchoProtocol(asyncio.Protocol):
        def connection_made(self, transport):
            self.transport = transport
            self.transport.write(b"hello")

        def data_received(self, data):
            print(data)
            self.transport.close()

    loop = asyncio.get_running_loop()
    await loop.create_connection(EchoProtocol, "example.com", 7)

The AnyIO version uses :func:`connect_tcp`::

    stream = await anyio.connect_tcp("example.com", 7)
    await stream.send(b"hello")
    print(await stream.receive())
    await stream.aclose()

For a protocol that continuously reads and writes, start two tasks in a task group:
one loops over ``receive()`` and one calls ``send()``. For TLS, wrap the stream with
:meth:`anyio.streams.tls.TLSStream.wrap`; for a Unix socket, use
:func:`connect_unix`. The stream interfaces are declared in :class:`~anyio.abc.ByteStream`
and :class:`~anyio.abc.SocketStream`.

Queues
------

:class:`asyncio.Queue` combines the producer and consumer ends in one object and has
an unbounded buffer by default. AnyIO uses memory object streams: a pair of endpoints
with an explicit buffer size.

An asyncio queue::

    queue = asyncio.Queue()
    await queue.put(item)
    item = await queue.get()

The AnyIO equivalent::

    send, receive = anyio.create_memory_object_stream[str](max_buffer_size=0)
    await send.send(item)
    item = await receive.receive()

``max_buffer_size=0`` means a rendezvous: ``send()`` waits until a receiver calls
``receive()``. Use a positive number to buffer, or ``math.inf`` for an unbounded
stream. Call ``send.aclose()`` when no more items will be produced; a receiver then
gets :exc:`~anyio.EndOfStream` once the buffer is drained. If the receiver closes
first, the sender gets :exc:`~anyio.BrokenResourceError`. Use ``send.clone()`` when
several producers share one stream, and ``receive.clone()`` for several consumers.

Lack of ``Event.clear()``
-------------------------

AnyIO's :class:`Event` has no ``clear()`` method, unlike :class:`asyncio.Event`. This
is deliberate: clearing an event is racy, because a task that is about to wait can
miss the transition and wait for the next ``set()``. The replacement is to create a
new event instead of reusing an old one::

    event = anyio.Event()
    ...
    event = anyio.Event()  # replace the event instead of clearing it

If many tasks wait on the same event, keep the event object in a shared location and
replace it after it has been set and its waiters have observed it. Tasks that already
captured the old object are woken by its ``set()``; new waiters wait on the new
object.

For repeated notifications, a memory object stream is usually a better fit::

    send, receive = anyio.create_memory_object_stream[None](max_buffer_size=0)

    async def notifier():
        while True:
            await anyio.sleep(1)
            await send.send(None)

    async def worker():
        async for _ in receive:
            await do_one_unit_of_work()

Each ``send()`` wakes exactly one ``receive()``, so no notification is lost to a
clear/set race. For a condition that many tasks must observe at once, use
:class:`Condition` and notify all waiters.

Migrating from AnyIO 3 to AnyIO 4
=================================

.. py:currentmodule:: anyio

The non-standard exception group class was removed
--------------------------------------------------

AnyIO 3 had its own ``ExceptionGroup`` class which predated the :pep:`654` exception
group classes. This class has now been removed in favor of the built-in
:exc:`BaseExceptionGroup` and :exc:`ExceptionGroup` classes. If your code was either
raising the old ``ExceptionGroup`` exception or catching it, you need to make the switch
to these standard classes. Otherwise you can ignore this part.

The only difference between :exc:`BaseExceptionGroup` and :exc:`ExceptionGroup` is that
the latter can only contain exceptions derived from :exc:`Exception`, and likewise can
be caught with ``except Exception:``.

Task groups now wrap single exceptions in groups
------------------------------------------------

The most prominent backwards incompatible change in AnyIO 4 was that task groups now
always raise exception groups when either the host task or any child tasks raise an
exception (other than a cancellation exception). Previously, an exception group was only
raised when more than one exception needed to be raised from the task group. The
practical consequence is that if your code previously expected to catch a specific kind
of exception falling out of a task group, you now need to switch to the ``except*``
syntax.

So, if you had code like this::

    try:
        await function_using_a_taskgroup()
    except ValueError as exc:
        ...

The equivalent would look almost the same::

    try:
        await function_using_a_taskgroup()
    except* ValueError as excgrp:
        # Note: excgrp is an ExceptionGroup now!
        ...

This difference often comes up in test suites too. For example, if you had this before
in a pytest-based test suite::

    with pytest.raises(ValueError):
        await function_using_a_taskgroup()

You now need to change it to::

    with pytest.raises(ExceptionGroup) as exc:
        await function_using_a_taskgroup()

    assert len(exc.value.exceptions) == 1
    assert isinstance(exc.value.exceptions[0], ValueError)

If you need to stay compatible with both AnyIO 3 and 4, you can use the following
compatibility code to "collapse" single-exception groups by unwrapping them:

.. literalinclude:: snippets/migration/collapse_excgroups.py

Syntax for type annotated memory object streams has changed
-----------------------------------------------------------

Where previously, creating type annotated memory object streams worked by passing the
desired type as the second argument::

    send, receive = create_memory_object_stream(100, int)

In 4.0, :class:`create_memory_object_stream() <create_memory_object_stream>` is a class
masquerading as a function, so you need to parametrize it::

    send, receive = create_memory_object_stream[int](100)

If you didn't parametrize your memory object streams before, then you don't need to make
any changes in this regard.

Event loop factories instead of event loop policies
----------------------------------------------------

If you're using a custom asyncio event loop policy with :func:`run`, you need to switch
to passing an *event loop factory*, that is, a callable that returns a new event loop.

Using uvloop_ as an example, code like the following::

    anyio.run(main, backend_options={"event_loop_policy": uvloop.EventLoopPolicy()})

should be converted into::

    anyio.run(main, backend_options={"loop_factory": uvloop.new_event_loop})

Make sure not to actually call the factory function!

.. _uvloop: https://github.com/MagicStack/uvloop

Migrating from AnyIO 2 to AnyIO 3
=================================

AnyIO 3 changed some functions and methods in a way that needs some adaptation in your
code. All deprecated functions and methods will be removed in AnyIO 4.

Asynchronous functions converted to synchronous
-----------------------------------------------

AnyIO 3 changed several previously asynchronous functions and methods into regular ones
for two reasons:

#. to better serve use cases where synchronous callbacks are used by third party
   libraries
#. to better match the API of Trio_

The following functions and methods were changed:

* :func:`current_time`
* :func:`current_effective_deadline`
* :meth:`CancelScope.cancel() <.CancelScope.cancel>`
* :meth:`CapacityLimiter.acquire_nowait`
* :meth:`CapacityLimiter.acquire_on_behalf_of_nowait`
* :meth:`Condition.release`
* :meth:`Event.set`
* :func:`get_current_task`
* :func:`get_running_tasks`
* :meth:`Lock.release`
* :meth:`MemoryObjectReceiveStream.receive_nowait()
  <.streams.memory.MemoryObjectReceiveStream.receive_nowait>`
* :meth:`MemoryObjectSendStream.send_nowait()
  <.streams.memory.MemoryObjectSendStream.send_nowait>`
* :func:`open_signal_receiver`
* :meth:`Semaphore.release`

When migrating to AnyIO 3, simply remove the ``await`` from each call to these.

.. note:: For backwards compatibility reasons, :func:`current_time`,
   :func:`current_effective_deadline` and :func:`get_running_tasks` return objects which
   are awaitable versions of their original types (:class:`float` and :class:`list`,
   respectively). These awaitable versions are subclasses of the original types so they
   should behave as their originals, but if you absolutely need the pristine original
   types, you can either use ``maybe_async`` or ``float()`` / ``list()`` on the returned
   value as appropriate.

The following async context managers changed to regular context managers:

* :func:`fail_after`
* :func:`move_on_after`
* ``open_cancel_scope()`` (now just ``CancelScope()``)

When migrating, just change ``async with`` into a plain ``with``.

With the exception of
:meth:`MemoryObjectReceiveStream.receive_nowait()
<.streams.memory.MemoryObjectReceiveStream.receive_nowait>`,
all of them can still be used like before – they will raise :exc:`DeprecationWarning`
when used this way on AnyIO 3, however.

If you're writing a library that needs to be compatible with both major releases, you
will need to use the compatibility functions added in AnyIO 2.2: ``maybe_async()`` and
``maybe_async_cm()``. These will let you safely use functions/methods and context
managers (respectively) regardless of which major release is currently installed.

Example 1 – setting an event::

    from anyio.abc import Event
    from anyio import maybe_async


    async def foo(event: Event):
        await maybe_async(event.set())
        ...

Example 2 – opening a cancel scope::

    from anyio import CancelScope, maybe_async_cm

    async def foo():
        async with maybe_async_cm(CancelScope()) as scope:
            ...

.. _Trio: https://github.com/python-trio/trio

Starting tasks
--------------

The ``TaskGroup.spawn()`` coroutine method has been deprecated in favor of the
synchronous method :meth:`.TaskGroup.start_soon` (which mirrors ``start_soon()`` in
Trio's nurseries). If you're fully migrating to AnyIO 3, simply switch to calling the
new method (and remove the ``await``).

If your code needs to work with both AnyIO 2 and 3, you can keep using
``TaskGroup.spawn()`` (until AnyIO 4) and suppress the deprecation warning::

    import warnings

    async def foo():
        async with create_task_group() as tg:
            with warnings.catch_warnings():
                await tg.spawn(otherfunc)

Blocking portal changes
-----------------------

AnyIO now **requires** :func:`.from_thread.start_blocking_portal` to be used as a
context manager:

.. literalinclude:: snippets/migration/blocking_portal_context_manager.py

As with ``TaskGroup.spawn()``, the ``BlockingPortal.spawn_task()`` method has also been
renamed to :meth:`~from_thread.BlockingPortal.start_task_soon`, so as to be consistent
with task groups.

The ``create_blocking_portal()`` factory function was also deprecated in favor of
instantiating :class:`~from_thread.BlockingPortal` directly.

For code requiring cross compatibility, catching the deprecation warning (as above)
should work.

Synchronization primitives
--------------------------

Synchronization primitive factories (``create_event()`` etc.) were deprecated in favor
of instantiating the classes directly. So convert code like this::

    from anyio import create_event

    async def main():
        event = create_event()

into this:

.. literalinclude:: snippets/migration/instantiate_event.py

or, if you need to work with both AnyIO 2 and 3::

    try:
        from anyio import Event
        create_event = Event
    except ImportError:
        from anyio import create_event
        from anyio.abc import Event

    async def foo() -> Event:
        return create_event()

Threading functions moved
-------------------------

Threading functions were restructured to submodules, following the example of Trio:

* ``current_default_worker_thread_limiter`` →
  :func:`.to_thread.current_default_thread_limiter`
  (NOTE: the function was renamed too!)
* ``run_sync_in_worker_thread()`` → :func:`.to_thread.run_sync`
* ``run_async_from_thread()`` → :func:`.from_thread.run`
* ``run_sync_from_thread()`` → :func:`.from_thread.run_sync`

The old versions are still in place but emit deprecation warnings when called.
