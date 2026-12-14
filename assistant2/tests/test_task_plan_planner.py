import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from langchain_core.runnables import RunnableLambda
from langchain_openai import ChatOpenAI

from common.contracts import AgentRef
from perception.inputs import CliPayload, IncomingRequest
from task_plan.planner import PlanningContext, PlanningDecision, PlanningError, build_planner
from task_plan.contracts import PlanNode, PlanningScope, ScopeItem


@pytest.fixture
def planning_context():
    request = IncomingRequest(
        source="cli",
        principal_id="private-principal",
        request_id="private-request-id",
        received_at=datetime(2026, 12, 11, 6, tzinfo=timezone.utc),
        payload=CliPayload(text="写一下本周的周报"),
        agent_ref=AgentRef("cli-assistant", "v1"),
    )
    scope = PlanningScope(
        sources=(ScopeItem(id="weekly_records", description="本周工作记录"),),
        capabilities=(ScopeItem(id="summarize", description="汇总文本"),),
    )
    local_time = request.received_at.astimezone(timezone(timedelta(hours=8)))
    return PlanningContext(request, scope, local_time)


@pytest.fixture
def weekly_draft():
    def node(node_id, objective, dependencies, inputs, capabilities=()):
        return {
            "node_id": node_id,
            "objective": objective,
            "depends_on": dependencies,
            "inputs": inputs,
            "output": {"kind": "text", "description": objective},
            "capabilities": capabilities,
            "acceptance_criteria": ["产出可供后续使用"],
        }

    return {
        "objective": "交付一份经核对的本周周报",
        "constraints": ["关键结论可追溯到来源"],
        "nodes": [
            node("collect", "收集记录", [], [{"kind": "source", "ref": "weekly_records"}]),
            node("summarize", "汇总记录", ["collect"], [{"kind": "node_output", "ref": "collect"}], ["summarize"]),
            node("draft", "起草周报", ["summarize"], [{"kind": "node_output", "ref": "summarize"}]),
            node("verify", "核对事实", ["collect", "draft"], [
                {"kind": "node_output", "ref": "collect"}, {"kind": "node_output", "ref": "draft"},
            ]),
        ],
        "acceptance_criteria": ["周报包含成果和下一步"],
    }


class StructuredModel:
    def __init__(self, respond):
        self.respond = respond
        self.prompts = []

    def with_structured_output(self, schema, *, method):
        assert method == "function_calling"

        def invoke(prompt):
            self.prompts.append(prompt.to_string())
            return schema.model_validate(self.respond())

        return RunnableLambda(invoke)


def test_planner_passes_scope_time_and_feedback_and_returns_typed_draft(planning_context, weekly_draft):
    model = StructuredModel(lambda: {"kind": "plan", "draft": weekly_draft})
    planner = build_planner(model, method="function_calling")
    context = replace(planning_context, validation_feedback="请修正节点依赖关系")

    decision = planner.invoke(context)

    assert len(model.prompts) == 1
    prompt = model.prompts[0]
    assert "写一下本周的周报" in prompt
    assert "2026-12-11T14:00:00+08:00" in prompt
    assert "weekly_records" in prompt
    assert "本周工作记录" in prompt
    assert "summarize" in prompt
    assert "汇总文本" in prompt
    assert "请修正节点依赖关系" in prompt
    assert "private-principal" not in prompt
    assert "private-request-id" not in prompt
    assert isinstance(decision, PlanningDecision)
    assert decision.kind == "plan"
    assert decision.question is None
    assert tuple(node.node_id for node in decision.draft.nodes) == ("collect", "summarize", "draft", "verify")
    assert decision.draft.nodes[-1].depends_on == ("collect", "draft")


def test_planner_returns_a_clarifying_question(planning_context):
    model = StructuredModel(lambda: {"kind": "needs_input", "question": "可以贴出本周工作记录吗？"})

    decision = build_planner(model, method="function_calling").invoke(planning_context)

    assert decision == PlanningDecision(kind="needs_input", question="可以贴出本周工作记录吗？")
    assert decision.draft is None
    assert len(model.prompts) == 1


@pytest.mark.parametrize("request_text", ["hi", "你好", "什么是回文？", "你好，帮我写周报"])
def test_planner_prompt_distinguishes_direct_chat_from_task_work(planning_context, weekly_draft, request_text):
    model = StructuredModel(lambda: {"kind": "plan", "draft": weekly_draft})
    request = replace(planning_context.request, payload=CliPayload(text=request_text))
    context = replace(planning_context, request=request)

    build_planner(model, method="function_calling").invoke(context)

    prompt, = model.prompts
    assert "只生成一个文本回复节点" in prompt
    assert "如果问候后包含明确任务，按实际任务规划" in prompt
    assert "仅当用户已提出实际任务且缺少安排必要步骤的信息时" in prompt
    assert prompt.endswith(f"Human: {request_text}")


