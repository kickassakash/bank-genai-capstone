"""Connectivity check for Azure OpenAI (chat, tool calling, JSON, embeddings) and Azure Blob Storage.

Reads settings from environment variables (pass the .env with --env-file). Never prints secrets.
Run on the VM:
  docker run --rm --env-file .env -v "$PWD/scripts:/s" python:3.12-slim \
    sh -c "pip install -q openai azure-storage-blob && python /s/check_azure.py"
"""
import json
import os
import sys
import time

from openai import AzureOpenAI, OpenAI

results = []


def report(name, ok, detail=""):
    results.append(ok)
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)


def need(var):
    v = os.environ.get(var, "")
    if not v or v.startswith("<"):
        report(f"env {var}", False, "missing or still a placeholder")
        return None
    return v


endpoint = need("AZURE_OPENAI_ENDPOINT")
key = need("AZURE_OPENAI_API_KEY")
chat_dep = need("AZURE_OPENAI_CHAT_DEPLOYMENT")
emb_dep = need("AZURE_OPENAI_EMBEDDING_DEPLOYMENT")
conn = need("AZURE_STORAGE_CONNECTION_STRING")
container = os.environ.get("AZURE_STORAGE_CONTAINER", "bank-policies")
# gpt-6.1-terra is a reasoning model: temperature/top_p and function tools on /chat/completions
# are only accepted with reasoning_effort="none" (verified by scripts/probe_reasoning.py).
effort = os.environ.get("AZURE_OPENAI_REASONING_EFFORT", "none")
R = {"reasoning_effort": effort} if effort else {}

client = None
if endpoint and key:
    if endpoint.rstrip("/").endswith("/openai/v1"):
        client = OpenAI(base_url=endpoint.rstrip("/") + "/", api_key=key, timeout=60, max_retries=2)
        print(f"Using Azure OpenAI v1 endpoint: {endpoint}")
    else:
        api_version = os.environ.get("AZURE_OPENAI_API_VERSION", "2024-10-21")
        client = AzureOpenAI(azure_endpoint=endpoint, api_key=key, api_version=api_version, timeout=60, max_retries=2)
        print(f"Using Azure OpenAI classic endpoint: {endpoint} (api-version {api_version})")

# 1. Plain chat completion + token usage
if client and chat_dep:
    try:
        t = time.time()
        r = client.chat.completions.create(**R, 
            model=chat_dep,
            messages=[{"role": "system", "content": "Reply with exactly: pong"},
                      {"role": "user", "content": "ping"}],
            max_completion_tokens=200,
        )
        u = r.usage
        report("chat completion", True,
               f"model={r.model} reply={r.choices[0].message.content!r} "
               f"tokens prompt={u.prompt_tokens} completion={u.completion_tokens} total={u.total_tokens} "
               f"latency={time.time() - t:.2f}s")
    except Exception as e:
        report("chat completion", False, f"{type(e).__name__}: {e}")

    # 2. Sampling params (temperature/top_p) — some reasoning models reject them
    try:
        client.chat.completions.create(**R, model=chat_dep, messages=[{"role": "user", "content": "Say ok"}],
                                       temperature=0.2, top_p=0.9, max_completion_tokens=50)
        report("temperature/top_p accepted", True)
    except Exception as e:
        report("temperature/top_p accepted", False, f"{type(e).__name__}: {str(e)[:300]}")

    # 3. JSON mode
    try:
        r = client.chat.completions.create(**R, 
            model=chat_dep, response_format={"type": "json_object"}, max_completion_tokens=200,
            messages=[{"role": "system", "content": "Return JSON with keys answer and confidence."},
                      {"role": "user", "content": "Is the sky blue?"}])
        parsed = json.loads(r.choices[0].message.content)
        report("JSON response_format", True, f"keys={sorted(parsed)}")
    except Exception as e:
        report("JSON response_format", False, f"{type(e).__name__}: {str(e)[:300]}")

    # 4. Tool calling
    try:
        tools = [{"type": "function", "function": {
            "name": "get_recent_transactions",
            "description": "Get the caller's recent transactions for an account",
            "parameters": {"type": "object", "properties": {"account_id": {"type": "string"}},
                           "required": ["account_id"]}}}]
        r = client.chat.completions.create(**R, 
            model=chat_dep, tools=tools, max_completion_tokens=300,
            messages=[{"role": "user", "content": "Explain my last transactions on account ACC-1001."}])
        calls = r.choices[0].message.tool_calls or []
        report("tool calling", bool(calls),
               f"called={[c.function.name + c.function.arguments for c in calls]}" if calls else "model did not call the tool")
    except Exception as e:
        report("tool calling", False, f"{type(e).__name__}: {str(e)[:300]}")

# 5. Embeddings
if client and emb_dep:
    try:
        r = client.embeddings.create(model=emb_dep, input=["minimum balance for a savings account"])
        report("embeddings", True, f"dimensions={len(r.data[0].embedding)} tokens={r.usage.total_tokens}")
    except Exception as e:
        report("embeddings", False, f"{type(e).__name__}: {e}")

# 6. Blob Storage: create container if missing, write/read/delete a probe blob
if conn:
    try:
        from azure.storage.blob import BlobServiceClient
        svc = BlobServiceClient.from_connection_string(conn)
        cc = svc.get_container_client(container)
        if not cc.exists():
            cc.create_container()
            print(f"Created container '{container}'")
        probe = cc.get_blob_client("_connectivity-probe.txt")
        probe.upload_blob(b"ok", overwrite=True)
        data = probe.download_blob().readall()
        probe.delete_blob()
        names = [b.name for b in cc.list_blobs()]
        report("blob storage", data == b"ok",
               f"account={svc.account_name} container={container} existing_blobs={len(names)}")
    except Exception as e:
        report("blob storage", False, f"{type(e).__name__}: {e}")

print(f"\n{sum(results)}/{len(results)} checks passed")
sys.exit(0 if results and all(results) else 1)
