Fixed ``BufferedByteReceiveStream.receive_until()`` returning empty bytes
without consuming anything when passed an empty delimiter, instead of
raising ``ValueError``.
