"""LLM-as-judge for experiment E5: count unsupported statements in an answer.

Calls Azure OpenAI directly with the ``openai`` SDK (the eval runs on the host, outside the
service), using AZURE_OPENAI_ENDPOINT / AZURE_OPENAI_API_KEY / AZURE_OPENAI_CHAT_DEPLOYMENT /
AZURE_OPENAI_REASONING_EFFORT from the environment or the ``.env`` file. The evidence given to the
judge is the full text of the bank's source documents (``sample-docs/src/*.md``), so every claim is
checked against the whole corpus, not only the chunks the assistant happened to retrieve.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from evalkit import ROOT, EVAL_DIR, EvalConfig

JUDGE_PROMPT = EVAL_DIR / "judge_prompt.yaml"
SRC_DIR = ROOT / "sample-docs" / "src"
DEMO_DOC = "fixed-deposit-and-locker-policy.pdf"
_FRONT_MATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)


def load_reference_documents(include_demo: bool = False, src_dir: Path = SRC_DIR) -> dict[str, str]:
    """Map published document name (front matter ``output:``) -> markdown body."""
    docs: dict[str, str] = {}
    for path in sorted(src_dir.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        name = path.stem
        m = _FRONT_MATTER.match(text)
        if m:
            meta = yaml.safe_load(m.group(1)) or {}
            # "demo/fixed-deposit-and-locker-policy.pdf" is uploaded under its base name
            name = Path(str(meta.get("output") or name)).name
            text = text[m.end():]
        if name == DEMO_DOC and not include_demo:
            continue
        docs[name] = text.strip()
    return docs


@dataclass
class JudgeResult:
    total_claims: int
    supported: int
    unsupported: int
    contradicted: int
    claims: list[dict]
    prompt_tokens: int = 0
    completion_tokens: int = 0
    error: str | None = None

    @property
    def ungrounded(self) -> int:
        """Unsupported + contradicted: every statement the documents do not back."""
        return self.unsupported + self.contradicted


class Judge:
    def __init__(self, config: EvalConfig, include_demo: bool = False, prompt_path: Path = JUDGE_PROMPT,
                 client: Any = None):
        self.spec = yaml.safe_load(prompt_path.read_text(encoding="utf-8"))
        self.deployment = config.get("AZURE_OPENAI_JUDGE_DEPLOYMENT") or config.get("AZURE_OPENAI_CHAT_DEPLOYMENT")
        self.reasoning_effort = (config.get("AZURE_OPENAI_REASONING_EFFORT") or "").strip() or None
        if not self.deployment:
            raise SystemExit("error: AZURE_OPENAI_CHAT_DEPLOYMENT is not set (needed for the E5 judge)")
        self.client = client or self._make_client(config)
        docs = load_reference_documents(include_demo)
        # Documents first and identical for every call -> benefits from prompt caching.
        self.documents = "\n\n".join(f"=== document: {name} ===\n{body}" for name, body in docs.items())

    @staticmethod
    def _make_client(config: EvalConfig) -> Any:
        from openai import AzureOpenAI, OpenAI

        endpoint = config.get("AZURE_OPENAI_ENDPOINT")
        key = config.get("AZURE_OPENAI_API_KEY")
        if not endpoint or not key or key.startswith("<"):
            raise SystemExit("error: AZURE_OPENAI_ENDPOINT / AZURE_OPENAI_API_KEY are not set (needed for the E5 judge)")
        timeout = float(config.get("AZURE_OPENAI_TIMEOUT_SECONDS", "60") or 60)
        retries = int(config.get("AZURE_OPENAI_MAX_RETRIES", "3") or 3)
        if endpoint.rstrip("/").endswith("/openai/v1"):
            return OpenAI(base_url=endpoint.rstrip("/") + "/", api_key=key, timeout=timeout, max_retries=retries)
        return AzureOpenAI(azure_endpoint=endpoint, api_key=key,
                           api_version=config.get("AZURE_OPENAI_API_VERSION") or "2024-10-21",
                           timeout=timeout, max_retries=retries)

    def judge(self, question: str, answer: str, expected_answer: str = "") -> JudgeResult:
        params = self.spec.get("params") or {}
        kwargs: dict[str, Any] = {
            "model": self.deployment,
            "messages": [
                {"role": "system", "content": self.spec["system"]},
                {"role": "user", "content": self.spec["user_template"].format(
                    documents=self.documents, question=question, expected_answer=expected_answer or "(none)",
                    answer=answer or "(empty)")},
            ],
            "response_format": {"type": "json_object"},
            "max_completion_tokens": int(params.get("max_output_tokens", 1200)),
        }
        if self.reasoning_effort:
            kwargs["reasoning_effort"] = self.reasoning_effort
        if self.reasoning_effort in (None, "none") and params.get("temperature") is not None:
            kwargs["temperature"] = float(params["temperature"])

        last_error = None
        for attempt in range(3):
            try:
                resp = self.client.chat.completions.create(**kwargs)
                content = resp.choices[0].message.content or "{}"
                result = parse_judgement(content)
                usage = getattr(resp, "usage", None)
                result.prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
                result.completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
                return result
            except (ValueError, KeyError, TypeError) as exc:  # malformed JSON -> retry once more
                last_error = f"invalid judge output: {exc}"
            except Exception as exc:  # SDK errors (already retried by the SDK for 429/5xx)
                last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(1.5 * (attempt + 1))
        return JudgeResult(0, 0, 0, 0, [], error=last_error)


def parse_judgement(content: str) -> JudgeResult:
    """Parse the judge JSON. Counts are recomputed from the claim list (the model's own totals are
    only used when no claim list is returned)."""
    data = json.loads(content)
    if not isinstance(data, dict):
        raise ValueError("judge output is not a JSON object")
    claims = data.get("claims")
    if isinstance(claims, list) and claims:
        verdicts = [str(c.get("verdict", "")).strip().lower() for c in claims if isinstance(c, dict)]
        supported = verdicts.count("supported")
        contradicted = verdicts.count("contradicted")
        unsupported = len(verdicts) - supported - contradicted  # unknown labels count as unsupported
        return JudgeResult(len(verdicts), supported, unsupported, contradicted,
                           [c for c in claims if isinstance(c, dict)])
    return JudgeResult(int(data.get("total_claims", 0) or 0), int(data.get("supported", 0) or 0),
                       int(data.get("unsupported", 0) or 0), int(data.get("contradicted", 0) or 0), [])
