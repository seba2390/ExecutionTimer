"""Hierarchical execution timing with user-defined categories.

Timings are stored in a process-wide registry guarded by a lock. The active-context stack
lives in a :class:`~contextvars.ContextVar`, so it is isolated per thread *and* per asyncio
task: sections recorded concurrently nest independently and merge into one report.
Overlapping calls to the same section accumulate their individual durations.
"""

from __future__ import annotations

import functools
import inspect
import json
import logging
import math
import threading
import time
import warnings
from collections.abc import Callable, Coroutine, Iterable, Iterator
from contextvars import ContextVar
from itertools import count
from pathlib import Path
from types import TracebackType
from typing import Final, NamedTuple, ParamSpec, TypeAlias, TypedDict, TypeVar, cast

P = ParamSpec("P")
R = TypeVar("R")
T = TypeVar("T")

DEFAULT_CATEGORY: Final = "default"
"""The category of sections created without one."""

_LOGGER: Final = logging.getLogger(__name__)


class TimingReport(TypedDict):
    """Timing entry for one section, as returned by :func:`get_execution_timings`."""

    time: float
    """Accumulated elapsed seconds."""
    category: str
    """The section's category."""
    self_time: float
    """Seconds not covered by the section's direct children. Zero if they overlap enough to exceed it."""
    count: int
    """Number of completed calls."""
    mean: float
    """Average seconds per call."""
    min: float
    """Seconds of the shortest call."""
    max: float
    """Seconds of the longest call."""


class SectionRecord(TypedDict):
    """One section in the JSON export, see :class:`TimingsPayload`."""

    name: str
    """The section's own name, the last element of :attr:`path`."""
    path: list[str]
    """Names from the top-level section down to this one."""
    time: float
    """Accumulated elapsed seconds, rounded to microseconds."""
    category: str
    """The section's category."""
    self_time: float
    """Seconds not covered by direct children, rounded to microseconds."""
    count: int
    """Number of completed calls."""
    mean: float
    """Average seconds per call, rounded to nanoseconds like ``min`` and ``max``."""
    min: float
    """Seconds of the shortest call."""
    max: float
    """Seconds of the longest call."""


class TimingsPayload(TypedDict):
    """Top-level object of the JSON export from :func:`get_execution_times_json`."""

    total_time: float
    """Seconds across all top-level sections, as returned by :func:`get_total_time`."""
    total_category_time: dict[str, float]
    """Seconds per category, counting only the top-most section of each category."""
    sections: list[SectionRecord]
    """Every section, ordered depth-first so children follow their parent."""


class _TimesDict(TypedDict):
    sequence: int
    elapsed_time: float
    category: str
    count: int
    min: float
    max: float


class SectionRow(NamedTuple):
    """One line of a report: a section, its depth in the tree and its numbers."""

    path: tuple[str, ...]
    depth: int
    report: TimingReport


class TraceEvent(NamedTuple):
    """One recorded call. The ids tell apart overlapping calls that share a path."""

    path: tuple[str, ...]
    category: str
    start: float
    end: float
    thread: int
    call_id: int
    parent_id: int | None


# Per-invocation state, with a cached path and an immutable parent link:
# ``(path, category, start_time, entry, parent, owner, credit)``. The owner is the context
# that opened the section, since names need not be unique on the stack. The credit is time
# already spent on the call before the section opened. A plain tuple rather than a
# NamedTuple, whose constructor runs in Python and costs more than the rest of section entry
# combined.
_Frame: TypeAlias = "tuple[tuple[str, ...], str, float, _TimesDict, _Frame | None, TimerContext, float]"


_ACTIVE_CONTEXT: ContextVar[_Frame | None] = ContextVar("execution_timer_context", default=None)


