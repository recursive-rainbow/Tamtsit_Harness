"""Memory of the processes and size of the variables, measured on demand only (NOT part of upstream rlm).

The system keeps the footprint and the peak of each process: nothing here runs or is stored between two calls.
"""
import ctypes
import sys
import types
from collections import deque
from itertools import islice

VISITS = 200_000  # objects looked at by one sizes() call, about 0.2 s
VISITS_EACH = 20_000  # of which for one variable
SAMPLE = 1000  # elements looked at in a container; a longer one is sampled. Nested ones: NESTED
NESTED = 100
_CODE = (type, types.ModuleType, types.FunctionType, types.BuiltinFunctionType, types.MethodType)


def _usage(pid: int) -> tuple[int, int]:
    try:
        info = (ctypes.c_uint64 * 64)()
        # rusage_info_v4: a 16-byte uuid, then 64-bit fields, ri_phys_footprint the 8th, ri_lifetime_max_phys_footprint the 29th
        return (info[9], info[30]) if ctypes.CDLL(None).proc_pid_rusage(pid, 4, ctypes.byref(info)) == 0 else (0, 0)
    except (AttributeError, OSError):
        return 0, 0


def footprint(pid: int) -> int:
    """Physical memory of a process in bytes, swapped and compressed pages included (0 if unknown)."""
    return _usage(pid)[0]


def peak(pid: int) -> int:
    """Highest footprint of a process since it started (0 if unknown)."""
    return _usage(pid)[1]


def group_footprint(pgids) -> int:
    """Memory of all the processes of these groups: a command and what it started."""
    total = 0
    try:
        lib, pids = ctypes.CDLL(None), (ctypes.c_int * 1024)()
        for pgid in pgids:
            size = lib.proc_listpids(2, pgid, pids, ctypes.sizeof(pids))  # 2: PROC_PGRP_ONLY; the size is in bytes
            total += sum(footprint(pid) for pid in pids[:max(size, 0) // 4] if pid)
    except (AttributeError, OSError):
        pass
    return total


class _Sizer:
    """shortcut: long containers are sampled and __slots__ ignored; use tracemalloc when an exact figure matters."""

    def __init__(self):
        self.seen: set[int] = set()  # an object shared by several variables counts once, for the first
        self.left = VISITS
        self.stop = 0

    def variable(self, value) -> int:
        self.stop = max(self.left - VISITS_EACH, 0)
        return self.size(value, SAMPLE)

    def size(self, value, sample: int, depth: int = 0) -> int:
        if id(value) in self.seen or isinstance(value, _CODE):
            return 0
        self.seen.add(id(value))
        self.left -= 1
        try:
            library = type(value).__module__.partition(".")[0]
            if library == "pandas" and hasattr(value, "memory_usage"):  # its __sizeof__ reads every string
                step = len(value) // 10_000 + 1
                used = value[::step].memory_usage(deep=True)
                return int(getattr(used, "sum", lambda: used)()) * step
            if library == "polars" and hasattr(value, "estimated_size"):
                return int(value.estimated_size())
            if library == "torch" and hasattr(value, "nbytes"):
                return int(value.nbytes)
            total = sys.getsizeof(value)
            if library == "numpy" and getattr(value, "base", None) is not None:  # a view: the data is its base's
                return total + self.size(value.base, sample, depth + 1)
            if isinstance(value, memoryview):
                return total + self.size(value.obj, sample, depth + 1)
            if depth < 20:
                total += self._content(value, sample, depth + 1)
            return total
        except Exception:  # noqa: BLE001 - an odd object must not hide the others
            return 0

    def _content(self, value, sample: int, depth: int) -> int:
        total = 0
        if isinstance(value, dict):
            total += self._items(dict.keys(value), len(value), sample, depth) + self._items(dict.values(value), len(value), sample, depth)
        elif isinstance(value, (list, tuple, set, frozenset, deque)):
            total += self._items(value, len(value), sample, depth)
        if isinstance(own := getattr(value, "__dict__", None), dict):
            total += self.size(own, sample, depth)
        return total

    def _items(self, items, n: int, sample: int, depth: int) -> int:
        step = (n - 1) // sample + 1 if n else 1
        picked = list(islice(items, 0, None, step))
        counts: dict[int, int] = {}
        if step > 1:
            for item in picked:
                counts[id(item)] = counts.get(id(item), 0) + 1
        total = 0
        for item in picked:
            if self.left <= self.stop:
                break
            # an object met twice in the sample is a shared one: the elements left out are not copies of it
            total += self.size(item, NESTED, depth) * (step if counts.get(id(item)) == 1 else 1)
        return total


def sizes(variables: dict) -> dict[str, int]:
    """Estimated bytes of each variable, content included."""
    sizer = _Sizer()
    return {name: sizer.variable(value) for name, value in variables.items()}
