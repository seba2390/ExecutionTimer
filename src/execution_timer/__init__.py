"""Hierarchical execution timing with user-defined categories."""

from execution_timer._export import (
    get_execution_times_csv,
    get_execution_times_flamegraph,
    get_execution_times_html,
    get_execution_times_markdown,
    get_execution_trace_json,
)
from execution_timer._timer import (
    DEFAULT_CATEGORY,
    SectionRecord,
    TimerContext,
    TimingReport,
    TimingsPayload,
    clear_execution_timings,
    clear_forbidden_nesting,
    get_execution_times_json,
    get_execution_times_report,
    get_execution_timings,
    get_total_category_time,
    get_total_time,
    log_execution_times,
    register_forbidden_nesting,
    save_execution_timings_json,
    set_skip_condition,
    set_synchronizer,
    set_trace_recording,
)

__version__ = "1.2.1"

__all__ = [
    "DEFAULT_CATEGORY",
    "SectionRecord",
    "TimerContext",
    "TimingReport",
    "TimingsPayload",
    "__version__",
    "clear_execution_timings",
    "clear_forbidden_nesting",
    "get_execution_times_csv",
    "get_execution_times_flamegraph",
    "get_execution_times_html",
    "get_execution_times_json",
    "get_execution_times_markdown",
    "get_execution_times_report",
    "get_execution_timings",
    "get_execution_trace_json",
    "get_total_category_time",
    "get_total_time",
    "log_execution_times",
    "register_forbidden_nesting",
    "save_execution_timings_json",
    "set_skip_condition",
    "set_synchronizer",
    "set_trace_recording",
]
