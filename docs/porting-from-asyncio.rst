Porting asyncio code to AnyIO
=============================

.. py:currentmodule:: anyio

AnyIO provides a common interface for asyncio_ and Trio_.  For applications that
already use asyncio, porting to AnyIO is usually a gradual process: replace the
low-level primitives that tie the code to a particular event loop, while leaving
ordinary coroutine code untouched.

This guide covers the most common migration points.  It is not a complete
description of the AnyIO API; see the rest of this manual for that.

.. _asyncio: https://docs.python.org/3/library/asyncio.html
.. _Trio: https://trio.readthedocs.io/


From orphan tasks to structured concurrency
-------------------------------------------

The largest conceptual difference is how tasks are managed.  asyncio lets you
start a task and forget about it::

    async def handle_connection(reader, writer):
        asyncio.create_task(process(reader, writer))

The new task is not owned by anything.  If it raises an exception, the exception
is reported by the event loop, but the parent has no way to observe it or to wait
for the task to finish.  If the parent is cancelled, the child keeps running.

AnyIO uses structured concurrency instead.  Every task belongs to a task group,
and the task group does not exit until every child task has finished:

.. code-block:: python

    from anyio import create_task_group

    async def handle_connection(stream):
        async with create_task_group() as tg:
            tg.start_soon(process, stream)

When the ``async with`` block exits, the task group waits for ``process`` to
finish.  If the body raises an exception, the child tasks are cancelled.  If a
child raises an exception, the other children are cancelled and the exception is
raised from the ``async with`` block as an exception group.

The same pattern applies to background tasks that live for the lifetime of an
application::

    async def main():
        async with create_task_group() as tg:
            tg.start_soon(background_worker)
            tg.start_soon(another_worker)
            await run_forever()

If you need to run a coroutine and wait for its result, use
:func:`run` at the top level or a task group and a
:class:`~.Event` if you need to communicate with the child.

.. note::

   ``asyncio.shield()`` has a different meaning in AnyIO.  To protect a block
   from cancellation, use a shielded :class:`CancelScope <anyio.CancelScope>`:

   .. code-block:: python

       from anyio import CancelScope

       with CancelScope(shield=True):
           await cleanup()


From transports and protocols to streams
----------------------------------------

asyncio's transport/protocol API is callback based.  A typical protocol
implements ``connection_made()`` and ``data_received()``, and writes data with
``transport.write()``::

    class EchoProtocol(asyncio.Protocol):
        def connection_made(self, transport):
            self.transport = transport

        def data_received(self, data):
            self.transport.write(data)

    server = await loop.create_server(EchoProtocol, "127.0.0.1", 8000)

AnyIO replaces both sides with byte streams.  Connecting to a TCP server:

.. code-block:: python

    from anyio import connect_tcp

    async def main():
        async with await connect_tcp("127.0.0.1", 8000) as stream:
            await stream.send(b"hello")
            data = await stream.receive()
            print(data)

Serving connections:

.. code-block:: python

    from anyio import create_tcp_listener, serve

    async def handle(stream):
        async with stream:
            async for chunk in stream:
                await stream.send(chunk)

    async def main():
        listener = await create_tcp_listener(local_host="127.0.0.1", local_port=8000)
        await listener.serve(handle)

The stream API is deliberately smaller than the transport API.  Backpressure is
handled by ``await stream.send()``; there is no separate ``pause_writing()`` or
``resume_writing()`` callback.  Receiving is an async iteration (or
``receive()`` call) instead of a callback.  This makes the control flow visible
in the code and avoids most of the callback-state bookkeeping that protocols
tend to accumulate.

For TLS, pass ``tls=True`` (or an ``ssl_context``) to :func:`connect_tcp`, or
wrap an existing stream with :meth:`TLSStream.wrap() <anyio.streams.tls.TLSStream.wrap>`.


From queues to memory object streams
------------------------------------

:class:`asyncio.Queue` has a direct AnyIO counterpart in
:func:`create_memory_object_stream`:

.. code-block:: python

    from anyio import create_memory_object_stream

    send_stream, receive_stream = create_memory_object_stream[int](10)

    await send_stream.send(1)
    value = await receive_stream.receive()

The two objects are deliberately separate.  A producer receives only the send
stream and a consumer receives only the receive stream, so the endpoints can be
passed around independently.  The stream types can also be annotated:
``create_memory_object_stream[int](10)``.

The main differences from :class:`asyncio.Queue`:

* ``send()`` and ``receive()`` are the blocking operations (there is no
  ``put()``/``get()`` split).
* Closing a stream is explicit: ``await send_stream.aclose()`` wakes up the
  receiver with :exc:`EndOfStream`.  Closing the receive stream causes
  :exc:`BrokenResourceError` on the sender.
* ``send_nowait()`` and ``receive_nowait()`` are available when the operation
  can be done without blocking, but they raise :exc:`WouldBlock` instead of
  waiting.
* The buffer size is fixed when the stream is created.  To model an unbounded
  queue, use ``math.inf`` as the buffer size.

When the queue is used to distribute work among several consumers, remember
that each item is delivered to exactly one receiver.  This is usually what you
want, and it is also why memory object streams compose well with task groups.


Dealing with the lack of ``Event.clear()``
------------------------------------------

asyncio's :class:`asyncio.Event` has a ``clear()`` method that resets the flag
so the event can be reused.  AnyIO's :class:`Event` is deliberately one-shot:
once set, it stays set.  This avoids a class of race conditions where a waiter
that has already been woken observes the flag after another task cleared it.

If you need a reusable notification, use one of these patterns instead.

For a condition that is tied to a predicate, use :class:`Condition`:

.. code-block:: python

    from anyio import Condition

    condition = Condition()
    ready = False

    async def wait_until_ready():
        async with condition:
            await condition.wait_for(lambda: ready)

    async def set_ready():
        global ready
        async with condition:
            ready = True
            condition.notify_all()

For a simple hand-off between two tasks, use a memory object stream with a
buffer size of zero:

.. code-block:: python

    from anyio import create_memory_object_stream

    send, receive = create_memory_object_stream[None](0)

    async def notifier():
        await send.send(None)

    async def waiter():
        await receive.receive()

For a periodic signal, a :class:`Semaphore` can be used as a counting event:

.. code-block:: python

    from anyio import Semaphore

    permits = Semaphore(0)

    def notify():
        permits.release()

    async def wait():
        await permits.acquire()

If the event really is one-shot, keep :class:`Event`: it is simpler and avoids
the risk of missing a notification between checking a flag and waiting.


Further reading
---------------

* :doc:`basics` describes task groups and cancellation in more detail.
* :doc:`streams` documents memory object streams and the stream classes.
* :doc:`networking` covers TCP, UDP, UNIX sockets and TLS.
* :doc:`cancellation` explains cancel scopes and shielding.
