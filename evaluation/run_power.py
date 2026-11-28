"""Keep an active Windows experiment awake without changing the power plan."""
from contextlib import contextmanager
import os


@contextmanager
def keep_system_awake():
    import ctypes
    function = ctypes.windll.kernel32.SetThreadExecutionState if os.name == 'nt' else None
    active = bool(function(0x80000001)) if function else False
    try:
        yield {'system_sleep_inhibited': active, 'display_sleep_unchanged': True}
    finally:
        if active:
            function(0x80000000)
