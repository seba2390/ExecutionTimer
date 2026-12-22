"""Text formats for recorded timings: flame graph, tables, HTML page and trace."""

from __future__ import annotations

import csv
import html
import io
import json
import os
import re
import threading

from execution_timer._timer import TIMER, TraceEvent, format_duration, percentage

_MARKDOWN_SPECIAL = re.compile(r"([\\\\`*_\[\]<>|~&])")

_HTML_HEAD = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Execution times</title>
<style>
:root { color-scheme: light dark; --bg: #ffffff; --text: #191919; --muted: #666666; --line: #e4e4e4; --bar: #257de0; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #191919; --text: #efefef; --muted: #9c9c9c; --line: #383838; --bar: #338ced; }
}
body { margin: 2rem; background: var(--bg); color: var(--text); font: 14px/1.5 system-ui, sans-serif; }
h1 { margin: 0; font-size: 1.25rem; }
p { margin: 0 0 1.5rem; color: var(--muted); }
div { overflow-x: auto; }
table { border-collapse: collapse; }
th, td { padding: 0.3rem 0.75rem; border-bottom: 1px solid var(--line); text-align: right; white-space: nowrap; }
th { color: var(--muted); font-weight: 500; }
td { font-variant-numeric: tabular-nums; }
.text { text-align: left; }
.bar { width: 12rem; min-width: 12rem; }
.bar i { display: block; height: 8px; border-radius: 0 4px 4px 0; background: var(--bar); }
</style>
</head>
<body>
<h1>Execution times</h1>
"""

_HTML_COLUMNS = """<tr>
<th class="text">Section</th><th class="text">Category</th><th class="text" colspan="2">Share of total</th>
<th>Time</th><th>Self</th><th>Calls</th><th>Mean</th><th>Min</th><th>Max</th>
</tr>"""


def get_execution_times_flamegraph(*, flatten: bool = True) -> str:
    """Get all timings as collapsed stacks, the text format read by flame graph viewers.

    Each line is a section's path, joined by semicolons, and its self time in whole
    microseconds. Sections whose self time rounds to zero have no line of their own. Open the
    text in `speedscope <https://www.speedscope.app>`_ or pass it to ``flamegraph.pl``.

    Args:
        flatten: Merge ``counter`` variants of a section.

    Returns:
        The text, or ``""`` if nothing has been recorded.
    """
    _, rows = TIMER.section_rows(flatten=flatten)
    lines: list[str] = []
    for path, _, report in rows:
        microseconds = round(report["self_time"] * 1e6)
        if microseconds:
            stack = ";".join(_one_line(name).replace(";", ":") for name in path)
            lines.append(f"{stack} {microseconds}\n")
    return "".join(lines)


def get_execution_times_csv(*, flatten: bool = True) -> str:
    """Get all timings as CSV, with a header row and one row per section.

    Paths are joined by slashes and times are in seconds.

    Args:
        flatten: Merge ``counter`` variants of a section.

    Returns:
        The CSV text. Only the header row if nothing has been recorded.
    """
    total_time, rows = TIMER.section_rows(flatten=flatten)
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["path", "category", "time", "percent", "self_time", "count", "mean", "min", "max"])
    for path, _, report in rows:
        writer.writerow(
            [
                "/".join(path),
                report["category"],
                round(report["time"], 9),
                round(percentage(report["time"], total_time), 2),
                round(report["self_time"], 9),
                report["count"],
                round(report["mean"], 9),
                round(report["min"], 9),
                round(report["max"], 9),
            ]
        )
    return out.getvalue()


def get_execution_times_markdown(*, flatten: bool = True) -> str:
    """Get all timings as a Markdown table, for a pull request comment or CI job summary.

    Args:
        flatten: Merge ``counter`` variants of a section.

    Returns:
        The table, or ``""`` if nothing has been recorded.
    """
    total_time, rows = TIMER.section_rows(flatten=flatten)
    if not rows:
        return ""
    lines = [
        "| Section | Time | Share | Self | Calls | Mean | Min | Max |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for path, depth, report in rows:
        name = "&emsp;" * depth + _MARKDOWN_SPECIAL.sub(r"\\\1", _one_line(path[-1]))
        row = (
            f"| {name} | {format_duration(report['time'])} | {percentage(report['time'], total_time):.2f}% "
            f"| {format_duration(report['self_time'])} | {report['count']} | {format_duration(report['mean'])} "
            f"| {format_duration(report['min'])} | {format_duration(report['max'])} |"
        )
        lines.append(row)
    return "\n".join(lines) + "\n"


def get_execution_times_html(*, flatten: bool = True) -> str:
    """Get all timings as a self-contained HTML page, with a bar for each section's share.

    The page loads nothing from the network and runs no scripts.

    Args:
        flatten: Merge ``counter`` variants of a section.

    Returns:
        The HTML document.
    """
    total_time, rows = TIMER.section_rows(flatten=flatten)
    if not rows:
        return f"{_HTML_HEAD}<p>No timings recorded.</p>\n</body>\n</html>\n"
    lines = [
        f"<p>Total time: {format_duration(total_time)}</p>\n<div><table>",
        _HTML_COLUMNS,
    ]
    for path, depth, report in rows:
        share = percentage(report["time"], total_time)
        row = (
            f'<tr><td class="text" style="padding-left:{0.75 + 1.25 * depth}rem">{html.escape(path[-1])}</td>'
            f'<td class="text">{html.escape(report["category"])}</td>'
            f'<td class="bar"><i style="width:{min(share, 100.0):.2f}%"></i></td><td>{share:.2f}%</td>'
            f"<td>{format_duration(report['time'])}</td><td>{format_duration(report['self_time'])}</td>"
            f"<td>{report['count']}</td><td>{format_duration(report['mean'])}</td>"
            f"<td>{format_duration(report['min'])}</td><td>{format_duration(report['max'])}</td></tr>"
        )
        lines.append(row)
    return _HTML_HEAD + "\n".join(lines) + "\n</table></div>\n</body>\n</html>\n"


def get_execution_trace_json() -> str:
    """Get a timeline of individual calls in the Chrome trace event format.

    Covers the calls that finished while :func:`set_trace_recording` was on. Open the text in
    `Perfetto <https://ui.perfetto.dev>`_ or ``chrome://tracing``. Each thread has its own
    track, and calls that overlap within a thread, such as asyncio tasks, get extra tracks.

    Returns:
        The JSON text.
    """
    events = sorted(TIMER.trace_events(), key=lambda event: (event.start, len(event.path)))
    origin = events[0].start if events else 0.0
    pid = os.getpid()
    names: list[dict[str, object]] = []
    calls: list[dict[str, object]] = []
    for tid, (name, track) in enumerate(_tracks(events), start=1):
        names.append({"name": "thread_name", "ph": "M", "pid": pid, "tid": tid, "args": {"name": name}})
        calls.extend(
            {
                "name": event.path[-1],
                "cat": event.category,
                "ph": "X",
                "ts": round((event.start - origin) * 1e6, 3),
                "dur": round((event.end - event.start) * 1e6, 3),
                "pid": pid,
                "tid": tid,
            }
            for event in track
        )
    return json.dumps({"traceEvents": names + calls, "displayTimeUnit": "ms"})


class _Track:
    """Calls that nest properly, as viewers require of the events on one thread."""

    def __init__(self) -> None:
        self.events: list[TraceEvent] = []
        self._open: list[TraceEvent] = []

    def add(self, event: TraceEvent) -> bool:
        """Add a call if no unrelated call is still open here. Calls must arrive by start time."""
        while self._open and self._open[-1].end <= event.start:
            _ = self._open.pop()
        if self._open and (self._open[-1].call_id != event.parent_id or self._open[-1].end < event.end):
            return False
        self._open.append(event)
        self.events.append(event)
        return True


def _tracks(events: list[TraceEvent]) -> list[tuple[str, list[TraceEvent]]]:
    """Split calls, ordered by start time, into named tracks: one or more per thread."""
    threads: dict[int, list[_Track]] = {}
    track_of_call: dict[int, _Track] = {}
    for event in events:
        tracks = threads.setdefault(event.thread, [])
        parent_track = track_of_call.get(event.parent_id) if event.parent_id is not None else None
        candidates = tracks if parent_track not in tracks else [parent_track, *tracks]
        track = next((track for track in candidates if track.add(event)), None)
        if track is None:
            track = _Track()
            _ = track.add(event)
            tracks.append(track)
        track_of_call[event.call_id] = track

    named: list[tuple[str, list[TraceEvent]]] = []
    main_thread = threading.main_thread().ident
    for number, (thread, tracks) in enumerate(threads.items(), start=1):
        base = "Main thread" if thread == main_thread else f"Thread {number}"
        named.extend(
            (base if index == 1 else f"{base}, overlapping {index}", track.events)
            for index, track in enumerate(tracks, start=1)
        )
    return named


def _one_line(name: str) -> str:
    return " ".join(name.splitlines())
