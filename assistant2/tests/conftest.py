import json
from types import SimpleNamespace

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


@pytest.fixture(scope="session")
def single_agent_test_model_name():
    from deepagents import GeneralPurposeSubagentProfile, HarnessProfile, register_harness_profile

    # 使用测试专用模型标识，让此 profile 只匹配隔离联调使用的模型。
    name = "neil-harness-test:single-agent"
    register_harness_profile(
        name,
        HarnessProfile(general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False)),
    )
    return name


@pytest.fixture
def prepared_deep_agent(agent_settings, tmp_path, monkeypatch, single_agent_test_model_name):
    """在发起请求前，由 Agent 层构建一个可观察的真实 Deep Agent 图。"""
    from pydantic import PrivateAttr

    from agents.definitions import builder, load_agents
    from agents.environment import ShellAccess
    from fake_model import FakeModel

    class RecordingModel(FakeModel):
        model_name: str
        _model_inputs: list = PrivateAttr(default_factory=list)

        @property
        def model_inputs(self):
            return self._model_inputs

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            self._model_inputs.append(list(messages))
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    records_dir = tmp_path / "harness-records"
    records_dir.mkdir()
    (records_dir / "records.md").write_text("编排验收已完成\n", encoding="utf-8")
    monkeypatch.setattr(builder, "skill_directories", lambda: [("/skills/harness-test/", records_dir)])
    monkeypatch.setattr(builder, "WORK_DIR", tmp_path)

    def prepare(replies, *, shell_access=ShellAccess.OFF, checkpointer=None, execution_memory=None):
        catalog, routes = load_agents(agent_settings)
        ref = routes["cli"]
        definition = catalog.get(ref)
        prompt = catalog.get_prompt(definition.prompt_ref)
        model = RecordingModel(model_name=single_agent_test_model_name, messages=iter(replies))
        memory_options = {} if execution_memory is None else {
            "checkpointer": checkpointer, "memory_middleware": execution_memory.middleware(model),
        }
        graph = builder.build_agent(definition, system_prompt=prompt.text, shell_access=shell_access, model=model,
                                    **memory_options)
        invoke = graph.invoke
        calls = []
        invoke_options = []

        def observe(graph_input, *, config, **kwargs):
            invoke_options.append(kwargs)
            state = None
            try:
                state = invoke(graph_input, config=config, **kwargs)
                return state
            finally:
                calls.append((graph_input, config, state))

        monkeypatch.setattr(graph, "invoke", observe)
        return SimpleNamespace(ref=ref, graph=graph, model=model, calls=calls,
                               invoke_options=invoke_options, records_dir=records_dir)

    return prepare


@pytest.fixture
def published_plan(monkeypatch):
    """让 Task 层固定返回一份已发布的计划，隔离 Agent 层的执行用例。"""
    from datetime import UTC, datetime

    from langchain_core.runnables import RunnableLambda

    from agents import definitions
    from agents.decision import RequestDecision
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
    monkeypatch.setenv("MODEL_API_KEY", "test-key")

    def build_decider(*args, **kwargs):
        return RunnableLambda(lambda _: RequestDecision(kind="plan"))

    monkeypatch.setattr(definitions, "build_request_decider", build_decider)
    return plan
