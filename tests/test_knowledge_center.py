"""Knowledge center tests use real manifests and a local substitute for the vector service."""

import json
from contextlib import nullcontext
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.exc import SQLAlchemyError

from app.api import file as files, knowledge
from app.config import config
from app.core.security import RateLimitMiddleware
from app.services import knowledge_catalog, vector_index_service
from app.services.vector_store_manager import IndexCommitUncertain, IndexedChunks

pytestmark = pytest.mark.asyncio


@pytest.fixture
def library(tmp_path, monkeypatch):
    web = FastAPI()
    monkeypatch.setattr(config, "auth_enabled", True)
    monkeypatch.setattr(config, "team_isolation_enabled", False)
    monkeypatch.setattr(config, "oncall_config_root", str(tmp_path))
    monkeypatch.setattr(config, "allowed_index_roots", str(tmp_path))
    monkeypatch.setattr(files, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(vector_index_service, "upload_document_lock", lambda _: nullcontext())
    versions = {}
    fake = SimpleNamespace(role="admin", versions=versions, ledger=True, fail=None, attempts=0)

    def index(source, documents, **kwargs):
        fake.attempts += 1
        if fake.fail:
            raise fake.fail
        versions[source] = str(uuid4())
        return IndexedChunks([str(uuid4())], versions[source])

    async def ledger(sources):
        return {key: versions[key] for key in sources if key in versions} if fake.ledger else None

    monkeypatch.setattr(vector_index_service.vector_store_manager, "replace_documents", index)
    monkeypatch.setattr(knowledge, "_versions", ledger)

    @web.middleware("http")
    async def identify(request, call_next):
        request.state.auth_kind = "api_key" if fake.role == "machine" else "session"
        if fake.role != "machine":
            request.state.principal = SimpleNamespace(role=fake.role, username="sam")
        return await call_next(request)

    web.include_router(knowledge.router, prefix="/api")
    web.include_router(files.router, prefix="/api")
    fake.web = web
    return fake


def client(library):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=library.web), base_url="http://testserver/api/"
    )


async def upload(web, name="Troubleshooting.md", body="service notes", revision="new"):
    return await web.post(
        "upload", files={"file": (name, body.encode())}, data={"expected_revision": revision}
    )


async def test_catalog_preview_filter_and_hidden_paths(library, tmp_path):
    async with client(library) as web:
        result = await upload(web, body="runbook\npassword=sample-private-string\n")
        assert result.status_code == 200
        identity = result.json()["data"]["document_id"]
        assert (await upload(web, "其他.txt")).status_code == 200
        response = await web.get("knowledge?q=trouble&state=indexed&kind=md&limit=1")
        assert response.status_code == 200
        data = response.json()
        assert (data["total"], data["count"], data["indexed"]) == (1, 2, 2)
        assert response.headers["cache-control"] == "no-store"
        doc = data["items"][0]
        assert (
            doc["id"] == identity and doc["index_version"] == library.versions["upload:" + identity]
        )
        detail = (await web.get("knowledge/" + identity)).json()
        assert "runbook" in detail["preview"]["text"]
        assert "sample-private-string" not in json.dumps(detail)
        assert tmp_path.name not in json.dumps(detail)
        assert "storage_path" not in detail
        assert (await web.get("knowledge?offset=1&limit=1")).json()["total"] == 2
        assert (await web.get("knowledge/untrusted-path")).status_code == 422
        assert (await web.get("knowledge/" + "0" * 64)).status_code == 404


async def test_conditional_update_rebuild_and_authorization(library):
    async with client(library) as web:
        library.role = "viewer"
        assert (await upload(web)).status_code == 403
        assert (await web.post("index_directory")).status_code == 403
        library.role = "operator"
        identity = (await upload(web)).json()["data"]["document_id"]
        url = "knowledge/" + identity
        original = (await web.get(url)).json()
        old = {"revision": original["revision"]}
        assert (await web.post(url + "/rebuild", json=old)).status_code == 403
        conflict = await upload(web, body="v2")
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["revision"] == old["revision"]
        assert library.attempts == 1
        assert (await upload(web, body="v2", revision=old["revision"])).status_code == 200
        library.role = "admin"
        assert (await web.post(url + "/rebuild", json=old)).status_code == 409
        assert (await upload(web, body="v3", revision=old["revision"])).status_code == 409
        current = (await web.get(url)).json()
        assert current["preview"]["text"] == "v2"
        assert library.attempts == 2
        command = {"revision": current["revision"]}
        assert (await web.post(url + "/rebuild", json=command)).status_code == 200
        rebuilt = (await web.get(url)).json()
        assert rebuilt["content_hash"] == current["content_hash"]
        assert rebuilt["index_version"] != current["index_version"]
        assert rebuilt["status"] == "indexed"
        library.role = "machine"
        assert (await web.post(url + "/rebuild", json=command)).status_code == 403
        assert (await upload(web, "test.txt")).status_code == 200
        assert RateLimitMiddleware._limit_for_path("/api/" + url + "/rebuild")[0] == "upload"