def _ordered_by_hierarchy(keys: Iterable[tuple[str, ...]]) -> list[tuple[tuple[str, ...], int]]:
    """Order section paths depth-first so children always follow their parent.

    Returns each path with its depth in the recorded tree, which is shallower than the path
    length when an ancestor is missing. Insertion order is preserved within each level, so a
    parent revisited after an unrelated sibling still renders with its own children rather
    than beneath the sibling.
    """
    keys = list(keys)
    known = set(keys)
    children: dict[tuple[str, ...], list[tuple[str, ...]]] = {}
    roots: list[tuple[str, ...]] = []
    for key in keys:
        parent = key[:-1]
        # Treat a section whose parent was never recorded as a root so it cannot be dropped.
        if parent and parent in known:
            children.setdefault(parent, []).append(key)
        else:
            roots.append(key)

    ordered: list[tuple[tuple[str, ...], int]] = []
    # Explicit stack rather than recursion: nesting depth is user-controlled.
    stack = [(key, 0) for key in reversed(roots)]
    while stack:
        key, depth = stack.pop()
        ordered.append((key, depth))
        stack.extend((child, depth + 1) for child in reversed(children.get(key, [])))
    return ordered


def _top_level_time(timings: dict[tuple[str, ...], _TimesDict]) -> float:
    """Sum the sections with no recorded parent, matching the roots of ``_ordered_by_hierarchy``.

    A parent is missing while it is still open for the first time, or when timings are cleared
    while it is active; its finished children are then top-level and must count toward the total.
    """
    return sum(
        (
            info["elapsed_time"]
            for key, info in timings.items()
            if info["count"] and (len(key) == 1 or (parent := timings.get(key[:-1])) is None or not parent["count"])
        ),
        0.0,
    )


def _new_entry(sequence: int, category: str) -> _TimesDict:
    return {
        "sequence": sequence,
        "elapsed_time": 0.0,
        "category": category,
        "count": 0,
        "min": math.inf,
        "max": 0.0,
    }


def _to_reports(timings: dict[tuple[str, ...], _TimesDict]) -> dict[tuple[str, ...], TimingReport]:
    """Turn completed entries into public reports, deriving each section's mean and self time."""
    children_time: dict[tuple[str, ...], float] = {}
    for key, info in timings.items():
        children_time[key[:-1]] = children_time.get(key[:-1], 0.0) + info["elapsed_time"]
    return {
        key: {
            "time": info["elapsed_time"],
            "category": info["category"],
            "self_time": max(0.0, info["elapsed_time"] - children_time.get(key, 0.0)),
            "count": info["count"],
            "mean": info["elapsed_time"] / info["count"],
            "min": info["min"],
            "max": info["max"],
        }
        for key, info in timings.items()
    }


def _to_rows(timings: dict[tuple[str, ...], _TimesDict]) -> list[SectionRow]:
    reports = _to_reports(timings)
    return [SectionRow(key, depth, reports[key]) for key, depth in _ordered_by_hierarchy(timings)]


