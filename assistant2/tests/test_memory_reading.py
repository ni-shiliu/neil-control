import pytest

from memory.scope import MemoryPaths, resolve_scope


@pytest.fixture
def memory(tmp_path):
    paths = MemoryPaths(tmp_path / "data")
    workspace = tmp_path / "repo"
    owner = resolve_scope("local:1", workspace=workspace)
    other_user = resolve_scope("local:2", workspace=workspace)
    other_project = resolve_scope("local:1", workspace=tmp_path / "other-repo")
    return paths, owner, other_user, other_project


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _entry(note_id, title, summary, kind="project"):
    return f"- [{title}](topics/{note_id}.md) [{kind}] {summary}\n"


def _topic(body, kind="project"):
    return f"---\ntype: {kind}\nsource: 会话记录\nrevision: 2\n---\n{body}\n"


def test_reads_rules_and_only_the_authorized_relevant_topics(memory, monkeypatch):
    from memory import reading
    from memory.reading import MemoryReader

    paths, owner, other_user, other_project = memory
    _write(paths.rule_file(owner, level="user"), "当前用户的规则")
    _write(paths.rule_file(owner, level="project"), "当前工作区的规则")
    _write(paths.rule_file(other_user, level="user"), "另一个用户的规则")
    _write(paths.rule_file(other_project, level="project"), "另一个工作区的规则")
    own_project = paths.note_dir(owner, level="project")
    own_user = paths.note_dir(owner, level="user")
    foreign_dirs = (paths.note_dir(other_user, level="project"), paths.note_dir(other_project, level="project"))
    for directory in (own_project, *foreign_dirs):
        _write(directory / "MEMORY.md", _entry("report", "周报格式", "周报模板和字段"))
        body = "当前项目的周报模板" if directory == own_project else "其他主体或其他项目的私有周报"
        _write(directory / "topics/report.md", _topic(body))
    _write(own_user / "MEMORY.md", _entry("style", "周报偏好", "周报的行文语气", "user")
           + _entry("deploy", "上线回滚", "发布失败的恢复步骤", "feedback"))
    _write(own_user / "topics/style.md", _topic("语气简洁", "user"))
    _write(own_user / "topics/deploy.md", _topic("无关的正文", "feedback"))

    opened = []
    original = reading._read_prefix

    def capture_open(root, path, size):
        opened.append(path)
        return original(root, path, size)

    monkeypatch.setattr(reading, "_read_prefix", capture_open)
    reader = MemoryReader(paths=paths)
    rules = reader.read_rules(owner, system_prompt="系统指令")
    assert rules.system == "系统指令"
    assert rules.user.text == "当前用户的规则"
    assert rules.user.path == paths.rule_file(owner, level="user")
    assert rules.project.text == "当前工作区的规则"
    assert reader.read_rules(other_user, system_prompt="系统").project == rules.project
    # 回到当前用户的调用，只检查这次召回打开的文件。
    opened.clear()
    index = reader.read_index(owner)
    assert {entry.kind for entry in index} == {"user", "project", "feedback"}
    assert all(path.name == "MEMORY.md" for path in opened)
    notes = reader.recall(owner, text="请按模板整理周报格式", limit=2)
    assert [note.entry.note_id for note in notes] == ["report", "style"]
    assert notes[0].body == "当前项目的周报模板"
    assert notes[0].source == "会话记录"
    assert notes[0].revision == 2
    assert notes[0].entry.scope == owner
    assert notes[1].entry.scope.project_id is None
    assert [path for path in opened if path.parent.name == "topics"] == [
        own_project / "topics/report.md", own_user / "topics/style.md",
    ]
    assert not any(path.is_relative_to(directory) for path in opened for directory in foreign_dirs)


def test_user_only_scope_uses_no_project_rule_or_notes(memory):
    from memory.reading import MemoryReader

    paths, owner, _, _ = memory
    user_scope = resolve_scope(owner.principal_id, workspace=None)
    _write(paths.rule_file(owner, level="project"), "项目限定规则")
    _write(paths.note_dir(owner, level="project") / "MEMORY.md", _entry("project", "周报", "项目周报"))
    _write(paths.rule_file(user_scope, level="user"), "用户规则")
    _write(paths.note_dir(user_scope, level="user") / "MEMORY.md", _entry("user", "周报", "用户偏好", "user"))
    reader = MemoryReader(paths=paths)

    rules = reader.read_rules(user_scope, system_prompt="系统")
    assert rules.project is None
    assert rules.user.text == "用户规则"
    assert [entry.note_id for entry in reader.read_index(user_scope)] == ["user"]


