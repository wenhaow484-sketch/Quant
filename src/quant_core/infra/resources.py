"""Memory consumption in bytes for offline research reports."""


def peak_working_set():
    import os

    if os.name != "nt":
        import platform
        from importlib import import_module

        resource = import_module("resource")
        return getattr(resource, "getrusage")(getattr(resource, "RUSAGE_SELF")).ru_maxrss * (
            1 if platform.system() == "Darwin" else 1024
        )
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (field, ctypes.c_size_t)
            for field in (
                "peak",
                "current",
                "peak_paged",
                "paged",
                "peak_nonpaged",
                "nonpaged",
                "pagefile",
                "peak_pagefile",
            )
        ]

    stats = Counters()
    stats.size = ctypes.sizeof(stats)
    if ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(-1), ctypes.byref(stats), stats.size):
        return stats.peak
    return None