class _ExecutionTimer:
    """Registry of named, nestable timing sections, shared through ``TIMER``."""

    def __init__(self) -> None:
        self._lock: threading.Lock = threading.Lock()
        self.timings: dict[tuple[str, ...], _TimesDict] = {}
        self.forbidden_nesting: set[tuple[str, str]] = set()
        self._sequence: Iterator[int] = count()
        self.skip_condition: Callable[[], bool] | None = None
        self.synchronizer: Callable[[], None] | None = None
        self.tracing: bool = False
        self._calls: list[tuple[_Frame, float, int]] = []

    def skipping(self) -> bool:
        """Whether sections are currently entered and exited without being timed."""
        condition = self.skip_condition
        return condition is not None and condition()

    def clock(self) -> float:
        """Read the clock, after waiting for the synchronizer if one is set."""
        synchronizer = self.synchronizer
        if synchronizer is not None:
            synchronizer()
        return time.perf_counter()

    def snapshot(self) -> dict[tuple[str, ...], _TimesDict]:
        """Copy the completed sections under the lock so readers never iterate a mutating dict.

        Entries are registered on entry, to keep sections in the order they were first entered,
        but one that has never finished has no time to report.
        """
        with self._lock:
            return {key: info.copy() for key, info in self.timings.items() if info["count"]}

    def start_timer(self, owner: TimerContext, credit: float = 0.0) -> None:
        """Start timing the owner's section within the active context.

        The credit, in seconds, is added to this call's elapsed time.
        """
        name, category = owner.name, owner.category
        parent = _ACTIVE_CONTEXT.get()
        full_name = (*parent[0], name) if parent is not None else (name,)
        with self._lock:
            if parent is not None and (parent[1], category) in self.forbidden_nesting:
                msg = f"Category '{category}' is not allowed inside category '{parent[1]}'."
                raise ValueError(msg)
            sequence = next(self._sequence)
            entry: _TimesDict | None = self.timings.get(full_name)
            if entry is None:
                entry = _new_entry(sequence, category)
                self.timings[full_name] = entry
            else:
                entry["sequence"] = sequence
                entry["category"] = category
        _ = _ACTIVE_CONTEXT.set((full_name, category, self.clock(), entry, parent, owner, credit))

    def stop_timer(self, owner: TimerContext) -> None:
        """Stop timing the owner's innermost active section and accumulate its elapsed time.

        Never raises, unless warnings are configured as errors: an exception here would replace
        one already propagating from the timed block. Problems are reported as warnings instead,
        once the exit is recorded, so the stack cannot stay corrupted:

        - An error from the synchronizer. The section is recorded without the wait.
        - Exiting past still-active inner sections, typically a suspended generator that holds
          one open. They are discarded.

        Exiting a section that is no longer active, such as one discarded that way when its
        generator is finally closed, does nothing.
        """
        sync_error: Exception | None = None
        try:
            end_time = self.clock()
        except Exception as error:
            sync_error = error
            end_time = time.perf_counter()
        except BaseException:
            # An interrupt while waiting must get through, but not leave the section open.
            _ = self._close(owner, time.perf_counter())
            raise
        discarded = self._close(owner, end_time)
        if sync_error is not None:
            msg = f"The synchronizer failed when section '{owner.name}' exited: {sync_error!r}"
            warnings.warn(msg, RuntimeWarning, stacklevel=3)
        if discarded is not None:
            msg = (
                f"Section '{owner.name}' exited while '{discarded}' was still active; discarding the "
                "unfinished inner sections. Close sections before a generator yields."
            )
            warnings.warn(msg, RuntimeWarning, stacklevel=3)

    def defer(self, owner: TimerContext) -> _TimesDict:
        """Send the time of the owner's active section to a separate entry, and return that entry.

        Lets one call that is timed in two parts count once: the second part starts with the
        first part's time as its credit.
        """
        deferred = _new_entry(0, owner.category)
        active = _ACTIVE_CONTEXT.get()
        if active is not None and active[5] is owner and not self.skipping():
            path, category, start_time, _, parent, _, credit = active
            _ = _ACTIVE_CONTEXT.set((path, category, start_time, deferred, parent, owner, credit))
        return deferred

    def _close(self, owner: TimerContext, end_time: float) -> str | None:
        """Record the owner's innermost active section and make its parent the active one.

        Returns the name of the active section if it was a different, unfinished one.
        """
        active = _ACTIVE_CONTEXT.get()
        frame = active
        while frame is not None and frame[5] is not owner:
            frame = frame[4]
        if frame is None or active is None:
            return None
        path, _, start_time, entry, parent, _, credit = frame
        elapsed_time = end_time - start_time + credit
        with self._lock:
            # A clear detaches this entry from the registry. Updating the detached object
            # cannot resurrect an old sample or add it to a replacement at the same path.
            entry["elapsed_time"] += elapsed_time
            entry["count"] += 1
            if elapsed_time < entry["min"]:
                entry["min"] = elapsed_time
            if elapsed_time > entry["max"]:
                entry["max"] = elapsed_time
            if self.tracing and self.timings.get(path) is entry:
                self._calls.append((frame, end_time, threading.get_ident()))
        _ = _ACTIVE_CONTEXT.set(parent)
        return None if frame is active else active[0][-1]

    def section_rows(self, *, flatten: bool = True) -> tuple[float, list[SectionRow]]:
        """Return the total time and every section in report order, from one snapshot."""
        snapshot = self.snapshot()
        # Total the unflattened paths, like get_total_time and the JSON export.
        return _top_level_time(snapshot), _to_rows(_flatten(snapshot) if flatten else snapshot)

    def trace_events(self) -> list[TraceEvent]:
        """Return every call recorded while tracing."""
        with self._lock:
            calls = self._calls.copy()
        return [
            TraceEvent(frame[0], frame[1], frame[2], end, thread, id(frame), None if frame[4] is None else id(frame[4]))
            for frame, end, thread in calls
        ]

    def report_timings(self, *, flatten: bool = True, stats: bool = False) -> str:
        """Build a report of all sections with duration and percentage of total time."""
        total_time, rows = self.section_rows(flatten=flatten)
        if not rows:
            return ""
        lines = [f"Total time: {format_duration(total_time)}.\n"]
        for path, depth, report in rows:
            share = percentage(report["time"], total_time)
            line = f"{'..  ' * depth}{path[-1]}: {format_duration(report['time'])} ({share:.2f}%)"
            if stats:
                calls = "1 call" if report["count"] == 1 else f"{report['count']} calls"
                line += (
                    f" | {calls}, mean {format_duration(report['mean'])}, min {format_duration(report['min'])}, "
                    f"max {format_duration(report['max'])}, self {format_duration(report['self_time'])}"
                )
            lines.append(line)
        return "\n".join(lines)

    def compute_total_time(self) -> float:
        """Compute total elapsed time across all top-level sections."""
        # Counter merging cannot change the sum, so there is no snapshot to copy or flatten.
        with self._lock:
            return _top_level_time(self.timings)

    def compute_total_category_time(self, category: str) -> float:
        """Compute total elapsed time in a category, counting only top-most entries of that category."""
        timings = self.snapshot()
        total_time = 0.0
        for key, info in timings.items():
            if info["category"] != category or _has_ancestor_with_category(timings, key, category):
                continue
            total_time += info["elapsed_time"]
        return total_time

    def get_execution_timings(self, *, flatten: bool = True) -> dict[tuple[str, ...], TimingReport]:
        """Return the numbers for every recorded section."""
        snapshot = self.snapshot()
        return _to_reports(_flatten(snapshot) if flatten else snapshot)

    def clear(self) -> None:
        """Drop every recorded section and traced call."""
        with self._lock:
            self.timings.clear()
            self._calls.clear()

    def register_forbidden_nesting(self, outer: str, inner: str) -> None:
        with self._lock:
            self.forbidden_nesting.add((outer, inner))

    def clear_forbidden_nesting(self) -> None:
        with self._lock:
            self.forbidden_nesting.clear()


