"""Collect additional observations locally. Never forward log text, paths or trace IDs."""

from __future__ import annotations

from types import SimpleNamespace

from app.core.single_pass import make_window
from app.evaluation.observed_context import observe_context

# A signal indicates a mention, not causality. No artificial events from injectors.
EXCLUDE = r"(?i)root_cause[_ :]|fault.?injection|chaos.mesh|stress.ng"
PATTERNS = {
    "fd": r"\bEMFILE\b|\bENFILE\b|too many open files",
    "io": r"\bEIO\b|\bENOSPC\b|no space left on device|input/output error",
    "oom": r"\boomkilled\b|\benomem\b|outofmemoryerror|out of memory",
    "drop": r"\b[1-9][0-9]* packets? (?:dropped|lost|retransmitted)\b",
    "wait": r"\btimeout\b|timed out|deadline exceeded",
    "reset": r"\bECONNRESET\b|connection reset|connection refused|broken pipe",
}


def log_contrasts(path, services, window):
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    if not path.exists():
        return {}
    tab = pq.read_table(
        path,
        columns=["timestamp", "container_name", "message"],
        filters=[("timestamp", ">=", window.start), ("timestamp", "<", window.end)],
    )
    if not tab.num_rows:
        return {}
    mapping = {}
    for container in pc.unique(tab["container_name"]).to_pylist():
        if not isinstance(container, str):
            continue
        parts = set(container.split("_")) | {container}
        match = [s for s in services if s in parts]
        if len(match) == 1:
            mapping[container] = match[0]
    if not mapping:
        return {}
    # Scan the text once with a combined expression, then classify hits only.
    import re

    pattern = "(?i)" + "|".join(PATTERNS.values())
    tab = tab.filter(pc.match_substring_regex(tab["message"], pattern))
    tab = tab.filter(pc.invert(pc.match_substring_regex(tab["message"], EXCLUDE)))
    counts = {}
    compiled = {k: re.compile(v, re.I) for k, v in PATTERNS.items()}
    for row in tab.to_pylist():
        service = mapping.get(row["container_name"])
        if service is None:
            continue
        after = int(row["timestamp"] >= window.incident)
        for category, regex in compiled.items():
            if regex.search(row["message"]):
                pair = counts.setdefault(service, {}).setdefault(category, [0, 0])
                pair[after] += 1
    return counts


def observe_case(directory):
    import pandas as pd

    frame = pd.read_parquet(directory / "metrics.parquet")
    profile = SimpleNamespace(
        m=frame,
        start=int(frame.time.min()),
        end=int(frame.time.max()),
        services=sorted({c.split("_", 1)[0] for c in frame.columns if c != "time"}),
        incident=int((directory / "inject_time.txt").read_text().strip()),
    )
    if not profile.start < profile.incident < profile.end:
        raise ValueError("invalid_observation_window")
    window = make_window(profile)
    return {
        "window": window.model_dump(),
        "metrics": observe_context(profile),
        "logs": log_contrasts(directory / "logs.parquet", profile.services, window),
    }
