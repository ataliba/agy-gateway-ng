import asyncio
import pytest
from fastapi import HTTPException

import main
from main import _build_args, _require_api_key, _detect_permission_prompt

def test_print_flag_always_present():
    args = _build_args("oi", "gemini-3.8-flash-low")
    assert "-p" in args

def test_model_flag_uses_real_name():
    args = _build_args("oi", "claude-sonnet-4-6")
    assert "--model" in args
    idx = args.index("--model")
    assert args[idx + 1] == "claude-sonnet-4-6"

def test_conversation_id_uses_conversation_flag_not_continue():
    args = _build_args("oi", "gemini-3.8-flash-low", conversation_id="abc-123")
    idx = args.index("--conversation")
    assert args[idx + 1] == "abc-123"
    assert "--continue" not in args

def test_no_conversation_id_falls_back_to_continue():
    args = _build_args("oi", "gemini-3.8-flash-low")
    assert "--continue" in args
    assert "--conversation" not in args

def test_skip_permissions_off_by_default():
    args = _build_args("oi", "gemini-3.8-flash-low")
    assert "--dangerously-skip-permissions" not in args

def test_skip_permissions_flag_added_when_enabled(monkeypatch):
    monkeypatch.setattr(main, "SKIP_PERMISSIONS", True)
    args = _build_args("oi", "gemini-3.8-flash-low")
    assert "--dangerously-skip-permissions" in args

@pytest.mark.asyncio
async def test_require_api_key_passes_when_unset(monkeypatch):
    monkeypatch.setattr(main, "API_KEY", "")
    await _require_api_key(authorization=None)  # não deve levantar

@pytest.mark.asyncio
async def test_require_api_key_rejects_missing_header(monkeypatch):
    monkeypatch.setattr(main, "API_KEY", "segredo")
    with pytest.raises(HTTPException) as exc:
        await _require_api_key(authorization=None)
    assert exc.value.status_code == 401

@pytest.mark.asyncio
async def test_require_api_key_accepts_correct_bearer(monkeypatch):
    monkeypatch.setattr(main, "API_KEY", "segredo")
    await _require_api_key(authorization="Bearer segredo")  # não deve levantar

def test_detect_permission_prompt_matches_run_confirmation():
    tail = "Vou rodar:\nrm -rf /tmp/x\nExecute this command? [y/N]"
    cmd = _detect_permission_prompt(tail)
    assert cmd == "Execute this command? [y/N]"

def test_detect_permission_prompt_ignores_unrelated_yn_lines():
    tail = "Deseja continuar mesmo assim? [y/N]"  # tem [y/N] mas nenhuma keyword de ação
    assert _detect_permission_prompt(tail) is None

def test_detect_permission_prompt_ignores_plain_text():
    tail = "Aqui está o resultado do seu pedido, sem pedir nada."
    assert _detect_permission_prompt(tail) is None


def _fake_agy(tmp_path, body):
    script = tmp_path / "fake-agy"
    script.write_text("#!/bin/sh\n" + body + "\n")
    script.chmod(0o755)
    return str(script)


async def test_stream_sends_keepalive_while_agy_is_silent(tmp_path, monkeypatch):
    # agy -p imprime tudo só no fim; sem keepalive o cliente estoura o read
    # timeout e desconecta antes da resposta chegar.
    monkeypatch.setattr(main, "AGY_BIN", _fake_agy(tmp_path, "sleep 0.5; echo resposta"))
    monkeypatch.setattr(main, "BRAIN_DIR", str(tmp_path / "brain"))
    monkeypatch.setattr(main, "_KEEPALIVE_SECONDS", 0.1)
    req = main.ChatRequest(model="agy-x", messages=[{"role": "user", "content": "oi"}], stream=True)
    chunks = [c async for c in main._stream_chat_completion(req, "m", "oi", None, "t")]
    assert ": keepalive\n\n" in chunks
    assert any("resposta" in c for c in chunks)
    assert chunks[-1] == "data: [DONE]\n\n"
    assert main._agy_semaphore._value == main.AGY_MAX_CONCURRENT


async def test_stream_silent_agy_times_out(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "AGY_BIN", _fake_agy(tmp_path, "sleep 5"))
    monkeypatch.setattr(main, "BRAIN_DIR", str(tmp_path / "brain"))
    monkeypatch.setattr(main, "_KEEPALIVE_SECONDS", 0.05)
    monkeypatch.setattr(main, "PRINT_TIMEOUT", 0.2)
    req = main.ChatRequest(model="agy-x", messages=[{"role": "user", "content": "oi"}], stream=True)
    chunks = [c async for c in main._stream_chat_completion(req, "m", "oi", None, "t")]
    assert any("excedeu timeout" in c for c in chunks)
    assert main._agy_semaphore._value == main.AGY_MAX_CONCURRENT


async def _cancel_twice(task, ticks=1):
    # 1º cancel cai no drain; o 2º cai no `await proc.wait()` do handler de
    # limpeza — é o que acontece quando o cliente desconecta no modo tools
    # (o generator cancela a task e o próprio cancelamento do request propaga).
    await asyncio.sleep(0.2)
    task.cancel()
    for _ in range(ticks):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)


async def test_run_agy_double_cancel_during_drain_releases_semaphore(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "AGY_BIN", _fake_agy(tmp_path, "sleep 5"))
    monkeypatch.setattr(main, "BRAIN_DIR", str(tmp_path / "brain"))
    monkeypatch.setattr(main, "_agy_semaphore", asyncio.Semaphore(main.AGY_MAX_CONCURRENT))
    task = asyncio.create_task(main._run_agy("oi", "m", rid="t", fresh=True))
    await _cancel_twice(task)
    assert main._agy_semaphore._value == main.AGY_MAX_CONCURRENT


async def test_tool_stream_client_disconnect_releases_semaphore(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "AGY_BIN", _fake_agy(tmp_path, "sleep 5"))
    monkeypatch.setattr(main, "BRAIN_DIR", str(tmp_path / "brain"))
    monkeypatch.setattr(main, "_KEEPALIVE_SECONDS", 0.05)
    monkeypatch.setattr(main, "_agy_semaphore", asyncio.Semaphore(main.AGY_MAX_CONCURRENT))
    req = main.ChatRequest(
        model="agy-x", messages=[{"role": "user", "content": "oi"}], stream=True,
        tools=[{"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}],
    )

    async def consume():
        async for _ in main._stream_tool_completion(req, "m", "oi", "t"):
            pass

    # 2+ ticks: o 2º cancel chega com a task interna já no `await proc.wait()`
    # da limpeza — mesmo caminho que travou a prod em 2026-11-30.
    await _cancel_twice(asyncio.create_task(consume()), ticks=3)
    assert main._agy_semaphore._value == main.AGY_MAX_CONCURRENT
