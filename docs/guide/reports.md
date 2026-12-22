# Reports and export

All timings live in one registry for the whole process. You can read them as a text report,
a log record, a dictionary or JSON. Every reader takes a snapshot, so you can call them
while other threads are still recording.

The examples on this page use these timings:

```python
import time

from execution_timer import TimerContext

with TimerContext("load_data", category="io"):
    time.sleep(0.02)

with TimerContext("solve"):
    for i in range(2):
        with TimerContext("step", category="gpu", counter=i):
            time.sleep(0.01)
```

## Text report

{func}`~execution_timer.get_execution_times_report` returns the report as a string, or `""`
if nothing has been recorded:

```python
from execution_timer import get_execution_times_report

print(get_execution_times_report())
```

```text
Total time: 48.159 ms.

load_data: 24.199 ms (50.25%)
solve: 23.960 ms (49.75%)
..  step: 23.904 ms (49.64%)
```

Sections appear depth-first, each followed by its children, in the order they were first
entered. Percentages are shares of the total time at every level.

Times have three decimals, in `µs`, `ms` or `s`, whichever keeps the number below 1000.
A 48 µs section reads `48.213 µs` rather than rounding to zero. The dictionary and JSON
readers below return plain seconds.

Pass `stats=True` to add call statistics, which tell one slow call from many fast ones:

```python
print(get_execution_times_report(stats=True))
```

```text
Total time: 48.159 ms.

load_data: 24.199 ms (50.25%) | 1 call, mean 24.199 ms, min 24.199 ms, max 24.199 ms, self 24.199 ms
solve: 23.960 ms (49.75%) | 1 call, mean 23.960 ms, min 23.960 ms, max 23.960 ms, self 56.000 µs
..  step: 23.904 ms (49.64%) | 2 calls, mean 11.952 ms, min 11.399 ms, max 12.505 ms, self 23.904 ms
```

Self time is the part of a section that its direct children don't cover. It's zero when
overlapping children add up to more than the section itself.

## Logging

{func}`~execution_timer.log_execution_times` logs the same report at `INFO` level, starting
on its own line after the log record's prefix:

```python
import logging

from execution_timer import log_execution_times

logging.basicConfig(level=logging.INFO)
log_execution_times()
```

```text
INFO:execution_timer._timer:
Total time: 48.159 ms.

load_data: 24.199 ms (50.25%)
solve: 23.960 ms (49.75%)
..  step: 23.904 ms (49.64%)
```

It logs to the `execution_timer._timer` logger unless you pass your own with
`logger=`. If the logger has `INFO` disabled, it returns without building the report, so it
costs almost nothing in production. If nothing has been recorded, it logs a warning
instead.

## As a dictionary

{func}`~execution_timer.get_execution_timings` returns a new dictionary keyed by section
path. Each value is a {class}`~execution_timer.TimingReport` with the seconds, category and
call statistics:

```python
from execution_timer import get_execution_timings

timings = get_execution_timings()

for path, report in timings.items():
    print(" › ".join(path), f"{report['time']:.3f} s", report["category"])
```

```text
load_data 0.025 s io
solve 0.025 s default
solve › step 0.025 s gpu
```

Two more functions give totals directly:

```python
from execution_timer import get_total_category_time, get_total_time

total = get_total_time()  # seconds across all top-level sections
gpu = get_total_category_time("gpu")  # seconds in the top-most "gpu" sections
```

## JSON

{func}`~execution_timer.get_execution_times_json` returns a JSON document and
{func}`~execution_timer.save_execution_timings_json` writes it to a file. Both take
`indent=`, which is `2` by default; pass `None` for the most compact output.

```python
from execution_timer import get_execution_times_json, save_execution_timings_json

document = get_execution_times_json()
path = save_execution_timings_json("timings.json")
```

The document has three fields. Their types are exported as
{class}`~execution_timer.TimingsPayload` and {class}`~execution_timer.SectionRecord`.

`total_time`
: Seconds across all top-level sections, as from `get_total_time()`.

`total_category_time`
: Seconds per category, counted like `get_total_category_time()`, sorted by name.

`sections`
: Every section in report order, each like this:

```json
{
  "name": "step",
  "path": ["solve", "step"],
  "time": 0.02491,
  "category": "gpu",
  "self_time": 0.02491,
  "count": 2,
  "mean": 0.012455021,
  "min": 0.012405,
  "max": 0.012505042
}
```

Times are rounded to microseconds, and `mean`, `min` and `max` to nanoseconds. The sections and the totals come from the same
snapshot, so they always agree, and the category totals use the original, unmerged
sections even when `flatten=True` merges counter variants with different categories.

The format suits dashboards and CI artifacts, and it's easy for a language model to read if
you want help interpreting a profile.

## Flame graph, tables and HTML

These functions return text to write to a file or pass on:

| Function | Format |
| --- | --- |
| {func}`~execution_timer.get_execution_times_flamegraph` | Collapsed stacks. Open the file in [speedscope](https://www.speedscope.app) to see the tree as a flame graph. |
| {func}`~execution_timer.get_execution_times_html` | A self-contained page with a bar per section, to share or keep as a CI artifact. |
| {func}`~execution_timer.get_execution_times_markdown` | A table for a pull request comment or CI job summary. |
| {func}`~execution_timer.get_execution_times_csv` | One row per section, for a spreadsheet or dataframe. |

```python
from pathlib import Path

from execution_timer import get_execution_times_flamegraph, get_execution_times_html

Path("timings.folded").write_text(get_execution_times_flamegraph(), encoding="utf-8")
Path("timings.html").write_text(get_execution_times_html(), encoding="utf-8")
```

## Timeline of calls

The formats above show totals. To see when each call ran, and which calls overlapped,
record a trace and open it in [Perfetto](https://ui.perfetto.dev):

```python
from execution_timer import get_execution_trace_json, set_trace_recording

set_trace_recording(True)
with TimerContext("solve"):
    time.sleep(0.01)
set_trace_recording(False)

Path("trace.json").write_text(get_execution_trace_json(), encoding="utf-8")
```

Recording is off by default because it keeps every call in memory until
{func}`~execution_timer.clear_execution_timings`.

## Flattening

Every function on this page except the two totals and the trace takes `flatten=`. The default, `True`,
merges `counter` variants of a section; `False` keeps them apart. See {doc}`counters`.
