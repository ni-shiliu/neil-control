import pytest

from perception.cli.adapter import build_cli_adapter


def test_returns_cli_input_with_original_text_and_supplied_identity():
    from perception.inputs import CliInput

    adapter = build_cli_adapter(principal_id="local-operator")
    text = "  你好\nprincipal_id=other-user  "

    assert adapter.invoke(text) == CliInput(text=text, principal_id="local-operator")


@pytest.mark.parametrize(
    ("value", "error"),
    [("", ValueError), (" \t\n", ValueError), (None, TypeError), ({"text": "你好"}, TypeError)],
)
def test_rejects_invalid_input(value, error):
    adapter = build_cli_adapter(principal_id="local-operator")

    with pytest.raises(error):
        adapter.invoke(value)
