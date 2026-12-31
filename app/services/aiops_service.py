"""
通用 Plan-Execute-Replan 服务
基于 LangGraph 官方教程实现
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any

from langgraph.graph import END, StateGraph
from langgraph.types import Overwrite
from loguru import logger

from app.agent.aiops import PlanExecuteState, executor, planner, replanner
from app.agent.aiops.runtime import current_runtime
from app.core.checkpoint import checkpoint_manager
from app.core.production_evidence import permits_proposal
from app.harness.contracts import parse_action_intent
from app.repositories.diagnosis import DiagnosisLeaseLostError

# 节点名称常量
NODE_PLANNER = "planner"
NODE_EXECUTOR = "executor"
NODE_REPLANNER = "replanner"


class AIOpsService:
    """通用 Plan-Execute-Replan 服务"""

    def __init__(self):
        """初始化服务"""
        self.checkpointer = None
        self.graph = None
        self._initialize_lock = asyncio.Lock()
        logger.info("Plan-Execute-Replan Service 初始化完成")

    async def initialize(self) -> None:
        """Initialize the durable checkpointer and compile the graph once."""
        if self.graph is not None:
            return
        async with self._initialize_lock:
            if self.graph is not None:
                return
            self.checkpointer = await checkpoint_manager.initialize()
            self.graph = self._build_graph(self.checkpointer)

    async def has_pending_execution(self, session_id: str) -> bool:
        """Resume worker retries only when a checkpoint still has runnable nodes."""
        await self.initialize()
        if self.graph is None:
            raise RuntimeError("AIOps graph initialization failed")
        checkpoint = await self.graph.aget_state({"configurable": {"thread_id": session_id}})
        return bool(checkpoint and checkpoint.next)

    def _build_graph(self, checkpointer):
        """构建 Plan-Execute-Replan 工作流"""
        logger.info("构建工作流图...")

        # 创建状态图
        workflow = StateGraph(PlanExecuteState)

        # 添加节点
        workflow.add_node(NODE_PLANNER, planner)  # 制定计划
        workflow.add_node(NODE_EXECUTOR, executor)  # 执行步骤
        workflow.add_node(NODE_REPLANNER, replanner)  # 重新规划

        # 设置入口点
        workflow.set_entry_point(NODE_PLANNER)

        # 定义边
        workflow.add_edge(NODE_PLANNER, NODE_EXECUTOR)  # planner -> executor
        workflow.add_edge(NODE_EXECUTOR, NODE_REPLANNER)  # executor -> replanner

        # replanner 的条件边
        def should_continue(state: PlanExecuteState) -> str:
            """判断是否继续执行"""
            # 如果已经生成了最终响应，结束
            if state.get("response"):
                logger.info("已生成最终响应，结束流程")
                return END

            # 如果还有计划步骤，继续执行
            plan = state.get("plan", [])
            if plan:
                logger.info(f"继续执行，剩余 {len(plan)} 个步骤")
                return NODE_EXECUTOR

            # 计划为空但没有响应，返回 replanner 生成响应
            logger.info("计划执行完毕，生成最终响应")
            return END

        workflow.add_conditional_edges(
            NODE_REPLANNER, should_continue, {NODE_EXECUTOR: NODE_EXECUTOR, END: END}
        )

        # 编译工作流
        compiled_graph = workflow.compile(checkpointer=checkpointer)

        logger.info("工作流图构建完成")
        return compiled_graph

    async def execute(
        self,
        user_input: str,
        session_id: str = "default",
        *,
        resume: bool = False,
        manual_scan: bool = False,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """
        执行 Plan-Execute-Replan 流程

        Args:
            user_input: 用户的任务描述
            session_id: 会话ID
            resume: 恢复同一任务的检查点；默认启动一次独立诊断
            manual_scan: 使用仅供手动告警巡检的有界只读计划

        Yields:
            Dict[str, Any]: 流式事件
        """
        logger.info("[会话 {}] 开始执行任务，输入长度={}", session_id, len(user_input))

        try:
            await self.initialize()
            if self.graph is None:
                raise RuntimeError("AIOps graph initialization failed")
            # 初始化状态
            initial_state: dict[str, Any] | None = {
                "input": user_input,
                "manual_scan": manual_scan,
                "plan": [],
                "past_steps": Overwrite([]),
                "evidence": Overwrite(list(current_runtime().initial_evidence)),
                "response": "",
                "diagnosis_result": None,
                "task_scope": current_runtime().task_scope or session_id,
                "target_service": current_runtime().target_service,
                "authority_outcome": "",
                "tool_stop_reason": "",
                "tool_guard_events": [],
                "skipped_steps": [],
                "termination_reason": "",
                "remediation": None,
                "harness_error": "",
                "execution_errors": Overwrite([]),
            }

            # 流式执行工作流
            config_dict = {"configurable": {"thread_id": session_id}}
            execution_errors: list[str] = []
            if resume:
                checkpoint = await self.graph.aget_state(config_dict)
                if checkpoint and checkpoint.values:
                    initial_state = None
                    execution_errors = list(checkpoint.values.get("execution_errors", []))

            async with aclosing(
                self.graph.astream(input=initial_state, config=config_dict, stream_mode="updates")
            ) as stream:
                async for event in stream:
                    # 解析事件
                    for node_name, node_output in event.items():
                        logger.info(f"节点 '{node_name}' 输出事件")
                        if node_output:
                            execution_errors.extend(node_output.get("execution_errors", []))

                        # 根据节点类型生成不同的事件
                        if node_name == NODE_PLANNER:
                            yield self._format_planner_event(node_output)

                        elif node_name == NODE_EXECUTOR:
                            yield self._format_executor_event(node_output)

                        elif node_name == NODE_REPLANNER:
                            report_state = (
                                {**node_output, "execution_errors": execution_errors}
                                if node_output
                                else node_output
                            )
                            replanner_event = self._format_replanner_event(report_state)
                            yield replanner_event
                            remediation = replanner_event.get("remediation")
                            if replanner_event.get("type") == "report" and remediation:
                                yield {
                                    "type": "remediation_proposed",
                                    "stage": "remediation_proposed",
                                    "message": (
                                        "A bounded remediation was proposed for policy evaluation"
                                    ),
                                    "remediation": remediation,
                                }
                            if replanner_event.get("harness_error"):
                                yield {
                                    "type": "harness_error",
                                    "stage": "remediation_validation",
                                    "message": "Invalid remediation proposal was discarded",
                                    "reason": replanner_event["harness_error"],
                                }

            # 获取最终状态
            final_state = await self.graph.aget_state(config_dict)
            final_response = ""

            # 安全地获取响应（处理 values 可能为 None 的情况）
            if final_state and final_state.values:
                final_response = final_state.values.get("response", "")
                diagnosis_result = final_state.values.get("diagnosis_result")
                errors = final_state.values.get("execution_errors", [])
                if errors:
                    yield {
                        "type": "error",
                        "stage": "error",
                        "message": "任务部分步骤执行失败，已保留收集到的证据和报告",
                        "errors": errors,
                        "response": final_response,
                        "diagnosis_result": diagnosis_result,
                    }
                    return
            if not final_response:
                raise RuntimeError("任务未生成最终报告")

            # 发送完成事件
            yield {
                "type": "complete",
                "stage": "complete",
                "message": "任务执行完成",
                "response": final_response,
                "diagnosis_result": (
                    final_state.values.get("diagnosis_result")
                    if final_state and final_state.values
                    else None
                ),
            }

            logger.info(f"[会话 {session_id}] 任务执行完成")

        except DiagnosisLeaseLostError:
            raise
        except Exception as e:
            logger.error(f"[会话 {session_id}] 任务执行失败: {e}", exc_info=True)
            from app.agent.aiops.replanner import _partial_result
            from app.core.data_safety import ModelBudgetExceeded, ModelInputRejected

            outcome = (
                "budget_exhausted"
                if isinstance(e, (ModelBudgetExceeded, ModelInputRejected))
                else "dependency_failed"
            )
            partial = _partial_result(
                {"task_scope": current_runtime().task_scope or session_id},
                outcome,
                "execution_exception",
            )
            yield {
                "type": "error",
                "stage": "error",
                "message": f"任务执行出错: {str(e)}",
                **partial,
            }

    async def diagnose(
        self, session_id: str = "default", *, resume: bool = False
    ) -> AsyncGenerator[dict[str, Any], None]:
        """
        AIOps 诊断接口（兼容旧接口）

        Args:
            session_id: 会话ID

        Yields:
            Dict[str, Any]: 诊断过程的流式事件
        """
        from app.agent.aiops.manual import MANUAL_TASK

        runtime = current_runtime()
        scan = (
            runtime.context == "production"
            and not runtime.target_service
            and not runtime.initial_plan
            and runtime.tools is None
        )
        async with aclosing(
            self.execute(MANUAL_TASK, session_id, resume=resume, manual_scan=scan)
        ) as events:
            async for event in events:
                # 转换事件格式以兼容旧的 API
                if event.get("type") == "complete":
                    # 将 response 包装为 diagnosis 格式
                    yield {
                        "type": "complete",
                        "stage": "diagnosis_complete",
                        "message": "诊断流程完成",
                        "diagnosis": {"status": "completed", "report": event.get("response", "")},
                        "diagnosis_result": event.get("diagnosis_result"),
                    }
                else:
                    yield event

    def _format_planner_event(self, state: dict | None) -> dict:
        """格式化 Planner 节点事件"""
        if not state:
            return {"type": "status", "stage": "planner", "message": "规划节点执行中"}

        plan = state.get("plan", [])

        return {
            "type": "plan",
            "stage": "plan_created",
            "message": f"执行计划已制定，共 {len(plan)} 个步骤",
            "plan": plan,
        }

    def _format_executor_event(self, state: dict | None) -> dict:
        """格式化 Executor 节点事件"""
        if not state:
            return {"type": "status", "stage": "executor", "message": "执行节点运行中"}

        plan = state.get("plan", [])
        past_steps = state.get("past_steps", [])
        tool_evidence = state.get("evidence", [])

        if past_steps:
            last_step, result = past_steps[-1]
            return {
                "type": "step_complete",
                "stage": "step_executed",
                "message": f"步骤执行完成 ({len(past_steps)}/{len(past_steps) + len(plan)})",
                "current_step": last_step,
                # 完整步骤输出会作为诊断证据持久化；前端可按需只展示摘要。
                "result": result,
                "result_preview": str(result)[:500],
                "remaining_steps": len(plan),
                "tool_evidence": tool_evidence,
                **(
                    {"tool_guard_events": state["tool_guard_events"]}
                    if state.get("tool_guard_events")
                    else {}
                ),
            }
        else:
            return {"type": "status", "stage": "executor", "message": "开始执行步骤"}

    def _format_replanner_event(self, state: dict | None) -> dict:
        """格式化 Replanner 节点事件"""
        if not state:
            return {"type": "status", "stage": "replanner", "message": "评估节点运行中"}

        response = state.get("response", "")
        plan = state.get("plan", [])
        skipped_steps = state.get("skipped_steps", [])
        termination_reason = state.get("termination_reason", "")

        if response:
            # 已生成最终响应
            event = {
                "type": "report",
                "stage": "final_report",
                "message": (
                    "未发现活跃告警，已生成范围受限的扫描报告"
                    if termination_reason == "no_active_alerts"
                    else "最终报告已生成"
                ),
                "report": response,
                "skipped_steps": skipped_steps,
                "termination_reason": termination_reason,
            }
            if state.get("diagnosis_result") is not None:
                event["diagnosis_result"] = state["diagnosis_result"]
            raw_remediation = (
                state.get("remediation")
                if not state.get("execution_errors") and current_runtime().context == "production"
                else None
            )
            if raw_remediation is not None:
                try:
                    intent = parse_action_intent(raw_remediation)
                except (TypeError, ValueError):
                    event["harness_error"] = "invalid_remediation_proposal"
                else:
                    # Old unscoped callers use this formatter for presentation only.
                    # Worker reports must pass the same gate when resumed from a checkpoint.
                    runtime = current_runtime()
                    legacy = not runtime.task_scope and "diagnosis_result" not in state
                    in_scope = (
                        not runtime.target_service or runtime.target_service == intent.service_name
                    )
                    if in_scope and (
                        legacy
                        or permits_proposal(state.get("diagnosis_result"), intent.service_name)
                    ):
                        event["remediation"] = intent.model_dump(mode="json")
                    else:
                        event["harness_error"] = "remediation_evidence_rejected"
            elif state.get("harness_error"):
                event["harness_error"] = str(state["harness_error"])[:128]
            return event
        else:
            # 重新规划
            return {
                "type": "status",
                "stage": "replanner",
                "message": f"评估完成，{'继续执行剩余步骤' if plan else '准备生成最终响应'}",
                "remaining_steps": len(plan),
            }


# 全局单例
aiops_service = AIOpsService()
