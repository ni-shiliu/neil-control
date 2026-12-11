import json

import pytest


@pytest.fixture
def agent_settings(tmp_path, monkeypatch):
    """每个入口用例使用自己的配置和运行状态。"""
    from agents.definitions import settings

    path = tmp_path / "agents.json"
    path.write_text(json.dumps({
        "agents": {"cli-assistant": {"v1": {
            "role": "CLI 对话助手",
            "system_prompt": "测试提示词 {literal}\n",
            "model_config": {"model": "test-model"},
        }}},
        "routes": {"cli": {"agent_id": "cli-assistant", "version": "v1"}},
    }), encoding="utf-8")
    monkeypatch.setattr(settings, "SETTINGS_FILE", path)
    monkeypatch.setattr("agents.environment.ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr("agents.entry._configured_entry", None)
    monkeypatch.setattr("agents.definitions._runtime", None)
    monkeypatch.delenv("SHELL_ACCESS", raising=False)
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    return path


@pytest.fixture
def published_plan(monkeypatch):
    """让 Task 层固定返回一份已发布的计划，隔离 Agent 层的执行用例。"""
    from datetime import UTC, datetime

    from common.contracts import OutgoingResponse, PlanRef
    from task_plan.contracts import PlanNode, StepOutput, TaskPlan
    from task_plan import app

    plan = TaskPlan(
        ref=PlanRef("task-001", 1),
        nodes=(PlanNode(
            node_id="draft", objective="写周报",
            output=StepOutput(kind="report", description="周报"),
            acceptance_criteria=("覆盖所有项目",),
        ),),
        acceptance_criteria=("结论有记录依据",),
        created_at=datetime(2026, 12, 11, tzinfo=UTC),
    )

    def configure_task_entry(**kwargs):
        def receive(request):
            return OutgoingResponse(request_id=request.request_id, planning=plan.ref, task_plan=plan)

        return receive

    monkeypatch.setattr(app, "configure_task_entry", configure_task_entry)
    return plan
