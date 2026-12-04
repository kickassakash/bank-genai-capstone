"""Probe which sampling/tool features gpt-6.1-terra accepts at each reasoning_effort."""
import os
from openai import OpenAI
c = OpenAI(base_url=os.environ["AZURE_OPENAI_ENDPOINT"].rstrip("/") + "/", api_key=os.environ["AZURE_OPENAI_API_KEY"])
m = os.environ["AZURE_OPENAI_CHAT_DEPLOYMENT"]
tools = [{"type": "function", "function": {"name": "get_recent_transactions", "description": "Get the caller's recent transactions",
          "parameters": {"type": "object", "properties": {"account_id": {"type": "string"}}, "required": ["account_id"]}}}]
msg = [{"role": "user", "content": "Explain my last transactions on account ACC-1001."}]
def t(name, **kw):
    try:
        r = c.chat.completions.create(model=m, messages=msg, max_completion_tokens=300, **kw)
        ch = r.choices[0].message
        extra = f"tool_calls={[x.function.name for x in ch.tool_calls]}" if ch.tool_calls else f"text={ch.content[:40]!r}"
        rt = getattr(r.usage.completion_tokens_details, "reasoning_tokens", None)
        print(f"[OK]   {name}: {extra} reasoning_tokens={rt}")
    except Exception as e:
        print(f"[FAIL] {name}: {str(e)[:160]}")
for eff in ["none", "low", "medium"]:
    t(f"effort={eff} plain", reasoning_effort=eff)
t("effort=none temperature=0.2", reasoning_effort="none", temperature=0.2)
t("effort=none temperature=0.0", reasoning_effort="none", temperature=0.0)
t("effort=none top_p=0.9", reasoning_effort="none", top_p=0.9)
t("effort=none tools", reasoning_effort="none", tools=tools)
t("effort=none tools+temp0.2", reasoning_effort="none", tools=tools, temperature=0.2)
t("effort=low tools", reasoning_effort="low", tools=tools)
