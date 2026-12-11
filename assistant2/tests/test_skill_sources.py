def make_skill(directory, name):
    skill = directory / name
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {name} 的说明。\n---\n\n{name} 的正文。\n", encoding="utf-8"
    )


def test_skill_directories_lists_the_personal_directory_before_the_project_directory(tmp_path):
    from agents.skill_sources import PERSONAL_SKILLS_MOUNT, PROJECT_SKILLS_MOUNT, skill_directories

    project, personal = tmp_path / "project", tmp_path / "personal"
    make_skill(project, "project-skill")
    make_skill(personal, "personal-skill")

    assert skill_directories(project_dir=project, personal_dir=personal) == [
        (PERSONAL_SKILLS_MOUNT, personal),
        (PROJECT_SKILLS_MOUNT, project),
    ]


def test_a_missing_directory_is_left_out_and_no_directories_is_allowed(tmp_path):
    from agents.skill_sources import PROJECT_SKILLS_MOUNT, skill_directories

    project = tmp_path / "project"
    make_skill(project, "project-skill")

    assert skill_directories(project_dir=project, personal_dir=tmp_path / "missing") == [
        (PROJECT_SKILLS_MOUNT, project)
    ]
    assert skill_directories(project_dir=tmp_path / "missing", personal_dir=tmp_path / "missing") == []


def test_skill_backend_reads_each_skill_from_its_own_directory(tmp_path):
    from agents.skill_sources import build_skill_backend, skill_directories

    project, personal = tmp_path / "project", tmp_path / "personal"
    make_skill(project, "project-skill")
    make_skill(personal, "personal-skill")

    backend = build_skill_backend(skill_directories(project_dir=project, personal_dir=personal))

    project_text = backend.read("/skills/project/project-skill/SKILL.md")
    personal_text = backend.read("/skills/personal/personal-skill/SKILL.md")
    assert "project-skill 的正文。" in str(project_text)
    assert "personal-skill 的正文。" in str(personal_text)
