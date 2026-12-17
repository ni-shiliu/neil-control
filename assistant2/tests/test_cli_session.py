import sys
from io import StringIO

import pytest

from common.contracts import NeedsInput, OutgoingResponse, PlanRef
from perception.cli.adapter import build_cli_adapter
from perception.cli.session import format_outgoing_response, run_cli


def test_cli_gives_adapter_output_to_dispatch_before_submission(monkeypatch, capsys):
    from perception.input_dispatch import build_input_dispatcher
    from perception.inputs import CliInput, IncomingRequest

    monkeypatch.setattr(sys, "stdin", StringIO("  你好  \n再见\n"))
    events = []

    def submit(request):
        assert isinstance(request, IncomingRequest)
        events.append(("submit", request.payload.text))
        return f"已接收 {request.payload.text}"

    submit_input = build_input_dispatcher(submit=submit)

    def dispatch(cli_input):
        assert isinstance(cli_input, CliInput)
        events.append(("dispatch", cli_input.text))
        return submit_input(cli_input)

    run_cli(build_cli_adapter(principal_id="local:42"), dispatch=dispatch)

    assert events == [
        ("dispatch", "  你好  "),
        ("submit", "  你好  "),
        ("dispatch", "再见"),
        ("submit", "再见"),
    ]
    assert "已接收 再见" in capsys.readouterr().out


def test_blank_input_does_not_reach_dispatch(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", StringIO(" \t\n继续\n"))
    received = []

    def dispatch(cli_input):
        received.append(cli_input.text)
        return "已接收"

    run_cli(build_cli_adapter(principal_id="local:42"), dispatch=dispatch)

    assert received == ["继续"]
    captured = capsys.readouterr()
    assert "已接收" in captured.out
    assert not captured.err


def test_cli_preserves_paths_and_slashes_inside_chat(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", StringIO("  /Users/me/file  \n请查看 /Users/me/file\n1\n/resum\n"))
    received = []

    def dispatch(cli_input):
        received.append(cli_input.text)
        return "已接收"

    run_cli(build_cli_adapter(principal_id="local:42"), dispatch=dispatch)

    assert received == ["  /Users/me/file  ", "请查看 /Users/me/file", "1"]
    assert "未知命令 /resum" in capsys.readouterr().err


def test_prints_a_submission_error_and_accepts_the_next_input(monkeypatch, capsys):
    from perception.input_dispatch import build_input_dispatcher

    monkeypatch.setattr(sys, "stdin", StringIO("失败\n继续\n"))
    received = []

    def submit(request):
        text = request.payload.text
        received.append(text)
        if text == "失败":
            raise RuntimeError("接收端不可用")
        return "已接收"

    dispatch = build_input_dispatcher(submit=submit)
    run_cli(build_cli_adapter(principal_id="local:42"), dispatch=dispatch)

    assert received == ["失败", "继续"]
    captured = capsys.readouterr()
    assert "已接收" in captured.out
    assert "接收端不可用" in captured.err


def test_formats_a_response_that_needs_more_input():
    response = OutgoingResponse(request_id="request-001", planning=NeedsInput("周报资料在哪里？"))

    assert format_outgoing_response(response) == "周报资料在哪里？"


def test_formats_a_direct_reply_without_a_plan():
    response = OutgoingResponse(request_id="request-001", reply="你好！")

    assert format_outgoing_response(response) == "你好！"


def test_formats_a_published_plan_without_a_reply():
    response = OutgoingResponse(request_id="request-001", planning=PlanRef("task-001", 1))

    assert format_outgoing_response(response) == "任务 task-001 的计划 v1 已准备。"


def test_formats_a_published_plan_followed_by_the_reply():
    response = OutgoingResponse(
        request_id="request-001", planning=PlanRef("task-001", 2), reply="这是周报正文。"
    )

    assert format_outgoing_response(response) == "任务 task-001 的计划 v2 已准备。\n这是周报正文。"


@pytest.mark.parametrize(
    ("status", "reason", "reply", "expected"),
    [
        pytest.param(
            "completed",
            "自由文本验收条件尚未独立核验。",
            "这是周报正文。",
            "任务 task-001 的计划 v2 执行完成。\n这是周报正文。\n自由文本验收条件尚未独立核验。",
            id="completed-with-review-note",
        ),
        pytest.param(
            "completed", None, "这是周报正文。",
            "任务 task-001 的计划 v2 执行完成。\n这是周报正文。",
            id="completed-without-review-note",
        ),
        pytest.param(
            "waiting", "需要审批。", None,
            "任务 task-001 的计划 v2 等待处理。\n需要审批。",
            id="waiting",
        ),
        pytest.param(
            "failed", "执行结果缺少正文。", None,
            "任务 task-001 的计划 v2 执行失败。\n执行结果缺少正文。",
            id="failed",
        ),
    ],
)
def test_formats_execution_status(status, reason, reply, expected):
    response = OutgoingResponse(
        request_id="request-001",
        planning=PlanRef("task-001", 2),
        reply=reply,
        execution_status=status,
        execution_reason=reason,
    )

    assert format_outgoing_response(response) == expected


def test_rejects_a_response_without_a_planning_result():
    with pytest.raises(ValueError, match="规划结果"):
        format_outgoing_response(OutgoingResponse(request_id="request-001"))


def test_cli_prints_an_outgoing_response_as_text(monkeypatch, capsys):
    from perception.input_dispatch import build_input_dispatcher

    monkeypatch.setattr(sys, "stdin", StringIO("写周报\n"))

    def submit(request):
        return OutgoingResponse(
            request_id=request.request_id, planning=PlanRef("task-001", 1), reply="这是周报正文。"
        )

    run_cli(build_cli_adapter(principal_id="local:42"), dispatch=build_input_dispatcher(submit=submit))

    assert "任务 task-001 的计划 v1 已准备。\n这是周报正文。\n" in capsys.readouterr().out