async def test_uncertain_publication_cannot_claim_older_commit(library):
    async with client(library) as web:
        identity = (await upload(web)).json()["data"]["document_id"]
        url = "knowledge/" + identity
        doc = (await web.get(url)).json()
        library.fail = IndexCommitUncertain("not confirmed")
        result = await upload(web, revision=doc["revision"], body="new instructions")
        assert result.status_code == 503
        candidate = (await web.get(url)).json()
        assert candidate["index_version"] == doc["index_version"]
        assert candidate["status"] == "pending"
        library.ledger = False
        assert (await web.get(url)).json()["status"] == "unknown"
        library.ledger = True
        library.fail = None
        assert (
            await web.post(url + "/rebuild", json={"revision": candidate["revision"]})
        ).status_code == 200
        assert (await web.get(url)).json()["status"] == "indexed"
        next((files.UPLOAD_DIR / ".documents").glob("*.receipt")).unlink()
        assert (await web.get(url)).json()["status"] == "legacy"


async def test_unreadable_catalog_or_hash_never_leaks_content(library, tmp_path):
    async with client(library) as web:
        identity = (await upload(web)).json()["data"]["document_id"]
        url = "knowledge/" + identity
        doc = (await web.get(url)).json()
        manifest = files.UPLOAD_DIR / ".documents" / f"{identity}.json"
        content = json.loads(manifest.read_bytes())
        obj = files.UPLOAD_DIR / content["storage_path"]
        obj.write_text("internal-document", encoding="utf-8")
        result = await web.get(url)
        assert result.status_code == 409 and "internal-document" not in result.text
        assert (
            await web.post(url + "/rebuild", json={"revision": doc["revision"]})
        ).status_code == 503
        content["storage_path"] = "../private.txt"
        (tmp_path / "private.txt").write_text("internal-document", encoding="utf-8")
        manifest.write_text(json.dumps(content), encoding="utf-8")
        assert (await web.get(url)).status_code == 409
        result = (await web.get("knowledge")).json()
        assert result["rejected"] == 1 and result["items"] == []
        assert library.attempts == 1


async def test_publishing_a_checked_in_template_requires_explicit_action(library, tmp_path):
    folder = tmp_path / "aiops-docs"
    folder.mkdir()
    (folder / "cpu_high_usage.md").write_text("CPU guide", encoding="utf-8")
    (folder / "secret.md").write_text("Not a template", encoding="utf-8")
    async with client(library) as web:
        result = (await web.get("knowledge")).json()
        assert result["count"] == 1 and library.attempts == 0
        item = result["items"][0]
        assert item["template"] and item["status"] == "template"
        url = "knowledge/" + item["id"]
        command = {"revision": item["revision"]}
        assert (await web.get(url)).json()["preview"]["text"] == "CPU guide"
        assert (await web.post(url + "/publish", json=command)).status_code == 200
        assert (await web.post(url + "/publish", json=command)).status_code == 409
        assert library.attempts == 1
        assert (await web.get(url)).json()["status"] == "indexed"


async def test_team_scoped_users_are_denied_shared_data(library, monkeypatch):
    monkeypatch.setattr(knowledge, "allowed_services", lambda request: frozenset({"team-app"}))
    monkeypatch.setattr(files, "allowed_services", lambda request: frozenset({"team-app"}))
    async with client(library) as web:
        assert (await upload(web)).status_code == 403
        assert (await web.get("knowledge")).status_code == 403
        assert (await web.post("index_directory")).status_code == 403
        assert library.attempts == 0


async def test_ledger_failure_is_distinct_from_an_empty_catalog(monkeypatch):
    def failure():
        raise SQLAlchemyError("offline")

    monkeypatch.setattr(knowledge.database_manager, "session_factory", failure)
    assert await knowledge._versions([]) == {}
    assert await knowledge._versions(["upload:example"]) is None


async def test_preview_bounded_even_for_long_documents(library):
    async with client(library) as web:
        identity = (await upload(web, body="A " * 8000)).json()["data"]["document_id"]
        doc = (await web.get("knowledge/" + identity)).json()
        assert doc["preview"]["truncated"]
        assert len(doc["preview"]["text"]) == knowledge_catalog.PREVIEW_LIMIT