@pytest.mark.parametrize("invalid_decision", [
    {"kind": "plan"},
    {"kind": "needs_input", "question": "  "},
    {"kind": "needs_input", "question": "private-model-output", "unexpected": True},
    {"kind": "plan", "draft": {"objective": "private-model-output"}},
])
def test_planner_reports_invalid_structured_output(planning_context, invalid_decision):
    model = StructuredModel(lambda: invalid_decision)

    with pytest.raises(PlanningError) as error:
        build_planner(model, method="function_calling").invoke(planning_context)

    assert error.value.kind == "invalid_output"
    assert "private-model-output" not in str(error.value)
    assert len(model.prompts) == 1


@pytest.mark.parametrize("kind", ["plan", "needs_input"])
def test_planner_rejects_conflicting_decision_fields(planning_context, weekly_draft, kind):
    model = StructuredModel(lambda: {"kind": kind, "draft": weekly_draft, "question": "还需要什么？"})

    with pytest.raises(PlanningError) as error:
        build_planner(model, method="function_calling").invoke(planning_context)

    assert error.value.kind == "invalid_output"


def test_planner_reports_timeout_after_one_call(planning_context):
    def respond():
        raise TimeoutError("private-timeout-details")

    model = StructuredModel(respond)

    with pytest.raises(PlanningError) as error:
        build_planner(model, method="function_calling").invoke(planning_context)

    assert error.value.kind == "transient"
    assert "private-timeout-details" not in str(error.value)
    assert len(model.prompts) == 1


@pytest.fixture
def openai_model():
    with httpx.Client(transport=httpx.MockTransport(lambda request: respond(request))) as client:
        requests = []
        handler = None

        def respond(request):
            requests.append(request)
            return handler(request)

        def configure(response_handler):
            nonlocal handler
            handler = response_handler
            return ChatOpenAI(
                model="test-planner",
                api_key="test-planner-key",
                base_url="https://planner.example/v1",
                http_client=client,
                max_retries=0,
            ), requests

        yield configure


def _chat_completion(arguments):
    message = {"role": "assistant", "content": None}
    if arguments is not None:
        message["tool_calls"] = [{
            "id": "call_plan",
            "type": "function",
            "function": {"name": "PlanningDecision", "arguments": arguments},
        }]

    return httpx.Response(200, json={
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": "test-planner",
        "choices": [{
            "index": 0,
            "finish_reason": "tool_calls" if arguments is not None else "stop",
            "message": message,
        }],
    })


def test_planner_parses_openai_tool_call_without_network(planning_context, weekly_draft, openai_model):
    arguments = json.dumps({"kind": "plan", "draft": weekly_draft}, ensure_ascii=False)
    model, requests = openai_model(lambda _: _chat_completion(arguments))

    decision = build_planner(model, method="function_calling").invoke(planning_context)

    assert len(requests) == 1
    assert requests[0].url.path == "/v1/chat/completions"
    body = json.loads(requests[0].content)
    assert body["tools"][0]["function"]["name"] == "PlanningDecision"
    assert body["tool_choice"]["function"]["name"] == "PlanningDecision"
    node = decision.draft.nodes[-1]
    assert isinstance(node, PlanNode)
    assert node.node_id == "verify"
    assert node.depends_on == ("collect", "draft")


@pytest.mark.parametrize("arguments", [None, "{not JSON", "[]"])
def test_planner_reports_missing_or_malformed_openai_tool_call(planning_context, openai_model, arguments):
    model, requests = openai_model(lambda _: _chat_completion(arguments))

    with pytest.raises(PlanningError) as error:
        build_planner(model, method="function_calling").invoke(planning_context)

    assert error.value.kind == "invalid_output"
    assert len(requests) == 1


@pytest.mark.parametrize(("status", "kind"), [
    (400, "unavailable"), (401, "unavailable"), (403, "unavailable"), (404, "unavailable"),
    (408, "transient"), (429, "transient"), (500, "transient"), (503, "transient"),
])
def test_planner_classifies_openai_service_errors_safely(planning_context, openai_model, status, kind):
    model, requests = openai_model(lambda _: httpx.Response(status, json={
        "error": {"message": "private-service-details", "type": "test_error", "code": "test"},
    }))

    with pytest.raises(PlanningError) as error:
        build_planner(model, method="function_calling").invoke(planning_context)

    assert error.value.kind == kind
    assert "private-service-details" not in str(error.value)
    assert len(requests) == 1


def test_planner_reports_openai_connection_error_after_one_call(planning_context, openai_model):
    def respond(request):
        raise httpx.ConnectError("private-connection-details", request=request)

    model, requests = openai_model(respond)

    with pytest.raises(PlanningError) as error:
        build_planner(model, method="function_calling").invoke(planning_context)

    assert error.value.kind == "transient"
    assert "private-connection-details" not in str(error.value)
    assert len(requests) == 1


def test_planner_reports_unsupported_method_without_request(openai_model):
    model, requests = openai_model(lambda _: pytest.fail("不应发送请求"))

    with pytest.raises(PlanningError) as error:
        build_planner(model, method="private-invalid-method")

    assert error.value.kind == "unavailable"
    assert "private-invalid-method" not in str(error.value)
    assert requests == []
