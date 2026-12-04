"""Versioned prompt templates loaded from YAML files in PROMPTS_DIR (``<id>.<version>.yaml``).

Templates are validated at startup (schema, required placeholders per task, JSON-mode hint) so a
broken prompt fails the deployment instead of a customer request. Each template is referenced as
``"<id>@<version>"`` (e.g. ``rag_answer@v3``) in responses and in the audit trail.
"""
from __future__ import annotations

import logging
import re
import string
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.common.logging import log_fields
from app.config import GENERATION_PARAMS, Settings
from app.llm.client import GenerationParams

log = logging.getLogger("prompts")

# Placeholders each task's user_template must contain (and the only ones it may use).
TASK_PLACEHOLDERS: dict[str, set[str]] = {
    "rag_answer": {"context", "question"},
    "model_only": {"question"},
    "explain_transactions": {"question", "account", "limit"},
    "scope_classifier": {"question"},
}
_FILE_RE = re.compile(r"^(?P<id>[a-z][a-z0-9_]*)\.(?P<version>v\d+)\.ya?ml$")
_BUILTIN_PARAMS = {"temperature": None, "top_p": None, "max_output_tokens": 500}


class PromptConfigError(RuntimeError):
    pass


class PromptNotFoundError(KeyError):
    pass


class FewShotExample(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user: str = Field(min_length=1)
    assistant: str = Field(min_length=1)


class PromptParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    top_p: float | None = Field(default=None, gt=0.0, le=1.0)
    max_output_tokens: int | None = Field(default=None, ge=1, le=32000)


class PromptTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    version: str = Field(pattern=r"^v\d+$")
    task: Literal["rag_answer", "model_only", "explain_transactions", "scope_classifier"]
    description: str = Field(min_length=1)
    params: PromptParams = Field(default_factory=PromptParams)
    system: str = Field(min_length=10)
    few_shot: list[FewShotExample] = Field(default_factory=list)
    user_template: str = Field(min_length=1)
    response_format: Literal["json_object", "text"] = "text"

    @property
    def ref(self) -> str:
        return f"{self.id}@{self.version}"

    @model_validator(mode="after")
    def _check(self) -> "PromptTemplate":
        try:
            fields = {f for _, f, _, _ in string.Formatter().parse(self.user_template) if f is not None}
        except ValueError as exc:
            raise ValueError(f"user_template has unbalanced braces ({exc}); escape literal braces as {{{{ }}}}")
        required = TASK_PLACEHOLDERS[self.task]
        if fields - required:
            raise ValueError(f"user_template uses unknown placeholders {sorted(fields - required)}")
        if required - fields:
            raise ValueError(f"user_template is missing placeholders {sorted(required - fields)}")
        if self.response_format == "json_object" and "json" not in (self.system + self.user_template).lower():
            raise ValueError("response_format json_object requires the word 'JSON' in the system prompt")
        return self

    @property
    def response_format_param(self) -> dict | None:
        return {"type": "json_object"} if self.response_format == "json_object" else None

    def render(self, **values) -> list[dict]:
        """system + few-shot (user/assistant pairs) + the filled-in user turn."""
        messages = [{"role": "system", "content": self.system.strip()}]
        for ex in self.few_shot:
            messages.append({"role": "user", "content": ex.user.strip()})
            messages.append({"role": "assistant", "content": ex.assistant.strip()})
        messages.append({"role": "user", "content": self.user_template.format(**values).strip()})
        return messages


class PromptRegistry:
    def __init__(self, templates: list[PromptTemplate], directory: str = ""):
        self.directory = directory
        self._templates = {(t.id, t.version): t for t in templates}

    @classmethod
    def load(cls, directory: str) -> "PromptRegistry":
        path = Path(directory)
        if not path.is_dir():
            raise PromptConfigError(f"PROMPTS_DIR {directory!r} does not exist")
        templates, problems = [], []
        for file in sorted(path.iterdir()):
            if file.suffix not in (".yaml", ".yml"):
                continue
            m = _FILE_RE.match(file.name)
            if not m:
                problems.append(f"{file.name}: file name must be <id>.<version>.yaml")
                continue
            try:
                data = yaml.safe_load(file.read_text(encoding="utf-8"))
                template = PromptTemplate.model_validate(data)
            except (yaml.YAMLError, ValidationError, TypeError) as exc:
                problems.append(f"{file.name}: {exc}")
                continue
            if (template.id, template.version) != (m.group("id"), m.group("version")):
                problems.append(f"{file.name}: id/version inside the file ({template.ref}) do not match the file name")
                continue
            templates.append(template)
        if problems:
            raise PromptConfigError("Invalid prompt templates:\n  " + "\n  ".join(problems))
        registry = cls(templates, str(path))
        log_fields(log, "prompt templates loaded", directory=str(path), templates=registry.refs())
        return registry

    def refs(self) -> list[str]:
        return sorted(t.ref for t in self._templates.values())

    def versions(self, template_id: str) -> list[str]:
        return sorted((v for (i, v) in self._templates if i == template_id), key=lambda v: int(v[1:]))

    def get(self, template_id: str, version: str) -> PromptTemplate:
        try:
            return self._templates[(template_id, version)]
        except KeyError:
            raise PromptNotFoundError(f"{template_id}@{version}") from None

    def require(self, *refs: tuple[str, str]) -> None:
        missing = [f"{i}@{v}" for i, v in refs if (i, v) not in self._templates]
        if missing:
            raise PromptConfigError(f"Active prompt templates not found in {self.directory}: {missing}")


def resolve_params(template: PromptTemplate, settings: Settings, overrides: dict | None = None,
                   reasoning_effort: str | None = None) -> tuple[GenerationParams, dict]:
    """Effective generation parameters + where each value came from (for /ai/config and debugging).

    Precedence: built-in < template params < global env < per-task env < admin overrides.
    """
    values: dict = dict(_BUILTIN_PARAMS)
    origin = {k: "builtin" for k in GENERATION_PARAMS}
    layers = [
        ("template", template.params.model_dump(exclude_none=True)),
        ("env", {k: getattr(settings, k) for k in GENERATION_PARAMS if getattr(settings, k) is not None}),
        ("task_env", settings.task_param_overrides.get(template.task, {})),
        ("admin_override", {k: v for k, v in (overrides or {}).items() if k in GENERATION_PARAMS and v is not None}),
    ]
    for name, layer in layers:
        for key, value in layer.items():
            values[key] = value
            origin[key] = name
    params = GenerationParams(temperature=values["temperature"], top_p=values["top_p"],
                              max_output_tokens=int(values["max_output_tokens"]),
                              reasoning_effort=reasoning_effort if reasoning_effort is not None else settings.reasoning_effort)
    return params, origin
