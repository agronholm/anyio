Fixed a native ``Task.cancel()`` of a task group's host task being lost on asyncio when a
child task raised an exception at the same time: the task group raised the child's
exception, and the host task carried on with ``cancelling() > 0`` without ever getting
``CancelledError``
