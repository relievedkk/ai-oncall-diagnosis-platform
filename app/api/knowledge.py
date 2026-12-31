"""Organization-wide knowledge catalog and scoped per-document operations."""

import asyncio
import io
from pathlib import Path as FilePath
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.api import file as files
from app.config import config
from app.db.models import KnowledgeDocumentVersion as Version
from app.db.session import database_manager
from app.services import knowledge_catalog as library
from app.services.organization import allowed_services
from app.services.vector_index_service import UploadConflict
from app.services.vector_store_manager import COLLECTION_NAME, IndexCommitUncertain


async def _shared_access(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    if allowed_services(request) is not None:
        raise HTTPException(403, "团队隔离已启用，当前账号无权使用全局知识库")
    if config.auth_enabled and getattr(request.state, "auth_kind", None) not in {
        "session",
        "api_key",
    }:
        raise HTTPException(401, "请登录后使用知识库")


router = APIRouter(prefix="/knowledge", dependencies=[Depends(_shared_access)])
Identifier = Annotated[str, Path(pattern=r"^[0-9a-f]{64}$")]


class Revision(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")


async def _versions(sources: list[str]) -> dict[str, str] | None:
    if not sources:
        return {}
    statement = select(Version.source, Version.version).where(
        Version.collection_name == COLLECTION_NAME,
        Version.source.in_(sources),
    )
    try:
        async with asyncio.timeout(config.readiness_timeout_seconds):
            async with database_manager.session_factory() as session:
                return dict((await session.execute(statement)).all())
    except (OSError, TimeoutError, SQLAlchemyError):
        return None


async def _catalog(document_id=None):
    try:
        return await asyncio.to_thread(library.catalog, FilePath(files.UPLOAD_DIR), document_id)
    except (OSError, ValueError, RuntimeError) as exc:
        raise HTTPException(503, "文档目录暂不可用，请检查存储配置") from exc


async def _find(document_id: str):
    docs, rejected, _ = await _catalog(document_id)
    if rejected:
        raise HTTPException(409, "文档清单或对象异常，请核对存储")
    if not docs:
        raise HTTPException(404, "文档不存在")
    return docs[0]


@router.get("")
async def documents(
    request: Request,
    q: str = Query("", max_length=128),
    state: Literal["all", "indexed", "pending", "legacy", "unknown", "template"] = "all",
    kind: Literal["all", "txt", "md", "pdf", "docx"] = "all",
    limit: int = Query(15, ge=1, le=100),
    offset: int = Query(0, ge=0, le=100000),
):
    docs, rejected, truncated = await _catalog()
    versions = await _versions([doc.source for doc in docs])
    rows = [doc.summary(versions) for doc in docs]
    query = q.strip().casefold()
    selected = [
        row
        for row in rows
        if (not query or query in f"{row['filename']} {row['title']}".casefold())
        and (state == "all" or row["status"] == state)
        and (kind == "all" or row["format"] == kind)
    ]
    return {
        "items": selected[offset : offset + limit],
        "total": len(selected),
        "count": len(rows),
        "indexed": sum(row["status"] == "indexed" for row in rows),
        "attention": sum(row["status"] in {"legacy", "pending"} for row in rows),
        "rejected": rejected,
        "truncated": truncated,
        "ledger_available": versions is not None,
        "max_upload_bytes": config.max_upload_bytes,
        **files.knowledge_permissions(request),
    }


@router.get("/{document_id}")
async def document_preview(document_id: Identifier, request: Request):
    doc = await _find(document_id)
    try:
        preview = await asyncio.to_thread(library.preview, doc)
    except Exception as exc:
        raise HTTPException(409, "无法预览，请检查文档完整性、内容格式或文件大小") from exc
    return {
        **doc.summary(await _versions([doc.source])),
        **files.knowledge_permissions(request),
        "preview": preview,
    }


@router.post("/{document_id}/rebuild")
async def rebuild(document_id: Identifier, payload: Revision, request: Request):
    if not files.knowledge_permissions(request)["can_rebuild"]:
        raise HTTPException(403, "只有管理员可以重建文档索引")
    doc = await _find(document_id)
    if doc.template or payload.revision != doc.revision:
        raise HTTPException(409, "当前选择无法重建，请刷新后核对文档版本")
    try:
        await asyncio.to_thread(
            files.vector_index_service.rebuild_upload,
            files.UPLOAD_DIR,
            document_id,
            payload.revision,
        )
    except UploadConflict as exc:
        raise HTTPException(409, "文档已更新，请重新核对版本") from exc
    except IndexCommitUncertain as exc:
        raise HTTPException(503, "索引提交结果待确认，请刷新核对版本") from exc
    except Exception as exc:
        raise HTTPException(503, "重建失败，请核对原件、向量服务和数据库连接") from exc
    return {"document_id": document_id, "rebuilt_revision": payload.revision}


@router.post("/{document_id}/publish")
async def publish_template(document_id: Identifier, payload: Revision, request: Request):
    if not files.knowledge_permissions(request)["can_upload"]:
        raise HTTPException(403, "需要值班员或管理员权限")
    doc = await _find(document_id)
    if not doc.template or doc.revision != payload.revision:
        raise HTTPException(409, "手册已更新，请重新核对版本")
    versions = await _versions([doc.source])
    if versions is None:
        raise HTTPException(503, "无法核对已有索引，请稍后重试")
    if versions:
        raise HTTPException(409, "该文件已有目录索引，请由管理员核对")
    try:
        raw = await asyncio.to_thread(library.verified_bytes, doc)
    except (OSError, ValueError) as exc:
        raise HTTPException(409, "示例文件不可用") from exc
    upload = UploadFile(filename=doc.name, file=io.BytesIO(raw))
    return await files.upload_file(upload, expected_revision="new")
