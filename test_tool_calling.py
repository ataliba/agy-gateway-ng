# pylint: disable=protected-access  # testes mexem em internals de main de propósito
# Os testes conferem o semáforo e o mapa de conversas internos do gateway.
# pylint: disable=protected-access
import asyncio
import json
import stat
import sys

import pytest
from fastapi import HTTPException

import main
import tool_calling
from main import ChatRequest, _build_args, chat_completions

TOOLS = [
    {"type": "function", "function": {
        "name": "list_jobs", "description": "List job postings.\nLong details here.",
        "parameters": {"type": "object", "properties": {
            "status": {"type": "string", "description": "open or closed", "enum": ["open", "closed"]}}}}},
    {"type": "function", "function": {
        "name": "read_email", "description": "Read one email.",
        "parameters": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}}},
]


# ---------- funções puras ----------

def test_content_text_accepts_none_string_and_parts():
    assert tool_calling.content_text(None) == ""
    assert tool_calling.content_text("oi") == "oi"
    parts = [
        {"type": "text", "text": "a"},
        {"type": "image_url", "image_url": {"url": "x"}},
        {"type": "text", "text": "b"},
    ]
    text = tool_calling.content_text(parts)
    assert text.startswith("a\n") and text.endswith("\nb") and "imagem omitida" in text


def test_tools_active_respects_tool_choice_none():
    assert tool_calling.tools_active(TOOLS, None)
    assert tool_calling.tools_active(TOOLS, "auto")
    assert not tool_calling.tools_active(TOOLS, "none")
    assert not tool_calling.tools_active([], "auto")