TIMER: Final = _ExecutionTimer()


def percentage(part: float, total: float) -> float:
    """Percentage of the total, or zero if nothing took measurable time."""
    return part / total * 100 if total else 0.0


def format_duration(seconds: float) -> str:
    """Format seconds with three decimals in the largest of µs, ms and s that stays below 1000.

    The unit is chosen after rounding, so 999.9996 µs reads ``1.000 ms`` rather than
    ``1000.000 µs``. Sections of any length stay readable, where fixed seconds would show a
    fast section as zero.
    """
    for scale, unit in ((1e6, "µs"), (1e3, "ms")):
        scaled = seconds * scale
        if round(scaled, 3) < 1000:
            return f"{scaled:.3f} {unit}"
    return f"{seconds:.3f} s"


def _flatten(timings: dict[tuple[str, ...], _TimesDict]) -> dict[tuple[str, ...], _TimesDict]:
    flat_map: dict[tuple[str, ...], _TimesDict] = {}
    for key, info in timings.items():
        flat_key = tuple(_basic_name_without_counter(part) for part in key)
        existing = flat_map.get(flat_key)
        if existing is None:
            flat_map[flat_key] = info.copy()
        else:
            existing["elapsed_time"] += info["elapsed_time"]
            existing["count"] += info["count"]
            existing["min"] = min(existing["min"], info["min"])
            existing["max"] = max(existing["max"], info["max"])
            if info["sequence"] > existing["sequence"]:
                existing["category"] = info["category"]
                existing["sequence"] = info["sequence"]
    return flat_map


