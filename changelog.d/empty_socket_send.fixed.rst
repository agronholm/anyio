Fixed ``SocketStream.send()`` skipping the checkpoint and closed stream check when sending an empty byte string on Trio and asyncio UNIX sockets
