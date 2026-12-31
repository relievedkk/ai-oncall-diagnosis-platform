"""Exercise the packaged FastAPI server over a real loopback TCP socket.

Run by test_public_signal_release in a separate, isolated release interpreter.
This file uses the standard library and the production dependencies only.
"""

import asyncio
import json
import os
import socket
import sys
import traceback
from pathlib import Path


async def _readiness(http, config, *, available):
    """RabbitMQ management samples consumer counts on a separate interval."""
    headers = {"X-API-Key": config.api_key}
    deadline = asyncio.get_running_loop().time() + 35
    while asyncio.get_running_loop().time() < deadline:
        response = await http.get("/ready", headers=headers)
        if response.status_code == (200 if available else 503):
            data = response.json()["data"]
            if (
                data["postgresql"]["status"] == data["milvus"]["status"] == "connected"
                and data["rabbitmq"]["status"] == "authenticated"
                and data["diagnosis_workers"]["status"]
                == ("available" if available else "unavailable")
                and data["status"] == ("ready" if available else "not_ready")
            ):
                return
        await asyncio.sleep(0.5)
    raise AssertionError("Readiness did not reflect the isolated worker lifecycle")


async def _session(http, root, config):
    async def read(path):
        response = await http.get(path)
        assert response.status_code == 200
        return response

    response = await http.post(
        "/api/auth/login",
        json={"username": config.admin_username, "password": config.admin_password},
    )
    assert response.status_code == 200 and response.json()["user"]["role"] == "admin"
    assert (await read("/api/auth/me")).json()["role"] == "admin"
    assert "public-signals.js" in (await read("/")).text
    for file in ("public-http-v1.json", "public-signals-v1.json", "public-delivery-v1.json"):
        response = await read("/static/" + file)
        assert response.content == (root / "static" / file).read_bytes()
        assert response.json()["production_eligible"] is False

    workspace = (
        await read(
            "/api/aiops/workspace?limit=100&status=completed&alert_status=resolved&activity=true"
        )
    ).json()
    expected = json.loads((root / "static/public-delivery-v1.json").read_bytes())["cycles"]
    ids = [entry["diagnosis_id"] for entry in workspace["jobs"]]
    assert workspace["total"] == len(set(ids)) == len(ids) == expected == 93
    assert workspace["status_counts"]["completed"] == expected
    assert all(entry["alert_status"] == "resolved" for entry in workspace["jobs"])
    for offset in range(0, len(ids), 40):
        page = (await read(f"/api/aiops/jobs?limit=40&offset={offset}")).json()
        assert [entry["diagnosis_id"] for entry in page["jobs"]] == ids[offset : offset + 40]

    for key in (ids[0], ids[len(ids) // 2], ids[-1]):
        path = "/api/aiops/jobs/" + key
        detail = await read(path)
        assert detail.headers["Cache-Control"] == "no-store"
        assert detail.headers["traceparent"].startswith("00-")
        assert detail.json()["report"] == "Offline delivery verification " + key
        trace = (await read(path + "/trace")).json()
        assert {"ingest", "resolved", "publish", "execute"} <= {s["kind"] for s in trace["spans"]}
        assert isinstance((await read(path + "/handoff")).json(), dict)
    assert (await read("/api/aiops/slo?days=7")).json()["days"] == 7
    csrf = http.cookies.get(config.csrf_cookie_name)
    assert csrf
    response = await http.post("/api/auth/logout", headers={"X-CSRF-Token": csrf})
    assert response.status_code == 204
    assert (await http.get("/api/aiops/workspace")).status_code == 401


async def _check_server(root: Path):
    import httpx
    import uvicorn
    from celery.contrib.testing.worker import start_worker

    from app.celery_app import celery_app
    from app.config import config
    from app.main import app

    assert Path(sys.modules["app.main"].__file__).resolve().is_relative_to(root)
    assert config.auth_enabled and config.web_login_enabled
    assert config.admin_username == "rehearsal_admin"
    assert str(config.database_url) == os.environ["DATABASE_URL"]
    assert (
        config.milvus_host == "127.0.0.1" and str(config.milvus_port) == os.environ["MILVUS_PORT"]
    )
    assert config.rabbitmq_management_url.startswith("http://127.0.0.1:")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.setblocking(False)
        port = sock.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=port,
                server_header=False,
                proxy_headers=False,
                access_log=False,
                log_level="error",
                timeout_graceful_shutdown=15,
                lifespan="on",
            )
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            deadline = asyncio.get_running_loop().time() + 90
            while not (server.started or task.done()):
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError("Application startup exceeded the test deadline")
                await asyncio.sleep(0.1)
            assert server.started
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}",
                timeout=20,
                trust_env=False,
                follow_redirects=False,
            ) as http:
                assert (await http.get("/live")).json()["status"] == "alive"
                assert (await http.get("/api/aiops/workspace")).status_code == 401
                assert (await http.get("/ready")).status_code == 401
                assert (await http.get("/")).status_code == 303
                assert (await http.get("/login")).status_code == 200
                # No worker yet. A live API alone must not admit diagnostic traffic.
                await _readiness(http, config, available=False)
                with start_worker(
                    celery_app,
                    perform_ping_check=False,
                    loglevel="ERROR",
                    pool="solo",
                    queues=[config.celery_critical_queue, config.celery_default_queue],
                    shutdown_timeout=35,
                ):
                    await _readiness(http, config, available=True)
                    await _session(http, root, config)
                await _readiness(http, config, available=False)
                assert (await http.get("/live")).status_code == 200
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 35)


def main(root: Path):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from public_signal_delivery import isolate_replay

    isolate_replay()
    assert Path(sys.executable).is_relative_to(root / ".venv") and not (root / ".env").exists()
    sys.path.insert(0, str(root))
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        runner.run(_check_server(root))
    print("release HTTP and worker lifecycle verified", flush=True)


if __name__ == "__main__":
    try:
        main(Path(sys.argv[1]).resolve())
    except Exception as exc:
        print(
            type(exc).__name__,
            [
                (Path(f.filename).name, f.lineno)
                for f in traceback.extract_tb(exc.__traceback__)[-8:]
            ],
            flush=True,
        )
        sys.exit(1)
