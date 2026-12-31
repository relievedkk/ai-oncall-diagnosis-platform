"""Per-process backpressure, provider cooldown and observed usage metadata."""

import asyncio
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime

from langchain_core.callbacks import AsyncCallbackHandler
from starlette.responses import JSONResponse

from app.config import config
from app.core.data_safety import reserve_model_input


class ProviderUnavailable(RuntimeError):
    pass


class ProviderCircuit:
    def __init__(self):
        self.open_until = 0.0

    def ensure_available(self):
        if time.monotonic() < self.open_until:
            raise ProviderUnavailable("模型服务暂时限额，请稍后重试")

    def record_failure(self, error):
        seen = set()
        while error is not None and id(error) not in seen:
            seen.add(id(error))
            if getattr(error, "status_code", None) == 429:
                self.open_until = time.monotonic() + config.provider_cooldown_seconds
                return
            error = getattr(error, "__cause__", None) or getattr(error, "__context__", None)


provider_circuit = ProviderCircuit()


@dataclass
class UsageCapture:
    input_tokens: int = 0
    output_tokens: int = 0
    calls: int = 0
    calls_with_usage: int = 0
    model_spans: list = field(default_factory=list, repr=False)
    pending: dict = field(default_factory=dict, repr=False)

    def finish(self, run_id, status, tokens=None):
        started = self.pending.pop(run_id, None)
        if started is None:
            return
        span, clock = started
        span.update(status=status, duration_ms=max(0, round((time.monotonic() - clock) * 1000)))
        if tokens is not None:
            span.update(input_tokens=tokens[0], output_tokens=tokens[1])


_capture = ContextVar("model_usage_capture", default=None)


@contextmanager
def capture_usage(capture):
    token = _capture.set(capture)
    try:
        yield capture
    finally:
        _capture.reset(token)


class ModelObserver(AsyncCallbackHandler):
    raise_error = True
    run_inline = True

    async def on_chat_model_start(self, serialized, messages, **kwargs):
        provider_circuit.ensure_available()
        await reserve_model_input(messages, kwargs.get("invocation_params"))
        capture = _capture.get()
        if capture is not None:
            capture.calls += 1
            if len(capture.model_spans) < 100:
                model = (kwargs.get("invocation_params") or {}).get("model")
                # Never persist arbitrary invocation parameters or provider errors.
                span = {"started_at": datetime.now(UTC).isoformat(), "status": "incomplete",
                        "model": model if model and model in (config.dashscope_model, config.rag_model) else "unknown"}
                capture.model_spans.append(span)
                capture.pending[kwargs.get("run_id")] = (span, time.monotonic())

    async def on_llm_end(self, response, **kwargs):
        capture = _capture.get()
        if capture is None:
            return
        found = False
        before = capture.input_tokens, capture.output_tokens
        for generations in response.generations:
            for generation in generations:
                usage = getattr(getattr(generation, "message", None), "usage_metadata", None)
                if isinstance(usage, dict) and all(
                    type(usage.get(key)) is int and 0 <= usage[key] <= 1_000_000_000
                    for key in ("input_tokens", "output_tokens")
                ):
                    capture.input_tokens += usage["input_tokens"]
                    capture.output_tokens += usage["output_tokens"]
                    found = True
        if found:
            capture.calls_with_usage += 1
        capture.finish(kwargs.get("run_id"), "ok",
                       (capture.input_tokens - before[0], capture.output_tokens - before[1]) if found else None)

    async def on_llm_error(self, error, **kwargs):
        if (capture := _capture.get()) is not None:
            capture.finish(kwargs.get("run_id"),
                           "rate_limited" if getattr(error, "status_code", None) == 429 else "error")
        provider_circuit.record_failure(error)


class ModelAdmissionMiddleware:
    """Hold the permit through the entire ASGI response, including SSE streams."""

    def __init__(self, app):
        self.app = app
        self.limit = config.chat_max_concurrent
        self.capacity = self.limit + config.chat_max_waiting
        self.semaphore = asyncio.Semaphore(self.limit)
        self.admitted = 0

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") not in {"/api/chat", "/api/chat_stream"}:
            return await self.app(scope, receive, send)
        if self.admitted >= self.capacity:
            return await JSONResponse(
                status_code=429,
                content={"detail": "服务繁忙，请稍后重试"},
                headers={"Retry-After": "2"},
            )(scope, receive, send)
        self.admitted += 1
        acquired = False
        try:
            try:
                await asyncio.wait_for(self.semaphore.acquire(), config.chat_queue_timeout_seconds)
                acquired = True
            except TimeoutError:
                return await JSONResponse(
                    status_code=429,
                    content={"detail": "排队超时，请稍后重试"},
                    headers={"Retry-After": "2"},
                )(scope, receive, send)
            await self.app(scope, receive, send)
        finally:
            if acquired:
                self.semaphore.release()
            self.admitted -= 1
