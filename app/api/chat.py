"""对话接口

提供基于 RAG Agent 的普通对话和流式对话接口
"""

import json

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from loguru import logger
from sse_starlette.sse import EventSourceResponse

from app.agent.mcp_client import format_exception_chain
from app.models.request import ChatRequest, ClearRequest
from app.models.response import ApiResponse, SessionInfoResponse
from app.services.conversation_memory import CONTEXT_LIMIT_MESSAGE, ContextBudgetExceeded
from app.services.rag_agent_service import rag_agent_service, shared_quota_error_event
from app.services.shared_model_quota import SharedQuotaExceeded, SharedQuotaUnavailable
from app.services.usage_feedback import InteractionTracker

router = APIRouter()


def _session_thread_id(request: Request, session_id: str) -> str:
    """Client session IDs identify a conversation only within its principal."""
    principal = getattr(request.state, "principal", None)
    if getattr(request.state, "auth_kind", None) == "session" and principal is not None:
        return f"chat:user:{principal.user_id}:{session_id}"
    scope = "machine" if getattr(request.state, "auth_kind", None) == "api_key" else "local"
    return f"chat:{scope}:{session_id}"


@router.post("/chat")
async def chat(request: ChatRequest, http_request: Request):
    """快速对话接口
    {
        "code": 200,
        "message": "success",
        "data": {
            "success": true,
            "answer": "回答内容",
            "errorMessage": null
        }
    }

    Args:
        request: 对话请求

    Returns:
        统一格式的对话响应
    """
    try:
        logger.info("[会话 {}] 收到快速对话请求，长度={}", request.id, len(request.question))
        async with InteractionTracker(http_request, request.id) as interaction:
            answer = await rag_agent_service.query(
                request.question, session_id=_session_thread_id(http_request, request.id)
            )
            interaction.content(answer)
            interaction.status = "completed"

        logger.info(f"[会话 {request.id}] 快速对话完成")

        return {
            "code": 200,
            "message": "success",
            "data": {
                "success": True,
                "answer": answer,
                "errorMessage": None,
                "interaction_id": interaction.identity,
            },
        }

    except (SharedQuotaExceeded, SharedQuotaUnavailable) as exc:
        event = shared_quota_error_event(exc)
        status = 429 if isinstance(exc, SharedQuotaExceeded) else 503
        return JSONResponse(
            status_code=status,
            headers={"Retry-After": str(event["retry_after"])},
            content={
                "code": status,
                "message": "error",
                "data": {
                    "success": False,
                    "answer": None,
                    "errorMessage": event["data"],
                    "error_code": event["error_code"],
                    "retry_after": event["retry_after"],
                },
            },
        )
    except ContextBudgetExceeded:
        return JSONResponse(
            status_code=413,
            content={
                "code": 413,
                "message": "请缩小问题或工具查询范围",
                "data": {
                    "success": False,
                    "answer": None,
                    "errorMessage": CONTEXT_LIMIT_MESSAGE,
                    "error_code": "context_limit",
                },
            },
        )
    except Exception as e:
        logger.error(f"对话接口错误: {e}")
        return JSONResponse(
            status_code=503,
            content={
                "code": 503,
                "message": "error",
                "data": {"success": False, "answer": None, "errorMessage": "对话服务暂时不可用"},
            },
        )


