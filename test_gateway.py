# pylint: disable=protected-access  # testes mexem em internals de main de propósito
import asyncio
import pytest
from fastapi import HTTPException

import main
import model_catalog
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


# --- descoberta de modelos / AGY_SUBSCRIPTION ---

_AGY_MODELS_OUT = (
    "Fetching available models...\n"
    "gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)\n"
    "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n"
)


def test_parse_agy_models_skips_header_and_keeps_order():
    assert model_catalog.parse_agy_models(_AGY_MODELS_OUT) == [
        "gemini-4-hydrogen-high", "gemini-4-hydrogen-low",
    ]


def test_parse_agy_models_ignores_garbage():
    assert not model_catalog.parse_agy_models("Error: not logged in\n\tsem id\nFoo Bar\tx\n")


def test_normalize_subscription():
    assert model_catalog.normalize_subscription("PRO") == "pro"
    assert model_catalog.normalize_subscription("partner") == "trial"
    assert model_catalog.normalize_subscription(" trial ") == "trial"
    assert model_catalog.normalize_subscription("") is None
    assert model_catalog.normalize_subscription("ultra") is None


_FILE_REGISTRY = {
    "agy-hydrogen": {"model": "gemini-4-hydrogen-high"},
    "agy-neon": {"model": "gemini-4-neon-high", "tiers": ["pro"]},
    "agy-flash": {"model": "gemini-3.8-flash-high", "tiers": ["pro", "trial"]},
}


def test_filter_by_subscription():
    assert set(model_catalog.filter_by_subscription(_FILE_REGISTRY, None)) == set(_FILE_REGISTRY)
    assert set(model_catalog.filter_by_subscription(_FILE_REGISTRY, "trial")) == {"agy-hydrogen", "agy-flash"}
    assert set(model_catalog.filter_by_subscription(_FILE_REGISTRY, "pro")) == set(_FILE_REGISTRY)


def test_merge_registry_keeps_known_aliases_and_adds_new_models():
    merged = model_catalog.merge_registry(_FILE_REGISTRY, ["gemini-4-hydrogen-high", "gemini-4-carbon"])
    assert merged == {
        "agy-hydrogen": {"model": "gemini-4-hydrogen-high"},
        "agy-gemini-4-carbon": {"model": "gemini-4-carbon"},
    }


def _discovery_env(monkeypatch, tmp_path, body, registry=None):
    monkeypatch.setattr(main, "AGY_BIN", _fake_agy(tmp_path, body))
    monkeypatch.setattr(main, "_agy_semaphore", asyncio.Semaphore(1))
    monkeypatch.setattr(main, "FILE_REGISTRY", registry or _FILE_REGISTRY)
    monkeypatch.setattr(main, "MODEL_REGISTRY", dict(registry or _FILE_REGISTRY))
    monkeypatch.setattr(main, "MODELS_SOURCE", "file")


async def test_refresh_models_uses_agy_listing(tmp_path, monkeypatch):
    out = tmp_path / "out.txt"
    out.write_text(_AGY_MODELS_OUT)
    _discovery_env(monkeypatch, tmp_path, f'[ "$1" = models ] && cat {out}')
    assert await main.refresh_models() is True
    assert main.MODEL_REGISTRY == {
        "agy-hydrogen": {"model": "gemini-4-hydrogen-high"},
        "agy-gemini-4-hydrogen-low": {"model": "gemini-4-hydrogen-low"},
    }
    assert main.MODELS_SOURCE == "agy"
    assert main._agy_semaphore._value == 1


async def test_refresh_models_keeps_registry_when_agy_fails(tmp_path, monkeypatch):
    _discovery_env(monkeypatch, tmp_path, "echo 'Error: not logged in' >&2; exit 1")
    assert await main.refresh_models() is False
    assert main.MODEL_REGISTRY == _FILE_REGISTRY
    assert main.MODELS_SOURCE == "file"
    assert main._agy_semaphore._value == 1


async def test_refresh_models_skips_when_agy_busy(tmp_path, monkeypatch):
    _discovery_env(monkeypatch, tmp_path, "exit 99")
    async with main._agy_semaphore:
        assert await main.refresh_models() is False
    assert main.MODELS_SOURCE == "file"


async def test_discovery_timeout_kills_agy(tmp_path, monkeypatch):
    _discovery_env(monkeypatch, tmp_path, "sleep 5")
    monkeypatch.setattr(main, "_DISCOVERY_TIMEOUT", 0.2)
    assert await main._discover_models() is None
    assert main._agy_semaphore._value == 1


def test_entitlement_desync_warning(monkeypatch, caplog):
    monkeypatch.setattr(main, "FILE_REGISTRY", _FILE_REGISTRY)
    monkeypatch.setattr(main, "SUBSCRIPTION", "pro")
    main._check_entitlement(["gemini-4-hydrogen-high"])
    assert "entitlement desync" in caplog.text
    caplog.clear()
    main._check_entitlement(["gemini-4-hydrogen-high", "gemini-4-neon-high"])
    assert "entitlement desync" not in caplog.text
    monkeypatch.setattr(main, "SUBSCRIPTION", "trial")
    main._check_entitlement(["gemini-4-hydrogen-high"])
    assert "entitlement desync" not in caplog.text


# --- AGY_MODEL_PREFIX ---

def test_normalize_prefix():
    assert model_catalog.normalize_prefix(None) == "agy"
    assert model_catalog.normalize_prefix("  ") == "agy"
    assert model_catalog.normalize_prefix("agy-agent-") == "agy-agent"
    with pytest.raises(ValueError):
        model_catalog.normalize_prefix("Agy Agent")


def test_apply_prefix_rewrites_only_agy_aliases():
    registry = {"agy-hydrogen": {"model": "h"}, "custom": {"model": "c"}}
    assert model_catalog.apply_prefix(registry, "agy") == registry
    assert model_catalog.apply_prefix(registry, "agent") == {
        "agent-hydrogen": {"model": "h"}, "custom": {"model": "c"},
    }


def test_merge_registry_uses_prefix_for_new_models():
    merged = model_catalog.merge_registry({}, ["gemini-4-carbon"], "agent")
    assert merged == {"agent-gemini-4-carbon": {"model": "gemini-4-carbon"}}
