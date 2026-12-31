"""Include exactly the configured service catalog in a Worker release."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

CATALOG = "config/service_catalog.json"
_LIMIT = 2 * 1024 * 1024
_SENSITIVE = re.compile(
    r"password|passwd|secret|apikey|token|authorization|cookie|privatekey|databaseurl|brokerurl",
    re.IGNORECASE,
)
# No application import, network or provider initialization in the probe.
_IMAGE_DIGEST = (
    "import hashlib,pathlib;"
    "print(hashlib.sha256(pathlib.Path('/app/config/service_catalog.json').read_bytes()).hexdigest())"
)


class CatalogError(ValueError):
    pass


def configured_catalog(config_root: Path, environment: dict) -> Path:
    return Path(config_root) / (environment.get("SERVICE_CATALOG_PATH") or CATALOG)


def _sensitive_key(name: str) -> bool:
    return bool(_SENSITIVE.search(re.sub("[^a-zA-Z0-9]", "", name)))


def _sensitive_fields(node, redact) -> bool:
    if isinstance(node, dict):
        return any(
            _sensitive_key(k) or redact(k) != k or _sensitive_fields(v, redact)
            for k, v in node.items()
        )
    if isinstance(node, list):
        return any(_sensitive_fields(v, redact) for v in node)
    # Always scan decoded strings. JSON escaping can conceal exact matches to
    # configured credentials. Field-name heuristics do not apply to service IDs.
    return isinstance(node, str) and (redact(node) != node or "PRIVATE KEY-----" in node)


def _unique(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise CatalogError("Duplicate service catalog field")
    return values


def _read(path: Path) -> bytes:
    try:
        if any(
            p.is_symlink() or getattr(p.lstat(), "st_file_attributes", 0) & 0x400
            for p in (path, *path.parents)
        ):
            raise CatalogError("Service catalog path contains a link or junction")
        if not path.is_file():
            raise CatalogError("Service catalog must be a regular file")
        with path.open("rb") as stream:
            data = stream.read(_LIMIT + 1)
        if not data or len(data) > _LIMIT:
            raise CatalogError("Invalid service catalog size")
        return data
    except OSError:
        raise CatalogError("Unable to read the configured service catalog") from None


def _check_content(data: bytes, environment) -> None:
    from oncall_logging.redaction import make_redactor

    try:
        payload = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique)
        services = payload["services"]
        redactor = make_redactor(
            v
            for k, v in (os.environ if environment is None else environment).items()
            if _sensitive_key(k) or k.endswith(("_PASS", "_KEY"))
        )
        if (
            not isinstance(services, dict)
            or set(payload) != {"services"}
            or any(
                redactor(name) != name or _sensitive_fields(entry, redactor)
                for name, entry in services.items()
            )
        ):
            raise CatalogError("Refusing an invalid catalog or embedded credentials")
    except (ValueError, RecursionError, KeyError, TypeError):
        raise CatalogError(
            "Check the service catalog structure and remove embedded credentials"
        ) from None


def stage_catalog(source: Path, target: Path, *, environment=None, python=None) -> None:
    data = _read(source)
    _check_content(data, environment)
    target.write_bytes(data)
    # Run the trusted local, provider-independent schema check on the bytes
    # actually copied, never a script supplied by the release being packaged.
    schema = Path(__file__).resolve().parents[1] / "app/services/catalog_schema.py"
    try:
        checked = subprocess.run(
            [python or sys.executable, "-I", "-B", str(schema), str(target)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
            shell=False,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except (OSError, subprocess.SubprocessError):
        raise CatalogError(
            "Unable to run service catalog preflight with the project Python"
        ) from None
    if checked.returncode:
        raise CatalogError(
            "Service catalog preflight failed; run python -m app.services.catalog_schema"
        )


def check_workspace_catalog(root: Path, environment: dict) -> None:
    """Unversioned Compose builds must match the native service configuration."""
    if not (root / "Dockerfile.worker").is_file():
        return
    config = Path(environment.get("ONCALL_CONFIG_ROOT") or root)
    source = _read(root / CATALOG)
    if source != _read(configured_catalog(config, environment)):
        raise CatalogError(
            "Local Worker catalog differs from SERVICE_CATALOG_PATH. "
            "Synchronize the checkout catalog or deploy a packaged release."
        )
    _check_content(source, environment)


def release_catalog(manifest):
    """Return the required digest for every release that builds a Worker."""
    files = manifest.get("files", {})
    if "Dockerfile.worker" not in files:
        return None
    if CATALOG not in files:
        raise CatalogError("Repackage the Worker with its service catalog before deployment")
    return files[CATALOG]


def check_pinned_catalog(record, manifest):
    """An active or rollback release must retain the catalog it was built with."""
    digest = release_catalog(manifest)
    if record.get("catalog_sha256") != digest:
        raise CatalogError("Release pointer and packaged service catalog differ")
    return digest


def check_active_catalog(manifest, config_root, environment):
    """Refuse to deploy a package built before a change to the input catalog."""
    digest = release_catalog(manifest)
    if digest is None:
        return None
    active = _read(configured_catalog(config_root, environment))
    if hashlib.sha256(active).hexdigest() != digest:
        raise CatalogError(
            "API service catalog differs from this Worker release; check SERVICE_CATALOG_PATH"
        )
    return digest


def check_image_catalog(run, image: str, expected: str) -> None:
    actual = run(
        [
            "run",
            "--rm",
            "--pull",
            "never",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--entrypoint",
            "python",
            image,
            "-I",
            "-B",
            "-c",
            _IMAGE_DIGEST,
        ],
        timeout=30,
    )
    if actual.strip() != expected:
        raise CatalogError("Built Worker does not contain the release service catalog")
