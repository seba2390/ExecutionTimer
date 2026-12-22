# GPUs and compilers

Two kinds of code need help to be timed correctly: code that runs on a device in the
background, such as a GPU, and code that a compiler traces, such as a function passed to
`torch.compile`.

## Timing asynchronous devices

GPU libraries queue work and return at once. A section around a GPU call therefore
measures how long the call took to queue, and the time the device spends on it lands
wherever the host next waits for a result.

{func}`~execution_timer.set_synchronizer` takes a function that waits for queued work,
and calls it before every clock read. Each section then covers the work it started:

```python
import time

from execution_timer import TimerContext, get_total_time, set_synchronizer


class Device:
    """Stands in for a GPU stream: work is queued, and synchronize waits for it."""

    def __init__(self) -> None:
        self.busy_until = time.perf_counter()

    def launch(self, seconds: float) -> None:
        self.busy_until = max(self.busy_until, time.perf_counter()) + seconds

    def synchronize(self) -> None:
        time.sleep(max(0.0, self.busy_until - time.perf_counter()))


device = Device()
set_synchronizer(device.synchronize)  # with PyTorch: torch.cuda.synchronize

with TimerContext("matmul", category="gpu"):
    device.launch(0.02)  # returns at once, like a kernel launch

assert get_total_time() >= 0.015
set_synchronizer(None)
```

Waiting stops the host from running ahead of the device, so the program as a whole runs
slower. Set a synchronizer while profiling, and leave it unset otherwise.

If the synchronizer raises when a section exits, the section is recorded without the wait
and the error becomes a {class}`RuntimeWarning`, so it can't hide an exception from your
own code.

## Code traced by a compiler

A tracing compiler such as TorchDynamo runs a function once to record the operations it
performs. It cannot follow the timer's lock and clock, so a timed section inside a
compiled function either stops the trace or is left out of the compiled code.

{func}`~execution_timer.set_skip_condition` takes a function that says when to leave
sections alone. While it returns `True`, entering and exiting a section does nothing at
all, so the compiler traces straight through it:

```python
from execution_timer import TimerContext, get_execution_timings, set_skip_condition

tracing = False
set_skip_condition(lambda: tracing)  # with PyTorch: torch.compiler.is_compiling

with TimerContext("step"):
    tracing = True
    with TimerContext("traced_layer"):  # skipped: the compiler sees plain code
        pass
    tracing = False
    with TimerContext("eager_layer"):  # timed as usual
        pass

timings = get_execution_timings(flatten=False)
assert ("step", "eager_layer") in timings
assert ("step", "traced_layer") not in timings
set_skip_condition(None)
```

Sections inside a compiled function are then missing from the report. Time the call to
the compiled function as one section instead, and use the framework's own profiler for a
breakdown of what runs inside it.

The condition is checked when a section is entered and again when it exits, so it must
give the same answer for both.
