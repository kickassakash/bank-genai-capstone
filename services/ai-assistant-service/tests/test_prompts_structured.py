import json

import pytest

from app.llm.structured import parse_structured_answer
from app.prompts import PromptConfigError, PromptRegistry, resolve_params
from tests.conftest import PROMPTS_DIR, make_settings

VALID = """
id: rag_answer
version: v9
task: rag_answer
description: test
params: {temperature: 0.1, max_output_tokens: 300}
response_format: json_object
system: Answer in JSON only from the context.
few_shot:
  - user: "q"
    assistant: "{}"
user_template: "<context>{context}</context> {question}"
"""


# ------------------------------------------------------------------ prompt registry
def test_repository_prompts_load_and_validate():
    registry = PromptRegistry.load(PROMPTS_DIR)
    assert {"rag_answer@v1", "rag_answer@v2", "rag_answer@v3", "explain_transactions@v1", "model_only@v1",
            "scope_classifier@v1"} <= set(registry.refs())
    v3 = registry.get("rag_answer", "v3")
    assert v3.ref == "rag_answer@v3"
    assert len(v3.few_shot) >= 2
    assert any("could not find" in ex.assistant for ex in v3.few_shot)  # not-in-context example
    for needle in ("ROLE", "TONE", "ALLOWED SCOPE", "GROUNDING", "REFUSALS", "ONLY from the CONTEXT"):
        assert needle in v3.system


def test_render_builds_system_fewshot_user():
    v3 = PromptRegistry.load(PROMPTS_DIR).get("rag_answer", "v3")
    messages = v3.render(context="[Source 1] document: a.pdf | page: 1\ntext", question="Q {with braces}?")
    assert messages[0]["role"] == "system"
    assert [m["role"] for m in messages[1:-1]] == ["user", "assistant"] * len(v3.few_shot)
    assert messages[-1]["role"] == "user" and "Q {with braces}?" in messages[-1]["content"]


def test_loader_rejects_missing_placeholder(tmp_path):
    (tmp_path / "rag_answer.v9.yaml").write_text(VALID.replace(" {question}", ""), encoding="utf-8")
    with pytest.raises(PromptConfigError, match="missing placeholders"):
        PromptRegistry.load(str(tmp_path))


def test_loader_rejects_unknown_field_and_bad_filename(tmp_path):
    (tmp_path / "rag_answer.v9.yaml").write_text(VALID + "\nextra_field: 1\n", encoding="utf-8")
    (tmp_path / "badname.yaml").write_text(VALID, encoding="utf-8")
    with pytest.raises(PromptConfigError) as exc:
        PromptRegistry.load(str(tmp_path))
    assert "badname.yaml" in str(exc.value) and "extra_field" in str(exc.value)


def test_loader_rejects_version_mismatch(tmp_path):
    (tmp_path / "rag_answer.v8.yaml").write_text(VALID, encoding="utf-8")
    with pytest.raises(PromptConfigError, match="do not match"):
        PromptRegistry.load(str(tmp_path))


def test_loader_requires_json_word_in_json_mode(tmp_path):
    (tmp_path / "rag_answer.v9.yaml").write_text(VALID.replace("in JSON only", "only"), encoding="utf-8")
    with pytest.raises(PromptConfigError, match="JSON"):
        PromptRegistry.load(str(tmp_path))


def test_require_active_versions(tmp_path):
    (tmp_path / "rag_answer.v9.yaml").write_text(VALID, encoding="utf-8")
    registry = PromptRegistry.load(str(tmp_path))
    with pytest.raises(PromptConfigError, match="rag_answer@v3"):
        registry.require(("rag_answer", "v3"))


def test_param_precedence_template_env_task_admin(tmp_path):
    (tmp_path / "rag_answer.v9.yaml").write_text(VALID, encoding="utf-8")
    template = PromptRegistry.load(str(tmp_path)).get("rag_answer", "v9")

    params, origin = resolve_params(template, make_settings(temperature=None, top_p=None, max_output_tokens=None))
    assert (params.temperature, params.max_output_tokens) == (0.1, 300) and origin["temperature"] == "template"

    params, origin = resolve_params(template, make_settings(temperature=0.5, max_output_tokens=None))
    assert params.temperature == 0.5 and origin["temperature"] == "env"

    settings = make_settings(temperature=0.5, task_param_overrides={"rag_answer": {"temperature": 0.7}})
    params, origin = resolve_params(template, settings)
    assert params.temperature == 0.7 and origin["temperature"] == "task_env"

    params, origin = resolve_params(template, settings, {"temperature": 0.0, "top_k": 9}, reasoning_effort="none")
    assert params.temperature == 0.0 and origin["temperature"] == "admin_override"
    assert params.reasoning_effort == "none"


# ------------------------------------------------------------------ structured output validation
def test_valid_json_answer():
    out = parse_structured_answer(json.dumps({"answer": "Free.", "sources": [{"document": "a.pdf", "page": 2}],
                                              "confidence": 0.8}))
    assert out.ok and not out.repaired
    assert out.answer.sources[0].document == "a.pdf" and out.answer.confidence == 0.8


@pytest.mark.parametrize("content", [
    '```json\n{"answer": "Free.", "sources": [{"document": "a.pdf", "page": "2"}], "confidence": "80%"}\n```',
    'Sure! Here is the JSON: {"answer": "Free.", "sources": ["a.pdf (page 2)"], "confidence": 80} Hope it helps.',
    '{"answer": "Free.", "sources": [{"doc": "a.pdf", "page": 2},], "confidence": 0.8,}',
])
def test_repairs_common_format_slips(content):
    out = parse_structured_answer(content)
    assert out.ok and out.repaired
    assert out.answer.sources[0].document == "a.pdf" and out.answer.sources[0].page == 2
    assert out.answer.confidence == pytest.approx(0.8)


def test_invalid_citations_are_dropped_not_fatal():
    out = parse_structured_answer('{"answer": "x", "sources": [{"document": "a.pdf", "page": 0}, {"page": 2}], '
                                  '"confidence": 0.5}')
    assert out.ok and out.answer.sources == []


@pytest.mark.parametrize("content,error", [
    ("not json at all", "invalid_json"),
    ("", "invalid_json"),
    ('{"answer": "", "sources": [], "confidence": 0.5}', "schema_validation_failed"),
    ('{"sources": [], "confidence": 0.5}', "schema_validation_failed"),
    ('{"answer": "x", "confidence": 7.5e3}', "schema_validation_failed"),
    ('["a", "b"]', "invalid_json"),
])
def test_invalid_outputs_rejected(content, error):
    out = parse_structured_answer(content)
    assert not out.ok and out.error.startswith(error)
