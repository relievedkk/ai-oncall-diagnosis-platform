"""Pinned public datasets. Only explicit fetches may contact the three upstreams."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

from app.models.alerts import canonical_alert_timestamp, parse_alert_timestamp

HERE = Path(__file__).parent
MANIFEST = HERE / "public_signal_sources_v1.json"
FROZEN = HERE / "public_signal_history_v1.json"
HISTORY_URL = "https://status.cloud.google.com/incidents.json"
MAX_PINNED = 512 * 1024
MAX_HISTORY = 12 * 1024 * 1024
DEFAULT_CACHE = Path(".runtime/public-signals-v1")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def packed(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("refusing to overwrite a linked artifact")
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            tmp = Path(out.name)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        tmp.replace(path)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def read_small(path: Path, maximum: int) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{path.name}: missing or linked file, run fetch first")
    with path.open("rb") as f:
        raw = f.read(maximum + 1)
    if not raw or len(raw) > maximum:
        raise ValueError(f"{path.name}: empty or oversized")
    return raw


def sources() -> dict[str, tuple[str, str]]:
    pins = json.loads(MANIFEST.read_bytes())
    entries = {}
    for revision in ("nab_revision", "loghub_revision"):
        if not re.fullmatch("[0-9a-f]{40}", pins[revision]):
            raise ValueError("an immutable data revision is required")
    nab = f"https://raw.githubusercontent.com/numenta/NAB/{pins['nab_revision']}/"
    bgl = f"https://raw.githubusercontent.com/logpai/loghub/{pins['loghub_revision']}/"
    fixed = {
        "NAB-LICENSE.txt": nab + "LICENSE.txt",
        "Loghub-LICENSE.txt": bgl + "LICENSE",
        "BGL_2k.log": bgl + "BGL/BGL_2k.log",
        "combined_windows.json": nab + "labels/combined_windows.json",
    }
    for name, digest in pins["checksums"].items():
        if name in fixed:
            url = fixed[name]
        elif re.fullmatch(r"[A-Za-z0-9_-]{1,100}\.csv", name):
            url = nab + "data/realAWSCloudwatch/" + name
        else:
            raise ValueError("unexpected dataset path")
        if not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("invalid data digest")
        entries[name] = (url, digest)
    if not fixed.keys() <= entries.keys() or len(entries) != 21:
        raise ValueError("incomplete dataset manifest")
    return entries


def _download(client: httpx.Client, url: str, maximum: int) -> bytes:
    for attempt in range(3):
        try:
            with client.stream("GET", url) as response:
                response.raise_for_status()
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ValueError("unexpected content encoding")
                data = bytearray()
                for block in response.iter_bytes(32768):
                    if len(data) + len(block) > maximum:
                        raise ValueError("download exceeds local limit")
                    data.extend(block)
                return bytes(data)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise
        except httpx.TransportError:
            if attempt == 2:
                raise
        time.sleep(attempt + 1)
    raise RuntimeError("download failed")


def _public_id(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ValueError("missing stable incident or product ID")
    return sha(value.encode())[:20]


def project_history(raw: bytes) -> dict:
    """Retain only identifiers, incident boundaries and severity, never narrative text."""
    items = json.loads(raw)
    if not isinstance(items, list) or not 1 <= len(items) <= 2000:
        raise ValueError("invalid public history")
    seen = set()
    resolved = []
    active = 0
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("invalid incident")
        key = _public_id(item.get("id"))
        if key in seen:
            raise ValueError("duplicate incident")
        seen.add(key)
        start = canonical_alert_timestamp(item.get("begin"))
        if item.get("end") in (None, ""):
            active += 1
            continue
        end = canonical_alert_timestamp(item.get("end"))
        if parse_alert_timestamp(end) < parse_alert_timestamp(start):
            raise ValueError("invalid incident bounds")
        products = item.get("affected_products")
        if not isinstance(products, list) or not 1 <= len(products) <= 1000:
            raise ValueError("missing affected products")
        ids = sorted({_public_id(p.get("id")) for p in products if isinstance(p, dict)})
        if len(ids) != len(products):
            raise ValueError("duplicate or invalid product")
        severity = item.get("severity")
        if severity not in ("low", "medium", "high"):
            raise ValueError("unsupported incident severity")
        resolved.append(
            {"id": key, "begin": start, "end": end, "severity": severity, "products": ids}
        )
    if not resolved or sum(len(row["products"]) for row in resolved) > 5000:
        raise ValueError("no completed incidents or too many product projections")
    return {
        "source": HISTORY_URL,
        "source_sha256": sha(raw),
        "active_excluded": active,
        "incidents": sorted(resolved, key=lambda item: (item["begin"], item["id"])),
    }


def frozen_history() -> dict:
    """Verify the canonical projection independently of checkout line endings."""
    history = json.loads(read_small(FROZEN, MAX_HISTORY))
    if sha(packed(history)) != json.loads(MANIFEST.read_bytes())["frozen_history_sha256"]:
        raise ValueError("checksum mismatch: frozen public history")
    return history


def fetch(cache: Path, *, refresh_history: bool = False, frozen: bool = False) -> None:
    """Fail closed on changed cached files. Update history only after validating its schema."""
    if frozen and refresh_history:
        raise ValueError("frozen history and history refresh are mutually exclusive")
    if frozen:
        frozen_history()
    cache.mkdir(parents=True, exist_ok=True)
    with httpx.Client(
        timeout=25,
        trust_env=False,
        follow_redirects=False,
        headers={"Accept-Encoding": "identity", "User-Agent": "OnCall-public-functional-tests/1"},
    ) as client:
        pins = sources()
        for name, (url, digest) in sorted(
            pins.items(), key=lambda pair: ("LICENSE" not in pair[0], pair[0])
        ):
            path = cache / name
            exists = path.exists()
            data = read_small(path, MAX_PINNED) if exists else _download(client, url, MAX_PINNED)
            if sha(data) != digest:
                raise ValueError(f"checksum mismatch: {name}")
            if not exists:
                write_atomic(path, data)
        if frozen:
            return
        history = cache / "incidents.json"
        if history.exists():
            project_history(read_small(history, MAX_HISTORY))
        if refresh_history or not history.exists():
            raw = _download(client, HISTORY_URL, MAX_HISTORY)
            project_history(raw)
            write_atomic(history, raw)


def load_inputs(cache: Path, *, frozen: bool = False) -> tuple[dict[str, bytes], dict]:
    data = {}
    for name, (_, digest) in sources().items():
        raw = read_small(cache / name, MAX_PINNED)
        if sha(raw) != digest:
            raise ValueError(f"checksum mismatch: {name}")
        data[name] = raw
    if frozen:
        history = frozen_history()
    else:
        history = project_history(read_small(cache / "incidents.json", MAX_HISTORY))
    return data, history