@router.post("/chat_stream")
async def chat_stream(request: ChatRequest, http_request: Request):
    """流式对话接口（基于 RAG Agent，SSE）

    返回 SSE 格式，data 字段为 JSON：

    工具调用事件:
    event: message
    data: {"type":"tool_call","data":{"tool":"工具名","status":"start|end","input":{...}}}

    内容流式事件:
    event: message
    data: {"type":"content","data":"内容块"}

    完成事件:
    event: message
    data: {"type":"done","data":{"answer":"完整答案","tool_calls":[...]}}

    Args:
        request: 对话请求

    Returns:
        SSE 事件流
    """
    logger.info("[会话 {}] 收到流式对话请求，长度={}", request.id, len(request.question))

    async def event_generator():
        try:
            async with InteractionTracker(http_request, request.id) as interaction:
                async for chunk in rag_agent_service.query_stream(
                    request.question, session_id=_session_thread_id(http_request, request.id)
                ):
                    chunk_type = chunk.get("type", "unknown")
                    chunk_data = chunk.get("data", None)

                    if chunk_type == "content" and isinstance(chunk_data, str):
                        interaction.content(chunk_data)
                    elif chunk_type == "error":
                        interaction.status = "failed"
                    elif chunk_type == "complete" and interaction.status != "failed":
                        interaction.status = "completed"
                        await interaction.persist()
                        chunk_data = {
                            **(chunk_data if isinstance(chunk_data, dict) else {}),
                            "interaction_id": interaction.identity,
                        }

                    # 处理调试类型消息（新增）
                    if chunk_type == "debug":
                        # 调试信息，可以选择发送或忽略
                        yield {
                            "event": "message",
                            "data": json.dumps(
                                {
                                    "type": "debug",
                                    "node": chunk.get("node", "unknown"),
                                    "message_type": chunk.get("message_type", "unknown"),
                                },
                                ensure_ascii=False,
                            ),
                        }
                    elif chunk_type == "tool_call":
                        # 发送工具调用事件（可选，前端可以显示工具调用状态）
                        yield {
                            "event": "message",
                            "data": json.dumps(
                                {"type": "tool_call", "data": chunk_data}, ensure_ascii=False
                            ),
                        }
                    elif chunk_type == "search_results":
                        # 发送检索结果（可选，前端可以忽略）
                        yield {
                            "event": "message",
                            "data": json.dumps(
                                {"type": "search_results", "data": chunk_data}, ensure_ascii=False
                            ),
                        }
                    elif chunk_type == "content":
                        # 发送内容块 - 关键：data 必须是 JSON 字符串
                        yield {
                            "event": "message",
                            "data": json.dumps(
                                {"type": "content", "data": chunk_data}, ensure_ascii=False
                            ),
                        }
                    elif chunk_type == "complete":
                        # 发送完成信号
                        yield {
                            "event": "message",
                            "data": json.dumps(
                                {"type": "done", "data": chunk_data}, ensure_ascii=False
                            ),
                        }
                    elif chunk_type == "error":
                        # 发送错误信息
                        error_event = {"type": "error", "data": "对话服务暂时不可用"}
                        if chunk.get("error_code") == "context_limit":
                            error_event = {
                                "type": "error",
                                "data": CONTEXT_LIMIT_MESSAGE,
                                "error_code": "context_limit",
                            }
                        if chunk.get("error_code") in {
                            "shared_model_quota_exceeded",
                            "shared_model_quota_unavailable",
                        }:
                            error_event = {
                                "type": "error",
                                "data": chunk_data,
                                "error_code": chunk["error_code"],
                                "retry_after": chunk["retry_after"],
                            }
                        yield {
                            "event": "message",
                            "data": json.dumps(error_event, ensure_ascii=False),
                        }

            logger.info(f"[会话 {request.id}] 流式对话完成")

        except (SharedQuotaExceeded, SharedQuotaUnavailable) as exc:
            yield {
                "event": "message",
                "data": json.dumps(shared_quota_error_event(exc), ensure_ascii=False),
            }
        except Exception as e:
            logger.error(f"流式对话接口错误: {format_exception_chain(e)}")
            yield {
                "event": "message",
                "data": json.dumps(
                    {"type": "error", "data": "对话服务暂时不可用"}, ensure_ascii=False
                ),
            }

    return EventSourceResponse(event_generator())


@router.post("/chat/clear", response_model=ApiResponse)
async def clear_session(request: ClearRequest, http_request: Request):
    """清空会话历史

    Args:
        request: 清空请求

    Returns:
        操作结果
    """
    try:
        success = await rag_agent_service.clear_session(
            _session_thread_id(http_request, request.session_id)
        )
        logger.info(f"清空会话: {request.session_id}, 结果: {success}")

        return ApiResponse(
            status="success" if success else "error",
            message="会话已清空" if success else "清空会话失败",
            data=None,
        )

    except Exception as e:
        logger.error(f"清空会话错误: {e}")
        raise HTTPException(status_code=500, detail="清空会话失败") from e


@router.get("/chat/session/{session_id}", response_model=SessionInfoResponse)
async def get_session_info(session_id: str, request: Request) -> SessionInfoResponse:
    """查询会话历史

    Args:
        session_id: 会话 ID

    Returns:
        会话信息
    """
    try:
        history = await rag_agent_service.get_session_history(
            _session_thread_id(request, session_id)
        )

        return SessionInfoResponse(
            session_id=session_id, message_count=len(history), history=history
        )

    except Exception as e:
        logger.error(f"获取会话信息错误: {e}")
        raise HTTPException(status_code=500, detail="获取会话信息失败") from e
