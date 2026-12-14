import pytest
from langchain_core.runnables import RunnableLambda


class StructuredModel:
    def __init__(self, result):
        self.result = result
        self.prompts = []

    def with_structured_output(self, schema, *, method):
        assert method == "function_calling"

        def respond(prompt):
            self.prompts.append(prompt)
            if isinstance(self.result, Exception):
                raise self.result
            return schema.model_validate(self.result)

        return RunnableLambda(respond)


@pytest.mark.parametrize(("text", "result"), [
    ("  hi  ", {"kind": "reply", "reply": "你好！"}),
    ("你好，帮我写周报", {"kind": "plan"}),
])
def test_request_decider_uses_one_call_with_the_bound_agent_prompt(text, result):
    from agents.decision import build_request_decider

    model = StructuredModel(result)
    decision = build_request_decider(model, system_prompt="负责写作的助手 {literal}").invoke(text)

    (prompt,) = model.prompts
    system, human = prompt.to_messages()
    assert "负责写作的助手 {literal}" in system.content
    assert "直接回答" in system.content and "外部资源" in system.content
    assert human.content == text
    assert decision.kind == result["kind"]
    assert decision.reply == result.get("reply")


@pytest.mark.parametrize("result", [
    {"kind": "reply", "reply": "  "},
    {"kind": "reply"},
    {"kind": "plan", "reply": "无效的内部响应"},
    {"kind": "unknown"},
    TimeoutError("内部模型超时详情"),
])
def test_request_decider_reports_unusable_output_once(result):
    from agents.decision import AgentDecisionError, build_request_decider

    model = StructuredModel(result)
    decider = build_request_decider(model, system_prompt="测试角色")

    with pytest.raises(AgentDecisionError, match="Agent") as raised:
        decider.invoke("hi")

    assert "内部" not in str(raised.value)
    assert len(model.prompts) == 1