def test_prompt_has_catalog_full_transcript_and_prior_calls():
    messages = [
        {"role": "system", "content": "Você é o assistente."},
        {"role": "user", "content": "quais vagas abertas?"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function",
             "function": {"name": "list_jobs", "arguments": '{"status":"open"}'}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": '[{"title":"Dev"}]'},
    ]
    prompt = tool_calling.render_tool_prompt(messages, TOOLS, "auto")
    assert '"name":"list_jobs"' in prompt and '"name":"read_email"' in prompt
    assert "[system]\nVocê é o assistente." in prompt
    assert "[user]\nquais vagas abertas?" in prompt
    assert '<tool_call>{"name": "list_jobs", "arguments": {"status": "open"}}</tool_call>' in prompt
    assert "[tool result: list_jobs (call_1)]\n[{\"title\":\"Dev\"}]" in prompt
    assert "Do NOT use any built-in tool" in prompt
    assert prompt.rstrip().endswith("[assistant]")


@pytest.mark.parametrize("choice,rule", [
    ("required", "MUST call at least one"),
    ({"type": "function", "function": {"name": "read_email"}}, "MUST call the function `read_email`"),
])
def test_tool_choice_is_rendered(choice, rule):
    assert rule in tool_calling.render_tool_prompt([{"role": "user", "content": "x"}], TOOLS, choice)


def test_prompt_compacts_then_refuses_when_too_large(monkeypatch):
    big = [{"type": "function", "function": {"name": f"t{i}", "description": "d" * 400,
            "parameters": {"type": "object",
                           "properties": {"a": {"type": "string", "description": "x" * 400}}}}}
           for i in range(40)]
    full = tool_calling.render_tool_prompt([{"role": "user", "content": "x"}], big)
    monkeypatch.setattr(tool_calling, "MAX_PROMPT_BYTES", len(full.encode()) - 1)
    compact = tool_calling.render_tool_prompt([{"role": "user", "content": "x"}], big)
    assert len(compact) < len(full) and "x" * 400 not in compact
    monkeypatch.setattr(tool_calling, "MAX_PROMPT_BYTES", 100)
    with pytest.raises(tool_calling.PromptTooLarge):
        tool_calling.render_tool_prompt([{"role": "user", "content": "x"}], big)


def test_parse_tool_calls_openai_shape():
    out = 'Vou checar.\n<tool_call>{"name": "list_jobs", "arguments": {"status": "open"}}</tool_call>\n' \
          '<tool_call>```json\n{"name": "read_email", "arguments": "{\\"id\\": \\"7\\"}"}\n```</tool_call>'
    content, calls = tool_calling.parse_tool_calls(out, TOOLS)
    assert content == "Vou checar."
    assert [c["function"]["name"] for c in calls] == ["list_jobs", "read_email"]
    assert json.loads(calls[0]["function"]["arguments"]) == {"status": "open"}
    assert json.loads(calls[1]["function"]["arguments"]) == {"id": "7"}
    assert all(c["type"] == "function" and c["id"].startswith("call_") for c in calls)
    assert len({c["id"] for c in calls}) == 2


@pytest.mark.parametrize("out", [
    "Resposta normal, sem chamada.",
    '<tool_call>{"name": "rm_rf", "arguments": {}}</tool_call>',  # função não oferecida
    "<tool_call>não é json</tool_call>",
    '<tool_call>{"name": "list_jobs", "arguments": [1]}</tool_call>',
])
def test_parse_without_valid_call_returns_plain_text(out):
    assert tool_calling.parse_tool_calls(out, TOOLS) == (out, [])


def test_stream_deltas_are_indexed():
    _, calls = tool_calling.parse_tool_calls(
        '<tool_call>{"name":"list_jobs","arguments":{}}</tool_call>'
        '<tool_call>{"name":"read_email","arguments":{"id":"1"}}</tool_call>',
        TOOLS)
    deltas = tool_calling.stream_tool_call_deltas(calls)
    assert [d["tool_calls"][0]["index"] for d in deltas] == [0, 1]


def test_fresh_args_skip_continue():
    assert "--continue" not in _build_args("oi", "m", fresh=True)
    assert "--continue" in _build_args("oi", "m")


# ---------- fluxo completo com agy falso ----------

FAKE_AGY = r'''#!{python}
import os, sys
prompt = sys.argv[sys.argv.index("-p") + 1]
open(os.environ["FAKE_AGY_LOG"], "a").write(" ".join(a for a in sys.argv[1:-1]) + "\n")
if os.environ.get("FAKE_AGY_SLEEP"):
    import time; time.sleep(float(os.environ["FAKE_AGY_SLEEP"]))
if os.environ.get("FAKE_AGY_ASK"):
    print("Run shell command `ls`? [y/N]", flush=True)
    answer = sys.stdin.readline().strip()
    print("negado" if answer == "n" else "PERMITIDO", flush=True)
if "[tool result" in prompt.split("# Conversation", 1)[-1]:
    print("Há 1 vaga aberta: Dev.")
else:
    print('<tool_call>{{"name": "list_jobs", "arguments": {{"status": "open"}}}}</tool_call>')
'''


@pytest.fixture(name="fake_agy")
def fixture_fake_agy(tmp_path, monkeypatch):
    script = tmp_path / "agy"
    script.write_text(FAKE_AGY.format(python=sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "calls.log"
    brain = tmp_path / "brain"
    brain.mkdir()
    monkeypatch.setattr(main, "AGY_BIN", str(script))
    monkeypatch.setattr(main, "BRAIN_DIR", str(brain))
    monkeypatch.setattr(main, "MODEL_REGISTRY", {"agy-test": {"model": "real-model"}})
    monkeypatch.setenv("FAKE_AGY_LOG", str(log))
    monkeypatch.delenv("FAKE_AGY_ASK", raising=False)
    monkeypatch.delenv("FAKE_AGY_SLEEP", raising=False)
    return log


def _req(messages, **kw):
    return ChatRequest(model="agy-test", messages=messages, tools=TOOLS, **kw)


async def test_tool_call_roundtrip_non_stream(fake_agy):
    first = await chat_completions(_req([{"role": "user", "content": "quais vagas?"}], user="odysseus:s1"))
    choice = first["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    call = choice["message"]["tool_calls"][0]
    assert call["function"]["name"] == "list_jobs"

    second = await chat_completions(_req([
        {"role": "user", "content": "quais vagas?"},
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": call["id"], "content": '[{"title":"Dev"}]'},
    ], user="odysseus:s1"))
    assert second["choices"][0]["finish_reason"] == "stop"
    assert second["choices"][0]["message"] == {"role": "assistant", "content": "Há 1 vaga aberta: Dev."}
    # stateless: nunca --continue/--conversation, e o user não é mapeado pra conversa
    spawned = fake_agy.read_text().splitlines()
    assert all("--continue" not in line and "--conversation" not in line for line in spawned)
    assert main._get_user_conversation("odysseus:s1") is None
    assert main._agy_semaphore._value == main.AGY_MAX_CONCURRENT


@pytest.mark.usefixtures("fake_agy")
async def test_tool_mode_auto_denies_agy_own_tools(monkeypatch):
    monkeypatch.setenv("FAKE_AGY_ASK", "1")
    resp = await chat_completions(_req([{"role": "user", "content": "quais vagas?"}]))
    assert resp["choices"][0]["finish_reason"] == "tool_calls"
    assert "negado" in (resp["choices"][0]["message"]["content"] or "")
    assert "PERMITIDO" not in json.dumps(resp)
    assert main._agy_semaphore._value == main.AGY_MAX_CONCURRENT


async def _collect(response):
    chunks = []
    async for item in response.body_iterator:
        chunks.append(item if isinstance(item, str) else item.decode())
    return chunks


@pytest.mark.usefixtures("fake_agy")
async def test_tool_call_stream():
    resp = await chat_completions(_req([{"role": "user", "content": "quais vagas?"}], stream=True))
    chunks = await _collect(resp)
    assert chunks[-1] == "data: [DONE]\n\n"
    payloads = [json.loads(c[6:]) for c in chunks if c.startswith("data: {")]
    deltas = [p["choices"][0]["delta"] for p in payloads]
    assert deltas[0] == {"role": "assistant"}
    tool_delta = next(d for d in deltas if "tool_calls" in d)["tool_calls"][0]
    assert tool_delta["index"] == 0 and tool_delta["function"]["name"] == "list_jobs"
    assert payloads[-1]["choices"][0]["finish_reason"] == "tool_calls"
    assert main._agy_semaphore._value == main.AGY_MAX_CONCURRENT


@pytest.mark.usefixtures("fake_agy")
async def test_tool_mode_rejects_oversized_prompt(monkeypatch):
    monkeypatch.setattr(tool_calling, "MAX_PROMPT_BYTES", 10)
    with pytest.raises(HTTPException) as exc:
        await chat_completions(_req([{"role": "user", "content": "x"}]))
    assert exc.value.status_code == 413


async def test_plain_mode_still_uses_last_message_and_accepts_list_content(fake_agy):
    content = [{"type": "text", "text": "oi"}]
    req = ChatRequest(model="agy-test", messages=[{"role": "user", "content": content}])
    resp = await chat_completions(req)
    assert resp["choices"][0]["finish_reason"] == "stop"
    assert "--continue" in fake_agy.read_text()


@pytest.mark.usefixtures("fake_agy")
async def test_stream_disconnect_kills_agy_and_releases_semaphore(monkeypatch):
    monkeypatch.setenv("FAKE_AGY_SLEEP", "30")
    monkeypatch.setattr(main, "_KEEPALIVE_SECONDS", 0.05)
    resp = await chat_completions(_req([{"role": "user", "content": "quais vagas?"}], stream=True))
    gen = resp.body_iterator
    assert json.loads((await anext(gen))[6:])["choices"][0]["delta"] == {"role": "assistant"}
    assert await anext(gen) == ": keepalive\n\n"
    assert main._agy_semaphore._value == main.AGY_MAX_CONCURRENT - 1  # agy rodando
    await gen.aclose()  # cliente derrubou a conexão
    for _ in range(50):
        if main._agy_semaphore._value == main.AGY_MAX_CONCURRENT:
            break
        await asyncio.sleep(0.02)
    assert main._agy_semaphore._value == main.AGY_MAX_CONCURRENT


def test_tool_mode_never_skips_permissions(monkeypatch):
    # Com skip ligado o agy rodaria as próprias tools sem pedir permissão, e o
    # modo tools só consegue negá-las pelo pedido de permissão.
    monkeypatch.setattr(main, "SKIP_PERMISSIONS", True)
    assert "--dangerously-skip-permissions" not in _build_args("oi", "m", fresh=True)
    assert "--dangerously-skip-permissions" in _build_args("oi", "m")


# ---------- AGY_TOOLS_MODE ----------

def _settings_arg(args):
    return json.loads(args[args.index("--settings") + 1]) if "--settings" in args else None


def test_tool_mode_locks_agy_own_tools():
    # deny vence o allow do settings.json do agy: nada de comando, arquivo ou MCP próprio.
    deny = _settings_arg(_build_args("oi", "m", fresh=True))["permissions"]["deny"]
    assert {"command(*)", "read_file(*)", "write_file(*)", "mcp(*)"} <= set(deny)


@pytest.mark.parametrize("mode", ["mixed", "agent"])
def test_plain_mode_keeps_agy_tools_outside_client(monkeypatch, mode):
    monkeypatch.setattr(main, "TOOLS_MODE", mode)
    monkeypatch.setattr(main, "SKIP_PERMISSIONS", True)
    args = _build_args("oi", "m")
    assert "--settings" not in args
    assert "--dangerously-skip-permissions" in args


def test_client_mode_locks_plain_chat_too(monkeypatch):
    monkeypatch.setattr(main, "TOOLS_MODE", "client")
    monkeypatch.setattr(main, "SKIP_PERMISSIONS", True)
    args = _build_args("oi", "m")
    assert _settings_arg(args) is not None
    assert "--dangerously-skip-permissions" not in args


async def test_agent_mode_ignores_client_tools(fake_agy, monkeypatch):
    monkeypatch.setattr(main, "TOOLS_MODE", "agent")
    resp = await chat_completions(_req([{"role": "user", "content": "quais vagas?"}]))
    choice = resp["choices"][0]
    assert choice["finish_reason"] == "stop"
    assert "tool_calls" not in choice["message"]
    assert "--settings" not in fake_agy.read_text()


async def test_mixed_mode_tool_request_runs_locked(fake_agy):
    await chat_completions(_req([{"role": "user", "content": "quais vagas?"}]))
    assert "--settings" in fake_agy.read_text()
