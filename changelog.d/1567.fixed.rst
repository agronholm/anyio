Fixed ``anyio.functools.lru_cache`` evicting a cached entry (and miscounting the cache size) when a call to the wrapped function raised an exception
