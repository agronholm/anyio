Fixed ``FileWriteStream.send()`` silently dropping the remainder of the data when the underlying file accepted only part of it in a single ``write()`` call
