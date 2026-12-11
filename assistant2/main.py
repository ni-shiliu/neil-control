from perception.app import run as run_perception


def main() -> None:
    # 直观启动感知层；链路在相邻层间闭合：感知 → Agent 绑定 → Task 规划 → 接收端回执。
    run_perception()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        # 补上提示符后的换行，并用退出码表示用户中断。
        print()
        raise SystemExit(130) from None
