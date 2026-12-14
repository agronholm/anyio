Fixed ``run_process()`` hanging when called with ``stdin=PIPE`` and no ``input``, because the stdin pipe was never closed
