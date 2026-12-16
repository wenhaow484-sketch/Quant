"""Domain-independent storage and execution primitives."""

from . import config, locking
from importlib import import_module


def __getattr__(name):
    if name == "http_guard":
        return import_module(__name__ + ".http_guard")
    raise AttributeError(name)


__all__ = ["config", "http_guard", "locking"]
