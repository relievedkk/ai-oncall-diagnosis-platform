"""
通用 Plan-Execute-Replan 状态定义
基于 LangGraph 官方教程实现
"""

import operator
from typing import Annotated, Any, NotRequired, TypedDict


class PlanExecuteState(TypedDict):
    """Plan-Execute-Replan 状态"""

    # 用户输入（任务描述）
    input: str
    manual_scan: NotRequired[bool]

    # 执行计划（步骤列表）
    plan: list[str]

    # 已执行的步骤历史
    # 使用 operator.add 实现追加式更新（而非覆盖）
    past_steps: Annotated[list[tuple], operator.add]

    # 原始工具调用证据，独立于 LLM 对结果的二次总结。
    evidence: Annotated[list[dict[str, Any]], operator.add]

    # 最终响应/报告
    response: str
    diagnosis_result: NotRequired[dict[str, Any] | None]
    task_scope: NotRequired[str]
    target_service: NotRequired[str]
    authority_outcome: NotRequired[str]
    tool_stop_reason: NotRequired[str]
    tool_guard_events: NotRequired[list[dict[str, Any]]]

    # 模型可选的闭合处置提案；只供确定性 Harness 评估，不代表执行授权。
    remediation: NotRequired[dict[str, Any] | None]

    # 非致命的 Harness 校验错误，不改变诊断本身的完成状态。
    harness_error: NotRequired[str]

    # 工作流提前结束时，没有执行且被明确跳过的剩余步骤。
    skipped_steps: NotRequired[list[str]]

    # 工作流结束原因，用于持久化和前端解释诊断边界。
    termination_reason: NotRequired[str]

    # 失败独立于模型总结保存，避免将部分失败误报为完整成功。
    execution_errors: NotRequired[Annotated[list[str], operator.add]]
