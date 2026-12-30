"""Keeps the JavaScript engine that WebKit uses to hand us values.

WebKit shares one engine for the messages and script results of all pages, and takes it
apart as soon as nobody holds on to it. With extensions that was often us, many times a
minute, and WebKit sometimes crashed doing so. Holding on to it once avoids it for good.
"""
import ctypes

_kept = []


def keep(value):
    """To be called with every value that comes from WebKit. Returns the engine's context."""
    if not _kept:
        context = value.get_context()
        # Never released, not even when Python cleans up at exit.
        ctypes.pythonapi.Py_IncRef(ctypes.py_object(context))
        _kept.append(context)
    return _kept[0]


def text(value):
    keep(value)
    return value.to_string()