def _has_ancestor_with_category(
    timings: dict[tuple[str, ...], _TimesDict], key: tuple[str, ...], category: str
) -> bool:
    return any(key[:i] in timings and timings[key[:i]]["category"] == category for i in range(1, len(key)))


class TimerContext:
    """Context manager and decorator for timing a named section of code.

    Sections entered inside another section are recorded beneath it, so nesting ``with``
    blocks or decorated calls builds the hierarchy shown in reports. Repeated entries of the
    same section accumulate their durations. A context can be reused, re-entered while it is
    active, and shared between threads and asyncio tasks.

    Args:
        name: The section's name within its parent.
        category: Any string used to group sections, for example ``"io"`` or ``"gpu"``.
        counter: Records the section as ``name[counter]``, typically a loop index. Reports
            merge these variants unless you pass ``flatten=False``.

    Raises:
        ValueError: On entry, if a rule from :func:`register_forbidden_nesting` forbids this
            category directly inside the enclosing section's category.

    Example:
        .. code-block:: python

            with TimerContext("load", category="io"):
                data = load()

            @TimerContext("solve")
            def solve(data): ...
    """

    def __init__(self, name: str, category: str = DEFAULT_CATEGORY, counter: int | None = None) -> None:
        self.name: str = _build_name_with_counter(name, counter)
        self.category: str = category
        self._timer: _ExecutionTimer = TIMER

    def __enter__(self) -> TimerContext:
        if not self._timer.skipping():
            self._timer.start_timer(self)
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc_value: BaseException | None, traceback: TracebackType | None
    ) -> None:
        if not self._timer.skipping():
            self._timer.stop_timer(self)

    def __call__(self, func: Callable[P, R]) -> Callable[P, R]:
        """Decorate a function to time its execution under this context.

        Coroutine functions are wrapped so the timing spans the entire ``await``, not just
        creation of the coroutine object. So is a coroutine returned by a plain function,
        typically another decorator stacked on an ``async def``.

        Raises:
            TypeError: If ``func`` is a generator or async generator function. A wrapper
                would time only creation of the generator object, not its iteration.
        """
        if inspect.isgeneratorfunction(func) or inspect.isasyncgenfunction(func):
            # A functools.partial of a generator function counts as one but has no name.
            name = getattr(func, "__qualname__", None) or repr(func)
            msg = (
                f"Cannot decorate generator function {name!r}: only creating the generator "
                "would be timed. Time the loop that consumes it, or its body between yields, with a "
                "'with TimerContext(...)' block instead."
            )
            raise TypeError(msg)
        if inspect.iscoroutinefunction(func):
            # ``iscoroutinefunction`` narrows nothing useful for the type checker, so bridge
            # through an explicitly typed helper instead of leaking ``Any`` into the signature.
            async_func = cast("Callable[P, Coroutine[object, object, object]]", func)
            return cast("Callable[P, R]", self._wrap_async(async_func))

        @functools.wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            with self:
                result = func(*args, **kwargs)
                if inspect.iscoroutine(result):
                    # A decorator between this one and an ``async def`` hides the coroutine
                    # function, so the call above only created the coroutine. Time awaiting it
                    # as well, as part of the same call.
                    return cast("R", self._time_await(result, self._timer.defer(self)))
            return result

        return wrapper

    async def _time_await(self, coroutine: Coroutine[object, object, T], creation: _TimesDict) -> T:
        """Await a coroutine, timing the whole await plus the time already spent creating it."""
        if not self._timer.skipping():
            self._timer.start_timer(self, credit=creation["elapsed_time"])
        try:
            return await coroutine
        finally:
            if not self._timer.skipping():
                self._timer.stop_timer(self)

    def _wrap_async(self, func: Callable[P, Coroutine[object, object, T]]) -> Callable[P, Coroutine[object, object, T]]:
        """Wrap a coroutine function so the timing spans the whole await."""

        @functools.wraps(func)
        async def async_wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
            with self:
                return await func(*args, **kwargs)

        return async_wrapper


