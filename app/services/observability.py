"""Bounded Prometheus reads for the selected catalog entry only."""

import asyncio
import json
import time

import httpx

from app.config import config
from app.core.metric_series import MAX_BYTES, MAX_SERIES, mask_idle_error_rate, summarize_matrix

INTERVALS = 30
_slots = asyncio.Semaphore(12)


def _summarize(metric, payload, start, step):
    return summarize_matrix(metric, payload, start, step, INTERVALS)


async def _query(client, metric, expression, start, step, deadline):
    params = {
        "query": expression,
        "start": start,
        "end": start + INTERVALS * step,
        "step": step,
        "limit": MAX_SERIES + 1,
        "timeout": f"{int(deadline * 1000)}ms",
    }
    try:
        async with (
            asyncio.timeout(deadline),
            _slots,
            client.stream("GET", "/api/v1/query_range", params=params) as response,
        ):
            response.raise_for_status()
            if response.headers.get("content-encoding", "identity") != "identity":
                return {"status": "invalid"}
            raw = bytearray()
            async for block in response.aiter_bytes():
                if len(raw) + len(block) > MAX_BYTES:
                    return {"status": "partial"}
                raw.extend(block)
        return _summarize(metric, json.loads(raw), start, step)
    except (TimeoutError, httpx.TimeoutException):
        return {"status": "timeout"}
    except (httpx.HTTPError, httpx.InvalidURL):
        return {"status": "unavailable"}
    except (ValueError, TypeError, OverflowError, KeyError, RecursionError):
        return {"status": "invalid"}


async def read_metrics(name: str, entry: dict, minutes: int):
    """Use only trusted catalog expressions and the server's Prometheus origin."""
    end = int(time.time())
    step = minutes * 60 // INTERVALS
    start = end - INTERVALS * step
    job = entry.get("prometheus_job") or name
    expressions = {"up": f'up{{job="{job}"}}', **entry.get("metrics", {})}
    deadline = min(6.0, max(0.25, config.prometheus_request_timeout))
    try:
        async with httpx.AsyncClient(
            base_url=config.prometheus_base_url.rstrip("/"),
            trust_env=False,
            follow_redirects=False,
            timeout=deadline,
            headers={"Accept-Encoding": "identity"},
            limits=httpx.Limits(max_connections=3),
        ) as client:
            readings = await asyncio.gather(
                *(
                    _query(client, key, expr, start, step, deadline)
                    for key, expr in expressions.items()
                )
            )
    except (httpx.InvalidURL, ValueError):
        readings = [{"status": "unavailable"} for _ in expressions]

    results = dict(zip(expressions, readings, strict=True))
    mask_idle_error_rate(results.get("error_rate", {}), results.get("request_rate", {}))
    return {"start": start, "end": end, "step": step, "metrics": results}
