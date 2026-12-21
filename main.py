import argparse


async def check_jenkins(alias: str) -> int:
    import logging
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from app.agents.devops.v2.claude_session import ClaudeSession
    from app.config import get_codebase_configs

    configs = get_codebase_configs()
    if alias not in configs:
        print(f"未知项目 {alias}。可选项目：{', '.join(configs)}")
        return 1

    logging.basicConfig(level=logging.INFO)
    with TemporaryDirectory(prefix="jenkins-check-") as directory:
        _, answer, _ = await ClaudeSession(Path(directory)).run(
            "jenkins-check",
            None,
            {
                "source": "text",
                "actor": "diagnostic",
                "text": f"调用本地 jenkins 工具的 jobs 操作，alias={alias}，列出该账号可见的 Jenkins Job。",
            },
        )
    print(answer)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-jenkins", metavar="ALIAS", help="让 Claude 通过本地工具读取 Jenkins Job")
    args = parser.parse_args()
    if args.check_jenkins:
        import asyncio

        try:
            return asyncio.run(check_jenkins(args.check_jenkins))
        except TimeoutError:
            print("Jenkins 查询诊断超时。")
            return 1

    from app.bootstrap import main as start_bot

    start_bot()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