def _build_name_with_counter(name: str, counter: int | None = None) -> str:
    """Append ``[counter]`` to a section name if a counter is provided."""
    if counter is None:
        return name
    return f"{name}[{counter}]"


def _basic_name_without_counter(name: str) -> str:
    """Strip a trailing ``[counter]`` from a section name if present."""
    if "[" in name and name.endswith("]"):
        prefix, _, suffix = name.rpartition("[")
        digits = suffix[:-1].removeprefix("-")
        if digits.isascii() and digits.isdecimal():
            return prefix
    return name


def get_execution_times_report(*, flatten: bool = True, stats: bool = False) -> str:
    """Get a formatted, indented report of all recorded sections.

    Each line shows a section's accumulated time and its share of the total time.
    Indentation reflects nesting. Times have three decimals, in ``µs``, ``ms`` or ``s``,
    whichever keeps the number below 1000.

    Args:
        flatten: Merge ``counter`` variants such as ``step[0]`` and ``step[1]`` into ``step``.
        stats: Add each section's number of calls, their mean, shortest and longest time, and
            its self time: the part not covered by its children.

    Returns:
        The report, or ``""`` if nothing has been recorded.
    """
    return TIMER.report_timings(flatten=flatten, stats=stats)


def log_execution_times(*, flatten: bool = True, logger: logging.Logger | None = None, stats: bool = False) -> None:
    """Log the report from :func:`get_execution_times_report` at ``INFO`` level.

    Logs a warning instead if nothing has been recorded. Does nothing, and skips building
    the report, if the logger has ``INFO`` disabled.

    Args:
        flatten: Merge ``counter`` variants of a section.
        logger: The logger to use. Defaults to the ``execution_timer._timer`` logger.
        stats: Add call statistics, as in :func:`get_execution_times_report`.
    """
    target = logger if logger is not None else _LOGGER
    if target.isEnabledFor(logging.INFO):
        report = get_execution_times_report(flatten=flatten, stats=stats)
        if report:
            # Start the multi-line report on its own line, after the log record's prefix.
            target.info("\n%s", report)
        else:
            target.warning("No timings to report.")


def get_execution_timings(*, flatten: bool = True) -> dict[tuple[str, ...], TimingReport]:
    """Get the time, category and call statistics of every recorded section.

    Args:
        flatten: Merge ``counter`` variants of a section.

    Returns:
        A new dictionary keyed by section path, such as ``("solve", "step")``. Changing it
        does not affect the recorded timings.
    """
    return TIMER.get_execution_timings(flatten=flatten)


def _build_payload(*, flatten: bool = True) -> TimingsPayload:
    """Build a JSON-serializable snapshot of all timings, including totals and per-category sums."""
    snapshot = TIMER.snapshot()
    timings = _flatten(snapshot) if flatten else snapshot
    sections: list[SectionRecord] = [
        {
            "name": path[-1],
            "path": list(path),
            "time": round(report["time"], 6),
            "category": report["category"],
            "self_time": round(report["self_time"], 6),
            "count": report["count"],
            "mean": round(report["mean"], 9),
            "min": round(report["min"], 9),
            "max": round(report["max"], 9),
        }
        for path, _, report in _to_rows(timings)
    ]
    category_totals: dict[str, float] = {}
    for key, info in snapshot.items():
        category = info["category"]
        if not _has_ancestor_with_category(snapshot, key, category):
            category_totals[category] = category_totals.get(category, 0.0) + info["elapsed_time"]
    return {
        "total_time": round(_top_level_time(snapshot), 6),
        "total_category_time": {cat: round(category_totals[cat], 6) for cat in sorted(category_totals)},
        "sections": sections,
    }


def get_execution_times_json(*, flatten: bool = True, indent: int | None = 2) -> str:
    """Get all timings as a JSON document shaped like :class:`TimingsPayload`.

    Args:
        flatten: Merge ``counter`` variants of a section.
        indent: Passed to :func:`json.dumps`; ``None`` gives the most compact output.

    Returns:
        The JSON text.
    """
    return json.dumps(_build_payload(flatten=flatten), indent=indent)