@pytest.mark.parametrize("boundary", ["lines", "bytes"])
def test_index_limits_choose_first_utf8_boundary(memory, caplog, boundary):
    from memory.reading import MemoryReader

    paths, owner, _, _ = memory
    kept = _entry("kept", "保留", "在读取上限内")
    if boundary == "lines":
        index = "# 说明\n" * 199 + kept + _entry("excluded", "第 201 行", "超出行数")
        assert len(index.encode("utf-8")) < 25_000
    else:
        prefix = "- ["
        padding_size = 25_000 - len(kept.encode("utf-8")) - len(prefix) - 3
        index = kept + "#" + "a" * padding_size + "\n" + _entry("excluded", "汉字截断", "超出字节")
        assert index.encode("utf-8")[:25_000].endswith("汉".encode("utf-8")[:1])

    _write(paths.note_dir(owner, level="user") / "MEMORY.md", index)
    entries = MemoryReader(paths=paths).read_index(owner)
    assert [(entry.note_id, entry.title) for entry in entries] == [("kept", "保留")]
    assert "索引超出" in caplog.text


def test_optional_broken_note_degrades_and_required_rule_error_stops(memory, monkeypatch, caplog):
    from memory import reading
    from memory.reading import MemoryReader, RequiredRuleError

    paths, owner, _, other_project = memory
    directory = paths.note_dir(owner, level="project")
    foreign = paths.note_dir(other_project, level="project") / "topics/private.md"
    _write(foreign, _topic("另一项目的私有内容"))
    index = (
        _entry("ok", "周报", "周报内容")
        + "- [周报](../private.md) [project] 路径逃逸\n"
        + _entry("redirect", "周报", "同目录链接")
        + _entry("bad-meta", "周报", "损坏章节")
        + _entry("deep-meta", "周报", "无效的深层元数据")
        + _entry("absent", "周报", "遗漏的文件")
    )
    _write(directory / "MEMORY.md", index)
    _write(directory / "topics/ok.md", _topic("实有的笔记"))
    _write(directory / "topics/bad-meta.md", "---\ntype: project\nrevision: [not valid\n---\n坏笔记")
    source = "[" * 1_500 + "bad" + "]" * 1_500
    _write(directory / "topics/deep-meta.md", f"---\ntype: project\nsource: {source}\nrevision: 2\n---\n坏笔记")
    (directory / "topics/redirect.md").symlink_to(foreign)
    rule = paths.rule_file(owner, level="project")
    _write(rule, "原有项目规则")

    original = reading._read_prefix

    def selective_open(root, path, size):
        if path == rule:
            raise PermissionError("规则不可读")
        if path == foreign or path.name == "redirect.md":
            pytest.fail("越界的主题文件不能打开")
        return original(root, path, size)

    monkeypatch.setattr(reading, "_read_prefix", selective_open)
    reader = MemoryReader(paths=paths, required_rules=("project",))
    assert [note.body for note in reader.recall(owner, text="周报", limit=8)] == ["实有的笔记"]
    assert "索引条目无效" in caplog.text
    assert "redirect" in caplog.text
    assert "bad-meta" in caplog.text
    assert "deep-meta" in caplog.text
    assert "absent" in caplog.text
    with pytest.raises(RequiredRuleError, match="项目规则"):
        reader.read_rules(owner, system_prompt="系统")
    assert MemoryReader(paths=paths).read_rules(owner, system_prompt="系统").project is None


def test_recall_limits_opens_and_shares_the_topic_budget(memory, monkeypatch):
    from memory import reading
    from memory.reading import MemoryReader

    paths, owner, _, _ = memory
    directory = paths.note_dir(owner, level="project")
    _write(directory / "MEMORY.md", _entry("a", "周报格式", "周报样式") + _entry("b", "周报格式", "周报样式"))
    _write(directory / "topics/a.md", _topic("甲" * 40))
    _write(directory / "topics/b.md", _topic("乙" * 40))
    opened = []
    original = reading._read_prefix

    def capture_open(root, path, size):
        if path.parent.name == "topics":
            opened.append(path.name)
        return original(root, path, size)

    monkeypatch.setattr(reading, "_read_prefix", capture_open)
    reader = MemoryReader(paths=paths, note_budget_bytes=225)
    assert reader.recall(owner, text="毫不相干", limit=2) == ()
    assert opened == []
    assert [note.entry.note_id for note in reader.recall(owner, text="周报格式", limit=1)] == ["a"]
    assert opened == ["a.md"]
    opened.clear()
    assert [note.entry.note_id for note in reader.recall(owner, text="周报格式", limit=2)] == ["a"]
    assert opened == ["a.md", "b.md"]


def test_topic_redirect_after_path_resolution_stays_out_of_recall(memory, monkeypatch):
    from memory.reading import MemoryReader

    paths, owner, _, other_project = memory
    directory = paths.note_dir(owner, level="project")
    elsewhere = paths.note_dir(other_project, level="project")
    _write(elsewhere / "topics/report.md", _topic("不属于当前项目"))
    _write(directory / "MEMORY.md", _entry("report", "周报", "周报摘要"))
    _write(directory / "topics/report.md", _topic("当前项目的周报"))
    original = paths.topic_file

    def redirect_after_resolution(scope, *, level, note_id):
        path = original(scope, level=level, note_id=note_id)
        path.unlink()
        path.parent.rmdir()
        path.parent.symlink_to(elsewhere / "topics", target_is_directory=True)
        return path

    monkeypatch.setattr(paths, "topic_file", redirect_after_resolution)
    assert MemoryReader(paths=paths).recall(owner, text="周报", limit=1) == ()
