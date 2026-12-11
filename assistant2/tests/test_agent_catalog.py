import pytest
from langchain_core.messages import SystemMessage


def build_records():
    from agents.definition import AgentDefinition, ModelConfig, PromptDefinition, PromptRef, SkillRef
    from common.contracts import AgentRef

    v1 = AgentRef("cli-assistant", "v1")
    v2 = AgentRef("cli-assistant", "v2")
    prompt_v1 = PromptRef("cli-system", "v1")
    prompt_v2 = PromptRef("cli-system", "v2")
    definitions = (
        AgentDefinition(
            ref=v1,
            role="记录助手",
            model_config=ModelConfig(model="model-v1", base_url="https://example.invalid", parameters={"temperature": 0.2}),
            prompt_ref=prompt_v1,
            capabilities=("read-notes",),
            skill_refs=(SkillRef("note-taking", "v1"),),
        ),
        AgentDefinition(
            ref=v2,
            role="记录助手",
            model_config=ModelConfig(model="model-v2", base_url="https://example.invalid"),
            prompt_ref=prompt_v2,
            capabilities=("read-notes", "search-notes"),
            skill_refs=(SkillRef("note-taking", "v2"),),
            knowledge_scopes=("notes",),
            middleware_refs=("usage-logging",),
            response_format_ref="note-result-v2",
        ),
    )
    prompts = (
        PromptDefinition(prompt_v1, '按 JSON 输出，例如 {"ok": true}'),
        PromptDefinition(prompt_v2, "整理记录。"),
    )
    return definitions, prompts


def test_reads_exact_configuration_versions_after_recreating_catalog():
    from agents.catalog import AgentCatalog
    from agents.definition import SkillRef

    definitions, prompts = build_records()
    v1, v2 = (definition.ref for definition in definitions)
    previous = AgentCatalog(definitions=definitions, prompts=prompts, selectable_refs=(v1,))
    original = previous.get(v1)

    catalog = AgentCatalog(definitions=definitions, prompts=prompts, selectable_refs=(v2,))
    assert catalog.get(v1) == original
    assert catalog.get(v1).model_config.model == "model-v1"
    assert catalog.get(v1).capabilities == ("read-notes",)
    assert catalog.get(v1).skill_refs == (SkillRef("note-taking", "v1"),)
    updated = catalog.get(v2)
    assert updated.model_config.model == "model-v2"
    assert updated.capabilities == ("read-notes", "search-notes")
    assert updated.skill_refs == (SkillRef("note-taking", "v2"),)
    assert updated.knowledge_scopes == ("notes",)
    assert updated.middleware_refs == ("usage-logging",)
    assert updated.response_format_ref == "note-result-v2"
    assert catalog.require_selectable(v2) == v2


def test_loads_exact_system_prompt_with_literal_braces():
    from agents.catalog import AgentCatalog

    definitions, prompts = build_records()
    catalog = AgentCatalog(definitions=definitions, prompts=prompts, selectable_refs=())
    original, = catalog.load_prompt(definitions[0].prompt_ref).format_messages()
    updated, = catalog.load_prompt(definitions[1].prompt_ref).format_messages()

    assert isinstance(original, SystemMessage)
    assert original.content == '按 JSON 输出，例如 {"ok": true}'
    assert updated.content == "整理记录。"


def test_registered_model_parameters_are_isolated_from_external_mutation():
    from agents.catalog import AgentCatalog

    definitions, prompts = build_records()
    catalog = AgentCatalog(definitions=definitions, prompts=prompts, selectable_refs=())
    ref = definitions[0].ref
    definitions[0].model_config.parameters["temperature"] = 1
    catalog.get(ref).model_config.parameters["temperature"] = 2

    assert catalog.get(ref).model_config.parameters == {"temperature": 0.2}


def test_rejects_duplicate_agent_versions():
    from agents.catalog import AgentCatalog

    definitions, prompts = build_records()
    with pytest.raises(ValueError, match="重复的 Agent 版本"):
        AgentCatalog(
            definitions=(definitions[0], definitions[0]),
            prompts=prompts,
            selectable_refs=(),
        )


def test_rejects_duplicate_prompt_versions():
    from agents.catalog import AgentCatalog

    _, prompts = build_records()
    with pytest.raises(ValueError, match="重复的提示词版本"):
        AgentCatalog(definitions=(), prompts=(prompts[0], prompts[0]), selectable_refs=())


def test_rejects_definition_whose_prompt_version_is_missing():
    from agents.catalog import AgentCatalog

    definitions, prompts = build_records()
    with pytest.raises(ValueError, match="提示词版本不存在"):
        AgentCatalog(definitions=definitions, prompts=prompts[:1], selectable_refs=())