def save_execution_timings_json(path: str | Path, *, flatten: bool = True, indent: int | None = 2) -> Path:
    """Write the JSON from :func:`get_execution_times_json` to a UTF-8 file.

    Args:
        path: The file to write, replacing it if it exists. Its directory must exist.
        flatten: Merge ``counter`` variants of a section.
        indent: Passed to :func:`json.dumps`.

    Returns:
        The path written to.
    """
    out = Path(path)
    _ = out.write_text(get_execution_times_json(flatten=flatten, indent=indent) + "\n", encoding="utf-8")
    return out


def get_total_time() -> float:
    """Get total elapsed seconds across all top-level sections.

    Nested sections are part of their parent's time, so they are not added again.

    Returns:
        The total, or ``0.0`` if nothing has been recorded.
    """
    return TIMER.compute_total_time()


def get_total_category_time(category: str) -> float:
    """Get total elapsed seconds in a category.

    Only the top-most section of the category counts: a section nested inside another of
    the same category is part of that section's time and is not added again.

    Args:
        category: The category to total.

    Returns:
        The total, or ``0.0`` for a category with no sections.
    """
    return TIMER.compute_total_category_time(category)


def clear_execution_timings() -> None:
    """Discard all recorded timings, including the calls recorded for a trace.

    A section that is active during the clear is not recorded when it exits. Sections
    started inside it afterwards are recorded as top-level sections. Nesting rules are kept;
    see :func:`clear_forbidden_nesting`.
    """
    TIMER.clear()


def register_forbidden_nesting(outer: str, inner: str) -> None:
    """Forbid sections of category ``inner`` directly inside sections of category ``outer``.

    Entering such a section raises :class:`ValueError`. Only the direct parent is checked.

    Args:
        outer: The enclosing section's category.
        inner: The category that may not appear directly inside it.
    """
    TIMER.register_forbidden_nesting(outer, inner)


def clear_forbidden_nesting() -> None:
    """Remove all forbidden-nesting rules."""
    TIMER.clear_forbidden_nesting()


def set_skip_condition(condition: Callable[[], bool] | None) -> None:
    """Enter and exit sections without timing them whenever ``condition()`` is true.

    A skipped section takes no lock, reads no clock and changes no state, so the code it
    wraps can be traced by a compiler that cannot follow the timer itself. With
    ``torch.compile``, pass ``torch.compiler.is_compiling``: sections inside a compiled
    function are left out of the report, and everything run eagerly is timed as before.

    The condition is checked on entry and again on exit, so it must not change while a
    section is open.

    Args:
        condition: Called on every entry and exit. ``None`` times every section, the
            default.
    """
    TIMER.skip_condition = condition


def set_synchronizer(synchronizer: Callable[[], None] | None) -> None:
    """Call ``synchronizer()`` before every clock read, so sections time asynchronous work.

    GPU libraries queue work and return at once, so a section around a GPU call measures
    how long it took to queue, not to run. A synchronizer that waits for queued work, such
    as ``torch.cuda.synchronize`` or ``cupy.cuda.Device().synchronize``, makes each section
    cover the work it started. Waiting stops the host from running ahead of the device,
    which slows the program down, so set it while profiling rather than all the time.

    Args:
        synchronizer: Called at the start and end of every timed section. ``None`` reads
            the clock directly, the default. If it raises when a section exits, the
            section is still recorded and the error becomes a :class:`RuntimeWarning`.
    """
    TIMER.synchronizer = synchronizer


def set_trace_recording(enabled: bool) -> None:
    """Record when each call starts and ends, for :func:`~execution_timer.get_execution_trace_json`.

    Off by default, because every call is then kept in memory until
    :func:`clear_execution_timings`, rather than added to a running total.

    Args:
        enabled: Whether calls that finish from now on are recorded. Turning it off keeps the
            calls recorded so far.
    """
    TIMER.tracing = enabled
