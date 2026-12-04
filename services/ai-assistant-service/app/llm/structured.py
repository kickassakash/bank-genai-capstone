"""Structured model output: ``{answer, sources, confidence}`` validated with pydantic before use.

``parse_structured_answer`` is tolerant of common model formatting slips (code fences, prose around
the JSON object, page numbers as strings, confidence given as a percentage, sources as strings) and
reports whether a local repair was needed. If parsing still fails the caller may ask the model once
more for a corrected JSON object (``STRUCTURED_OUTPUT_REPAIR_ATTEMPTS``) and otherwise falls back to a
safe "not found" answer.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

_FENCE_RE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")
_SOURCE_STR_RE = re.compile(r"^\s*(?P<doc>[^,(]+?)\s*(?:[,(]\s*)?(?:page|p\.?)\s*(?P<page>\d+)\)?\s*$", re.IGNORECASE)

REPAIR_INSTRUCTION = (
    "Your previous reply was not a valid JSON object in the required format. Reply again with ONLY a "
    'JSON object of the form {"answer": "...", "sources": [{"document": "...", "page": 1}], '
    '"confidence": 0.0} and nothing else.'
)


class SourceRef(BaseModel):
    document: str = Field(min_length=1, max_length=200)
    page: int = Field(ge=1, le=100000)

    @model_validator(mode="before")
    @classmethod
    def _coerce(cls, value: Any) -> Any:
        if isinstance(value, str):
            m = _SOURCE_STR_RE.match(value)
            if m:
                return {"document": m.group("doc").strip(), "page": int(m.group("page"))}
            return value
        if isinstance(value, dict) and "document" not in value:
            for alt in ("doc", "name", "source", "file", "document_name"):
                if alt in value:
                    value = {**value, "document": value[alt]}
                    break
        return value


class StructuredAnswer(BaseModel):
    answer: str = Field(min_length=1, max_length=8000)
    sources: list[SourceRef] = Field(default_factory=list)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)

    @field_validator("answer")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("answer must not be empty")
        return v

    @field_validator("sources", mode="before")
    @classmethod
    def _drop_invalid_sources(cls, v: Any) -> Any:
        # One malformed citation should not discard the whole answer; the grounding check decides later.
        if v is None:
            return []
        if not isinstance(v, list):
            v = [v]
        valid = []
        for item in v:
            try:
                valid.append(SourceRef.model_validate(item))
            except ValidationError:
                continue
        return valid

    @field_validator("confidence", mode="before")
    @classmethod
    def _confidence(cls, v: Any) -> Any:
        if v is None:
            return 0.0
        if isinstance(v, str):
            v = v.strip().rstrip("%")
            try:
                v = float(v)
            except ValueError:
                return v
        if isinstance(v, (int, float)) and 1.0 < v <= 100.0:
            return v / 100.0  # "85" or "85%" -> 0.85
        return v


@dataclass
class ParseOutcome:
    answer: StructuredAnswer | None
    repaired: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.answer is not None


def _extract_json_object(text: str) -> str | None:
    """Return the first balanced top-level {...} block in ``text`` (string-aware)."""
    start = text.find("{")
    while start != -1:
        depth, in_str, escape = 0, False, False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start:i + 1]
        start = text.find("{", start + 1)
    return None


def parse_json_object(content: str | None) -> tuple[dict | None, bool]:
    """Parse a JSON object from model output. Returns (object, repaired)."""
    if not content or not content.strip():
        return None, False
    text = content.strip()
    try:
        value = json.loads(text)
        return (value, False) if isinstance(value, dict) else (None, False)
    except ValueError:
        pass
    candidate = _FENCE_RE.sub("", text).strip()
    block = _extract_json_object(candidate)
    if block is None:
        return None, True
    try:
        value = json.loads(block)
    except ValueError:
        # last resort: trailing commas before } or ]
        try:
            value = json.loads(re.sub(r",\s*([}\]])", r"\1", block))
        except ValueError:
            return None, True
    return (value, True) if isinstance(value, dict) else (None, True)


def parse_structured_answer(content: str | None) -> ParseOutcome:
    obj, repaired = parse_json_object(content)
    if obj is None:
        return ParseOutcome(None, repaired, "invalid_json")
    try:
        return ParseOutcome(StructuredAnswer.model_validate(obj), repaired)
    except ValidationError as exc:
        fields = sorted({".".join(str(p) for p in e["loc"]) or "root" for e in exc.errors()})
        return ParseOutcome(None, repaired, "schema_validation_failed: " + ",".join(fields))
