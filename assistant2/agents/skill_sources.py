"""确定 skill 目录，并把它们挂载为 Deep Agents 的文件后端。"""

from pathlib import Path

from deepagents.backends import CompositeBackend, StateBackend
from deepagents.backends.filesystem import FilesystemBackend


PERSONAL_SKILLS_DIR = Path.home() / ".agents" / "skills"
# 本文件位于 assistant2/agents/ 下，向上三级是仓库根目录。
PROJECT_SKILLS_DIR = Path(__file__).resolve().parents[2] / "skills"
PERSONAL_SKILLS_MOUNT = "/skills/personal/"
PROJECT_SKILLS_MOUNT = "/skills/project/"


def skill_directories(
    *,
    project_dir: Path = PROJECT_SKILLS_DIR,
    personal_dir: Path = PERSONAL_SKILLS_DIR,
) -> list[tuple[str, Path]]:
    """返回存在的 skill 目录及其挂载路径。个人目录在前，项目目录在后。

    Deep Agents 规定后排来源覆盖前排来源，所以同名 skill 以项目目录为准。
    """
    return [
        (mount, directory)
        for mount, directory in ((PERSONAL_SKILLS_MOUNT, personal_dir), (PROJECT_SKILLS_MOUNT, project_dir))
        if directory.is_dir()
    ]


def build_skill_backend(directories: list[tuple[str, Path]], *, default=None) -> CompositeBackend:
    """把每个 skill 目录挂载到对应的路径下，其余路径使用 default 指定的后端。"""
    # 框架会把挂载路径的前缀去掉，所以每个后端的根目录就是对应的 skill 目录。
    routes = {mount: FilesystemBackend(root_dir=str(directory)) for mount, directory in directories}
    return CompositeBackend(default=default if default is not None else StateBackend(), routes=routes)
