from langchain_core.runnables import Runnable, RunnableLambda

from perception.inputs import CliInput


def build_cli_adapter(*, principal_id: str) -> Runnable[str, CliInput]:
    def parse(text: str) -> CliInput:
        if not isinstance(text, str):
            raise TypeError("CLI 输入必须是字符串。")
        if not text.strip():
            raise ValueError("CLI 输入不能为空。")

        return CliInput(text=text, principal_id=principal_id)

    return RunnableLambda(parse)
