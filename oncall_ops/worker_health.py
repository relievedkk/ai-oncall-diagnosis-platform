"""Celery consumer lifecycle, imported only by the Kubernetes workers."""

import os
from pathlib import Path

from celery.signals import heartbeat_sent, worker_init, worker_ready, worker_shutting_down


def _mark(name: str, *, clear=False):
    directory = os.environ.get("ONCALL_POD_STATE")
    if not directory:
        return
    path = Path(directory) / name
    if clear:
        path.unlink(missing_ok=True)
    else:
        path.touch()


@worker_init.connect
def starting(**kwargs):
    _mark("started", clear=True)
    _mark("heartbeat", clear=True)


@worker_ready.connect
def ready(**kwargs):
    _mark("started")


@heartbeat_sent.connect
def heartbeat(**kwargs):
    _mark("heartbeat")


@worker_shutting_down.connect
def draining(**kwargs):
    _mark("started", clear=True)
