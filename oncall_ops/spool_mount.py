"""Prove a non-root Worker and the local CLS uploader share one directory."""

from __future__ import annotations

import argparse
import csv
import io
import os
import re
import secrets
import subprocess
from pathlib import Path, PureWindowsPath

DEFAULT_IMAGE = "ai-oncall-worker:local"
SPOOL_PATH = "CLS_LOG_SPOOL_DOCKER_PATH"
_TARGET = "/app/logs/cls-events"
# Fixed script. No environment values, paths, or file contents become shell code.
_PROBE = """
set -euC
test "$(id -u)" = 10001
cd /app/logs/cls-events
cat "$1" > "$2"
"""


def spool_enabled(env: dict) -> bool:
    return str(env.get("CLS_LOG_SPOOL_ENABLED", "")).strip().lower() in {
        "true",
        "t",
        "1",
        "on",
        "yes",
        "y",
    }


def mount_candidates(folder, configured=""):
    """Use the current data root. Stale drive mappings must never be trusted."""
    paths = []
    if isinstance(folder, PureWindowsPath) and re.fullmatch("[A-Za-z]:", folder.drive):
        paths.append(
            "/run/desktop/mnt/" + folder.drive[0].lower() + "/" + "/".join(folder.parts[1:])
        )
    paths.append(str(folder))
    if configured and (configured.startswith("/") or PureWindowsPath(configured).is_absolute()):
        paths.append(configured)
    return list(dict.fromkeys(paths))


def _bind_spec(path: str) -> str:
    # --mount uses CSV. Quote the whole source field when a folder contains a comma.
    out = io.StringIO()
    csv.writer(out, lineterminator="").writerow(
        ["type=bind", "source=" + path, "target=" + _TARGET]
    )
    return out.getvalue()


def verified_spool_mount(data_root: Path, image: str, run, *, configured: str = "") -> str:
    """Read a random host marker and write it back from an offline disposable container."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,511}", image):
        raise ValueError("Invalid local Worker image")
    folder = (Path(data_root) / "logs" / "cls-events").resolve()
    folder.mkdir(parents=True, exist_ok=True)
    for source in mount_candidates(folder, configured):
        if any(char in source for char in "\0\r\n"):
            continue
        token = secrets.token_hex(24)
        marker = folder / (".oncall-bind-" + secrets.token_hex(16))
        reply = marker.with_suffix(".reply")
        with marker.open("x", encoding="ascii") as stream:
            stream.write(token)
        try:
            run(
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
                    "--mount",
                    _bind_spec(source),
                    "--entrypoint",
                    "sh",
                    image,
                    "-c",
                    _PROBE,
                    "oncall-bind",
                    marker.name,
                    reply.name,
                ],
                timeout=25,
            )
            if not reply.is_symlink() and reply.is_file():
                with reply.open("rb") as stream:
                    if stream.read(len(token) + 1) == token.encode("ascii"):
                        return source
        except (OSError, RuntimeError, subprocess.SubprocessError):
            # Other Docker Desktop installations may use the native spelling.
            continue
        finally:
            marker.unlink(missing_ok=True)
            reply.unlink(missing_ok=True)
    raise RuntimeError(
        "Worker cannot share logs/cls-events with this host. Check the local image, "
        "Docker Desktop drive sharing and write access for UID 10001."
    )


def main(argv=None) -> int:
    from oncall_ops.docker import DockerRunner

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, default=Path(os.getenv("ONCALL_DATA_ROOT", ".")))
    parser.add_argument("--image", default=os.getenv("ONCALL_WORKER_IMAGE") or DEFAULT_IMAGE)
    parser.add_argument("--docker", default="docker")
    args = parser.parse_args(argv)
    try:
        runner = DockerRunner(args.docker)
        path = verified_spool_mount(
            args.data_root, args.image, runner.run, configured=os.getenv(SPOOL_PATH, "")
        )
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
        parser.exit(1, "Worker spool verification failed. Check the image and shared directory.\n")
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
