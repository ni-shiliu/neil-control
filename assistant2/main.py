import sys

from memory.launch import MemoryCliStartupError, open_default_memory_cli


def main() -> None:
    # 启动装配管理会话库生命周期，随后由感知层读取输入并向已绑定 Agent 提交请求。
    with open_default_memory_cli() as cli:
        cli.run()


if __name__ == "__main__":
    try:
        main()
    except MemoryCliStartupError as error:
        print(f"启动失败：{error}", file=sys.stderr)
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        # 补上提示符后的换行，并用退出码表示用户中断。
        print()
        raise SystemExit(130) from None
