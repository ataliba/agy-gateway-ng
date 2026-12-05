import re
import time
import uuid
import json
import asyncio
import logging
import os
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import yaml
from fastapi import FastAPI, HTTPException, Header, Depends
from fastapi.responses import StreamingResponse, JSONResponse
from pydantic import BaseModel, ConfigDict

import model_catalog
import tool_calling

AGY_BIN = os.getenv("AGY_BIN", "agy")
CONTINUE_CONVERSATION = os.getenv("AGY_CONTINUE", "true").lower() == "true"
MODELS_FILE = os.getenv("MODELS_FILE", "models.yaml")
PRINT_TIMEOUT = int(os.getenv("AGY_TIMEOUT", "300"))
# intervalo do comentário SSE `: keepalive` enquanto o agy não imprime nada
_KEEPALIVE_SECONDS = 15
BRAIN_DIR = os.getenv(
    "BRAIN_DIR", os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-cli", "brain")
)
AGY_MAX_CONCURRENT = int(os.getenv("AGY_MAX_CONCURRENT", "1"))
AGY_MAX_USERS = int(os.getenv("AGY_MAX_USERS", "1000"))
API_KEY = os.getenv("AGY_API_KEY", "").strip()
SKIP_PERMISSIONS = os.getenv("AGY_SKIP_PERMISSIONS", "false").lower() == "true"
# Descoberta de modelos: o catálogo do agy depende do plano da conta Google AI
# (Pro direto x parceiro/trial) e muda do lado do servidor. Com isto ligado o
# gateway roda `agy models` e anuncia só o que a conta aceita de verdade.
DISCOVER_MODELS = os.getenv("AGY_DISCOVER_MODELS", "true").lower() == "true"
# segundos entre redescobertas; 0 = só no startup
MODELS_REFRESH_SECONDS = int(os.getenv("AGY_MODELS_REFRESH", "3600"))
_DISCOVERY_TIMEOUT = 60

# Papel desta instância quanto a ferramentas:
#   client: o agy é só o modelo — nunca usa ferramenta própria; tools vêm do cliente.
#   agent:  o agy usa as ferramentas dele (allow-list do settings.json); `tools`
#           do cliente são ignoradas e o agy devolve só o texto final.
#   mixed (default, compat): request com `tools` = client; sem `tools` = agent.
_TOOLS_MODES = ("client", "agent", "mixed")
TOOLS_MODE = os.getenv("AGY_TOOLS_MODE", "mixed").strip().lower()
if TOOLS_MODE not in _TOOLS_MODES:
    raise SystemExit(f"AGY_TOOLS_MODE={TOOLS_MODE!r} inválido; use {'|'.join(_TOOLS_MODES)}")
# Bloqueia toda ferramenta local do agy: `deny` vence o `allow` do settings.json
# (testado com agy 1.5.23/1.5.24). `--settings` vale só pra sessão, nunca é salvo.
# Busca na web (grounding do Google, do lado do servidor) não é afetada.
_LOCKED_SETTINGS = json.dumps({
    "permissions": {
        "allow": [],
        "deny": ["read_file(*)", "write_file(*)", "command(*)", "mcp(*)"],
    },
})

ANSI = re.compile(r'\x1b\[[0-9;]*[a-zA-Z]')

logger = logging.getLogger("agy-gateway")
_LOG_LEVEL = os.getenv("AGY_LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=_LOG_LEVEL,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger.setLevel(_LOG_LEVEL)

# agy trava o banco local (brain dir) por processo — serializa execuções pra evitar
# corrida entre requests concorrentes disputando a mesma trava.
_agy_semaphore = asyncio.Semaphore(AGY_MAX_CONCURRENT)

# mapeia identificador de usuário (campo "user" do request) -> conversation_id do agy,
# assim cada cliente segue a própria conversa em vez de todos brigarem pela última (--continue).
# OrderedDict com LRU limitado a AGY_MAX_USERS — sem isso, um cliente que manda um "user"
# diferente a cada request (ex: UUID por sessão) cresce esse dict pra sempre, já que nada
# aqui expira (processo fica de pé por dias, ver AGY_TIMEOUT que é só timeout de processo).
_user_conversations: "OrderedDict[str, str]" = OrderedDict()


def _get_user_conversation(user: str) -> str | None:
    conversation_id = _user_conversations.get(user)
    if conversation_id is not None:
        _user_conversations.move_to_end(user)
    return conversation_id


def _set_user_conversation(user: str, conversation_id: str) -> None:
    _user_conversations[user] = conversation_id
    _user_conversations.move_to_end(user)
    while len(_user_conversations) > AGY_MAX_USERS:
        _user_conversations.popitem(last=False)

# heurística pra detectar quando o agy tá parado esperando aprovação y/n no stdin —
# mesmo padrão usado pelo bridge Telegram irmão deste projeto (agy-gateway/src/agy-wrapper.js)
_PERMISSION_MARK = re.compile(r'\[y/N\]|\(y/n\)|\[Y/n\]|\[Allow/Deny\]', re.IGNORECASE)
_PERMISSION_KEYWORDS = re.compile(r'run|allow|execute|permission|approve', re.IGNORECASE)


def _detect_permission_prompt(tail: str) -> str | None:
    for line in tail.splitlines():
        if _PERMISSION_MARK.search(line) and _PERMISSION_KEYWORDS.search(line):
            return line.strip()
    return None


@dataclass
class PendingApproval:
    """Um processo agy pausado esperando resposta y/n de /v1/approvals/{id}."""
    proc: asyncio.subprocess.Process
    command: str
    conversation_id: str | None
    known_ids: set[str]
    output_so_far: str
    mode: str  # "sync" (via /v1/chat/completions normal) ou "stream" (via SSE)
    user: str | None = None
    model_name: str | None = None
    decision_event: asyncio.Event = field(default_factory=asyncio.Event)
    decision: bool | None = None


# approval_id -> PendingApproval, enquanto aguarda resposta de /v1/approvals/{id}
_pending_approvals: dict[str, PendingApproval] = {}


def _register_pending(
    proc, command, conversation_id, known_ids, output_so_far, mode, user=None, model_name=None
) -> str:
    approval_id = uuid.uuid4().hex
    pending = PendingApproval(
        proc, command, conversation_id, known_ids, output_so_far, mode, user, model_name
    )
    _pending_approvals[approval_id] = pending
    if mode == "sync":
        # no modo stream quem cuida do timeout é o próprio generator (segue esperando no
        # mesmo request); no modo sync o request original já retornou, então precisa
        # de alguém pra matar o processo órfão se ninguém responder a aprovação.
        asyncio.create_task(_expire_pending(approval_id))
    return approval_id


async def _kill_and_release(proc: asyncio.subprocess.Process | None) -> None:
    """Mata o agy (se ainda vivo) e libera o semáforo.

    release() fica em finally: se um 2º CancelledError chegar durante o
    `await proc.wait()` (cliente desconecta no modo tools: o generator cancela a
    task e o cancelamento do próprio request propaga de novo), o semáforo ainda
    é liberado. Sem isso, com AGY_MAX_CONCURRENT=1, todo request seguinte fica
    esperando o semáforo pra sempre sem spawnar agy."""
    try:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
    finally:
        _agy_semaphore.release()


async def _expire_pending(approval_id: str) -> None:
    await asyncio.sleep(PRINT_TIMEOUT)
    pending = _pending_approvals.pop(approval_id, None)
    if pending is None or pending.decision_event.is_set():
        return
    logger.warning(
        "approval_id=%s expirou sem resposta (pid=%s, user=%s), matando processo órfão",
        approval_id, pending.proc.pid, pending.user,
    )
    await _kill_and_release(pending.proc)


def _strip_ansi(text: str) -> str:
    return ANSI.sub('', text)


async def _require_api_key(authorization: str | None = Header(default=None)) -> None:
    if not API_KEY:
        return
    if authorization != f"Bearer {API_KEY}":
        raise HTTPException(401, "Bearer token inválido ou ausente")


def _list_conversation_ids() -> set[str]:
    """IDs das pastas de conversa no brain dir do agy (uma pasta = uma conversa)."""
    if not os.path.isdir(BRAIN_DIR):
        return set()
    return {
        name for name in os.listdir(BRAIN_DIR)
        if os.path.isdir(os.path.join(BRAIN_DIR, name))
    }


def _load_registry() -> dict:
    with open(MODELS_FILE, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


SUBSCRIPTION = model_catalog.normalize_subscription(os.getenv("AGY_SUBSCRIPTION"))
try:
    MODEL_PREFIX = model_catalog.normalize_prefix(os.getenv("AGY_MODEL_PREFIX"))
except ValueError as _exc:
    raise SystemExit(str(_exc)) from _exc
FILE_REGISTRY = model_catalog.apply_prefix(_load_registry(), MODEL_PREFIX)
MODEL_REGISTRY = model_catalog.filter_by_subscription(FILE_REGISTRY, SUBSCRIPTION)
MODELS_SOURCE = "file"


def _check_entitlement(discovered: list[str]) -> None:
    """Plano `pro` declarado mas nenhum modelo exclusivo do Pro na conta: sinal
    de entitlement desync (conta migrada de trial/parceiro que o backend ainda
    vê no perfil antigo). Só avisa — refazer `agy login` costuma resolver."""
    if SUBSCRIPTION != "pro":
        return
    pro_only = model_catalog.pro_only_models(FILE_REGISTRY)
    if pro_only and not pro_only & set(discovered):
        logger.warning(
            "AGY_SUBSCRIPTION=pro mas o agy não lista nenhum modelo exclusivo do Pro "
            "(%s). Possível entitlement desync: refaça o `agy login` no container.",
            ", ".join(sorted(pro_only)),
        )


async def _discover_models() -> list[str] | None:
    """Roda `agy models`. None se não deu (agy ocupado, erro, timeout, lista vazia).
    Segura o semáforo pra não disputar o agy com um request; se ele está ocupado,
    pula esta rodada em vez de esperar um turno que pode levar minutos."""
    if _agy_semaphore.locked():
        logger.info("descoberta de modelos adiada: agy ocupado")
        return None
    async with _agy_semaphore:
        try:
            proc = await asyncio.create_subprocess_exec(
                AGY_BIN, "models",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            )
        except OSError as exc:
            logger.warning("descoberta de modelos falhou: %s", exc)
            return None
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=_DISCOVERY_TIMEOUT)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            logger.warning("descoberta de modelos: `agy models` excedeu %ss", _DISCOVERY_TIMEOUT)
            return None
    text = out.decode(errors="replace")
    if proc.returncode != 0:
        logger.warning(
            "descoberta de modelos: `agy models` saiu com %s: %s", proc.returncode, text[-300:],
        )
        return None
    discovered = model_catalog.parse_agy_models(text)
    if not discovered:
        logger.warning("descoberta de modelos: `agy models` não listou nenhum modelo")
        return None
    return discovered


async def refresh_models() -> bool:
    """Atualiza MODEL_REGISTRY com o que o agy aceita. Se a descoberta falha,
    mantém o registro atual (último descoberto ou o do models.yaml)."""
    global MODEL_REGISTRY, MODELS_SOURCE  # pylint: disable=global-statement
    discovered = await _discover_models()
    if discovered is None:
        return False
    merged = model_catalog.merge_registry(FILE_REGISTRY, discovered, MODEL_PREFIX)
    if merged != MODEL_REGISTRY or MODELS_SOURCE != "agy":
        dropped = sorted(set(MODEL_REGISTRY) - set(merged))
        logger.info(
            "modelos do agy: %s%s", ", ".join(merged),
            f" (saíram: {', '.join(dropped)})" if dropped else "",
        )
    MODEL_REGISTRY = merged
    MODELS_SOURCE = "agy"
    _check_entitlement(discovered)
    return True


async def _models_refresh_loop() -> None:
    while True:
        try:
            await refresh_models()
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("descoberta de modelos: erro inesperado")
        if MODELS_REFRESH_SECONDS <= 0:
            return
        await asyncio.sleep(MODELS_REFRESH_SECONDS)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # em background: o startup não espera o `agy models` (até _DISCOVERY_TIMEOUT
    # se o agy estiver sem login); até lá vale o models.yaml.
    task = asyncio.create_task(_models_refresh_loop()) if DISCOVER_MODELS else None
    yield
    if task is not None:
        task.cancel()

__version__ = "0.7.6"

app = FastAPI(title="agy-gateway", version=__version__, lifespan=_lifespan)


class ChatMessage(BaseModel):
    # extra="allow": mensagens OpenAI de tool-calling trazem tool_calls,
    # tool_call_id, name — e content pode ser None ou lista de partes.
    model_config = ConfigDict(extra="allow")
    role: str
    content: Any = None


class ChatRequest(BaseModel):
    model: str
    messages: list[ChatMessage]
    stream: bool | None = False
    user: str | None = None  # identificador do cliente, usado pra isolar conversation_id
    tools: list[dict] | None = None  # function calling OpenAI — ver tool_calling.py
    tool_choice: Any = None


def _build_args(
    prompt: str, real_model: str, conversation_id: str | None = None, fresh: bool = False
) -> list[str]:
    """fresh=True: modo tools — conversa nova, sem --continue (o cliente manda o
    transcript inteiro). Modo tools ou AGY_TOOLS_MODE=client: ferramentas locais do
    agy bloqueadas via --settings (deny) e nunca --dangerously-skip-permissions."""
    locked = fresh or TOOLS_MODE == "client"
    args = [AGY_BIN, "--model", real_model]
    if locked:
        args += ["--settings", _LOCKED_SETTINGS]
    elif SKIP_PERMISSIONS:
        args.append("--dangerously-skip-permissions")
    if conversation_id:
        args += ["--conversation", conversation_id]
    elif CONTINUE_CONVERSATION and not fresh:
        args.append("--continue")
    args += ["-p", prompt]
    assert "-p" in args, "flag -p é obrigatória — sem ela o agy abre REPL interativo e trava o subprocess"
    return args


async def _iter_agy_stdout(proc: asyncio.subprocess.Process):
    """Lê stdout aos pedaços. Levanta asyncio.TimeoutError se agy ficar mudo por
    tempo demais (trava real, não pausa esperando aprovação — essa é detectada
    pelo texto do próprio pedaço lido antes de qualquer bloqueio)."""
    while True:
        chunk = await asyncio.wait_for(proc.stdout.read(1024), timeout=PRINT_TIMEOUT)
        if not chunk:
            return
        yield _strip_ansi(chunk.decode(errors="ignore"))


async def _drain_until_prompt_or_exit(
    proc: asyncio.subprocess.Process, output_so_far: str
) -> tuple[str, str | None]:
    """Acumula stdout até o processo sair ou aparecer um novo pedido de permissão.
    Retorna (saída_acumulada, comando_do_pedido_ou_None)."""
    output = output_so_far
    tail = ""
    async for text in _iter_agy_stdout(proc):
        output += text
        tail = (tail + text)[-500:]
        cmd = _detect_permission_prompt(tail)
        if cmd:
            return output, cmd
    return output, None


async def _finalize_sync(
    proc: asyncio.subprocess.Process, output: str, conversation_id: str | None, known_ids: set[str],
    rid: str = "-",
) -> dict:
    try:
        stderr = (await proc.stderr.read()).decode()
        await proc.wait()
    finally:
        # finally (não só except) porque cancelamento aqui (CancelledError, ex:
        # cliente derrubou a conexão) não pode deixar o processo órfão nem vazar
        # o semáforo — AGY_MAX_CONCURRENT default é 1, um vazamento trava tudo.
        # release() em finally aninhado: se até o proc.wait() do kill for
        # cancelado de novo (2º CancelledError), o semáforo ainda é liberado.
        try:
            if proc.returncode is None:
                logger.warning("[%s] pid=%s ainda vivo no finally, matando", rid, proc.pid)
                proc.kill()
                await proc.wait()
        finally:
            _agy_semaphore.release()
            logger.debug("[%s] semáforo liberado (finalize_sync)", rid)

    logger.info(
        "[%s] pid=%s saiu returncode=%s output_len=%d stderr_len=%d",
        rid, proc.pid, proc.returncode, len(output), len(stderr),
    )

    if proc.returncode != 0:
        raise HTTPException(500, _strip_ansi(stderr).strip() or "agy falhou sem stderr")

    stripped = output.strip()
    if not stripped:
        # agy saiu limpo (returncode 0) mas sem imprimir nada — visto sob uso alto,
        # provável rate-limit/quota do modelo engolido silenciosamente pelo agy.
        # Não devolver 200 com content vazio (cliente só reporta "empty response"
        # sem pista nenhuma) — melhor falhar alto e logar o stderr pra investigar.
        logger.warning(
            "[%s] agy saiu com output vazio (returncode 0). stderr=%r", rid, _strip_ansi(stderr).strip()
        )
        raise HTTPException(
            502, "agy retornou resposta vazia (possível rate-limit/quota do modelo)"
        )

    new_conversation_id = None
    if conversation_id is None:
        new_ids = _list_conversation_ids() - known_ids
        if new_ids:
            new_conversation_id = next(iter(new_ids))

    return {"status": "ok", "output": stripped, "new_conversation_id": new_conversation_id}


async def _run_agy(
    prompt: str,
    real_model: str,
    conversation_id: str | None = None,
    user: str | None = None,
    model_name: str | None = None,
    rid: str = "-",
    fresh: bool = False,
) -> dict:
    """Roda agy uma vez. Retorna:
      {"status": "ok", "output": str, "new_conversation_id": str|None}
      {"status": "permission_required", "approval_id": str, "command": str}
    Nesse segundo caso o semáforo continua preso — só é liberado quando
    /v1/approvals/{id} resolver ou o pedido expirar (AGY_TIMEOUT)."""
    args = _build_args(prompt, real_model, conversation_id, fresh=fresh)
    known_ids = _list_conversation_ids() if conversation_id is None else set()

    logger.debug("[%s] aguardando semáforo args=%s", rid, args[:-1])  # não loga o prompt (args[-1])
    wait_start = time.monotonic()
    await _agy_semaphore.acquire()
    wait_s = time.monotonic() - wait_start
    if wait_s > 1:
        logger.info("[%s] esperou %.1fs pelo semáforo", rid, wait_s)
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        logger.info(
            "[%s] pid=%s spawnado model=%s conversation_id=%s", rid, proc.pid, real_model, conversation_id
        )
        run_start = time.monotonic()
        output, cmd = await _drain_until_prompt_or_exit(proc, "")
        logger.debug(
            "[%s] pid=%s drain terminou em %.1fs (permissão=%s)",
            rid, proc.pid, time.monotonic() - run_start, bool(cmd),
        )
    except asyncio.TimeoutError as exc:
        logger.warning(
            "[%s] pid=%s TIMEOUT após %ds sem output novo, matando processo",
            rid, proc.pid if proc else None, PRINT_TIMEOUT,
        )
        await _kill_and_release(proc)
        raise HTTPException(
            504, f"agy excedeu timeout de {PRINT_TIMEOUT}s (comando: {' '.join(args)})"
        ) from exc
    except BaseException:
        # BaseException (não só Exception) de propósito: cancelamento do request
        # (asyncio.CancelledError, ex: cliente derrubou a conexão) NÃO é subclasse
        # de Exception e escapava sem liberar o semáforo — travava toda request
        # futura pra sempre (AGY_MAX_CONCURRENT default é 1).
        logger.warning(
            "[%s] pid=%s exceção/cancelamento durante spawn ou drain, limpando",
            rid, proc.pid if proc else None, exc_info=True,
        )
        await _kill_and_release(proc)
        raise

    if cmd:
        approval_id = _register_pending(
            proc, cmd, conversation_id, known_ids, output, "sync", user, model_name
        )
        logger.info("[%s] pid=%s pediu permissão: %r (approval_id=%s)", rid, proc.pid, cmd, approval_id)
        return {"status": "permission_required", "approval_id": approval_id, "command": cmd}

    return await _finalize_sync(proc, output, conversation_id, known_ids, rid)


async def _resume_sync(pending: PendingApproval, approved: bool, rid: str = "-") -> dict:
    """Continua um processo agy sync depois que /v1/approvals/{id} decidiu."""
    proc = pending.proc
    logger.info("[%s] pid=%s retomando após decisão approved=%s", rid, proc.pid, approved)
    try:
        proc.stdin.write(b"y\n" if approved else b"n\n")
        await proc.stdin.drain()
        output, cmd = await _drain_until_prompt_or_exit(proc, pending.output_so_far)
    except asyncio.TimeoutError as exc:
        logger.warning("[%s] pid=%s TIMEOUT após retomar aprovação, matando processo", rid, proc.pid)
        await _kill_and_release(proc)
        raise HTTPException(504, f"agy excedeu timeout de {PRINT_TIMEOUT}s") from exc
    except BaseException:
        # BaseException de propósito (mesma razão de _run_agy): cancelamento não
        # é Exception e vazava o semáforo. Cobre também stdin quebrado (processo
        # já morreu).
        logger.warning(
            "[%s] pid=%s exceção/cancelamento ao retomar aprovação, limpando", rid, proc.pid, exc_info=True
        )
        await _kill_and_release(proc)
        raise

    if cmd:
        approval_id = _register_pending(
            proc, cmd, pending.conversation_id, pending.known_ids, output,
            "sync", pending.user, pending.model_name,
        )
        logger.info("[%s] pid=%s pediu 2a permissão: %r (approval_id=%s)", rid, proc.pid, cmd, approval_id)
        return {"status": "permission_required", "approval_id": approval_id, "command": cmd}

    return await _finalize_sync(proc, output, pending.conversation_id, pending.known_ids, rid)


@app.get("/v1/models", dependencies=[Depends(_require_api_key)])
async def list_models():
    return {
        "object": "list",
        "data": [
            {"id": name, "object": "model", "owned_by": "agy-gateway"}
            for name in MODEL_REGISTRY
        ],
    }


# pylint: disable-next=too-many-branches
async def _stream_chat_completion(
    req: ChatRequest, real_model: str, prompt: str, conversation_id: str | None, rid: str = "-"
):
    # branches extras são os handlers de cleanup (kill/release do semáforo) que
    # cobrem cancelamento de conexão em cada ponto de yield — ver comentário no
    # `except BaseException` mais abaixo.
    completion_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    created = int(time.time())
    stream_start = time.monotonic()

    def _sse(delta: dict, finish_reason: str | None = None, extra: dict | None = None) -> str:
        payload = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": req.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        if extra:
            payload.update(extra)
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    yield _sse({"role": "assistant"})

    args = _build_args(prompt, real_model, conversation_id)
    known_ids = _list_conversation_ids() if conversation_id is None else set()

    await _agy_semaphore.acquire()
    output_so_far = ""
    tail = ""
    proc = None
    approval_id_pending = None  # setado enquanto há PendingApproval vivo pra este proc
    semaphore_released = False
    read_task = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        logger.info(
            "[%s] pid=%s spawnado (stream) model=%s conversation_id=%s",
            rid, proc.pid, real_model, conversation_id,
        )
        # agy -p costuma imprimir tudo só no fim: sem keepalive o cliente fica
        # minutos sem receber byte e estoura o read timeout dele (visto: 60s),
        # desconecta e reenvia o mesmo prompt — o agy nunca chega a terminar.
        last_output = time.monotonic()
        while True:
            if read_task is None:
                read_task = asyncio.ensure_future(proc.stdout.read(1024))
            done, _ = await asyncio.wait({read_task}, timeout=_KEEPALIVE_SECONDS)
            if not done:
                if time.monotonic() - last_output >= PRINT_TIMEOUT:
                    raise asyncio.TimeoutError
                yield ": keepalive\n\n"
                continue
            chunk = read_task.result()
            read_task = None
            last_output = time.monotonic()
            if not chunk:
                break
            text = _strip_ansi(chunk.decode(errors="ignore"))
            output_so_far += text
            tail = (tail + text)[-500:]
            cmd = _detect_permission_prompt(tail)

            if cmd:
                approval_id = _register_pending(
                    proc, cmd, conversation_id, known_ids, output_so_far, "stream", req.user, req.model
                )
                approval_id_pending = approval_id
                pending = _pending_approvals[approval_id]
                yield _sse(
                    {"content": None},
                    extra={"permission_required": {"approval_id": approval_id, "command": cmd}},
                )
                try:
                    await asyncio.wait_for(pending.decision_event.wait(), timeout=PRINT_TIMEOUT)
                except asyncio.TimeoutError:
                    _pending_approvals.pop(approval_id, None)
                    approval_id_pending = None
                    proc.kill()
                    try:
                        await proc.wait()
                    finally:
                        _agy_semaphore.release()
                        semaphore_released = True
                    yield _sse(
                        {"content": "\n[erro] tempo esgotado esperando aprovação"}, finish_reason="stop"
                    )
                    yield "data: [DONE]\n\n"
                    return

                _pending_approvals.pop(approval_id, None)
                approval_id_pending = None
                proc.stdin.write(b"y\n" if pending.decision else b"n\n")
                await proc.stdin.drain()
                tail = ""  # evita redetectar o mesmo prompt já respondido
                last_output = time.monotonic()
                continue

            if text:
                yield _sse({"content": text})

        stderr = (await proc.stderr.read()).decode()
        await proc.wait()
        _agy_semaphore.release()
        semaphore_released = True
        logger.info(
            "[%s] pid=%s (stream) saiu returncode=%s output_len=%d elapsed=%.1fs",
            rid, proc.pid, proc.returncode, len(output_so_far), time.monotonic() - stream_start,
        )

        if proc.returncode != 0:
            err = _strip_ansi(stderr).strip() or "agy falhou sem stderr"
            logger.warning("[%s] agy (stream) falhou. stderr=%r", rid, err[:2000])
            yield _sse({"content": f"\n[erro] {err}"}, finish_reason="stop")
            yield "data: [DONE]\n\n"
            return

        if not output_so_far.strip():
            logger.warning(
                "[%s] agy (stream) saiu com output vazio (returncode 0). stderr=%r",
                rid, _strip_ansi(stderr).strip(),
            )
            yield _sse(
                {"content": "[erro] agy retornou resposta vazia (possível rate-limit/quota do modelo)"},
                finish_reason="stop",
            )
            yield "data: [DONE]\n\n"
            return

        if conversation_id is None and req.user:
            new_ids = _list_conversation_ids() - known_ids
            if new_ids:
                _set_user_conversation(req.user, new_ids.pop())

        yield _sse({}, finish_reason="stop")
        yield "data: [DONE]\n\n"
    except asyncio.TimeoutError:
        logger.warning(
            "[%s] pid=%s (stream) TIMEOUT após %ds sem output novo, matando processo",
            rid, proc.pid if proc else None, PRINT_TIMEOUT,
        )
        if not semaphore_released:
            proc.kill()
            try:
                await proc.wait()
            finally:
                _agy_semaphore.release()
                semaphore_released = True
        yield _sse({"content": f"\n[erro] agy excedeu timeout de {PRINT_TIMEOUT}s"}, finish_reason="stop")
        yield "data: [DONE]\n\n"
        return
    except Exception as exc:
        # qualquer falha aqui (pipe quebrado, agy sumiu, etc) não pode vazar
        # o semáforo — senão todo POST /v1/chat/completions futuro trava.
        logger.warning(
            "[%s] pid=%s (stream) exceção: %s", rid, proc.pid if proc else None, exc, exc_info=True
        )
        if approval_id_pending is not None:
            _pending_approvals.pop(approval_id_pending, None)
        if not semaphore_released:
            try:
                if proc is not None:
                    proc.kill()
                    await proc.wait()
            finally:
                _agy_semaphore.release()
                semaphore_released = True
        yield _sse({"content": f"\n[erro] {exc}"}, finish_reason="stop")
        yield "data: [DONE]\n\n"
        return
    except BaseException:
        # BaseException de propósito, não Exception: quando o cliente derruba a
        # conexão no meio do stream, o Starlette fecha este generator jogando
        # GeneratorExit (ou CancelledError) no ponto do último `yield` — nenhum
        # dos dois é subclasse de Exception, então escapava dos handlers acima
        # sem nunca matar o processo agy nem liberar o semáforo. Como
        # AGY_MAX_CONCURRENT default é 1, um único disconnect nesse ponto travava
        # toda request futura pra sempre (era isto o "gateway parou de responder
        # depois de uns dias"). Aqui só limpa e repropaga — nunca faz yield,
        # porque yield dentro de um handler de GeneratorExit é erro em runtime.
        logger.warning(
            "[%s] pid=%s (stream) generator encerrado (cliente desconectou?) elapsed=%.1fs output_len=%d",
            rid, proc.pid if proc else None, time.monotonic() - stream_start, len(output_so_far),
        )
        if approval_id_pending is not None:
            _pending_approvals.pop(approval_id_pending, None)
        if not semaphore_released:
            # release() em finally: se até este await proc.wait() levar um 2º
            # CancelledError (comum quando o disconnect cancela a task de novo
            # durante a limpeza), o semáforo ainda assim é liberado — sem isso
            # era exatamente o cenário observado em produção: um disconnect no
            # meio do stream travava _agy_semaphore pra sempre (AGY_MAX_CONCURRENT=1)
            # e toda request seguinte ficava presa em acquire() sem nunca spawnar.
            try:
                if proc is not None:
                    proc.kill()
                    await proc.wait()
            finally:
                _agy_semaphore.release()
                semaphore_released = True
        raise
    finally:
        if read_task is not None and not read_task.done():
            read_task.cancel()


@app.post("/v1/chat/completions", dependencies=[Depends(_require_api_key)])
async def chat_completions(req: ChatRequest):
    rid = uuid.uuid4().hex[:8]
    req_start = time.monotonic()
    logger.info(
        "[%s] entrada model=%s user=%s stream=%s prompt_len=%d",
        rid, req.model, req.user, bool(req.stream),
        len(tool_calling.content_text(req.messages[-1].content)) if req.messages else 0,
    )
    config = MODEL_REGISTRY.get(req.model)
    if not config:
        logger.warning("[%s] modelo '%s' não configurado", rid, req.model)
        raise HTTPException(
            400,
            f"Modelo '{req.model}' não configurado no gateway. "
            f"Disponíveis: {list(MODEL_REGISTRY.keys())}",
        )

    if not req.messages:
        raise HTTPException(400, "messages não pode estar vazio")

    if tool_calling.tools_active(req.tools, req.tool_choice):
        if TOOLS_MODE != "agent":
            return await _tool_chat_completion(req, config["model"], rid, req_start)
        logger.info("[%s] AGY_TOOLS_MODE=agent: ignorando %d tools do cliente", rid, len(req.tools))

    prompt = tool_calling.content_text(req.messages[-1].content)
    conversation_id = _get_user_conversation(req.user) if req.user else None

    if req.stream:
        return StreamingResponse(
            _stream_chat_completion(req, config["model"], prompt, conversation_id, rid),
            media_type="text/event-stream",
        )

    result = await _run_agy(
        prompt,
        real_model=config["model"],
        conversation_id=conversation_id,
        user=req.user,
        model_name=req.model,
        rid=rid,
    )
    logger.info(
        "[%s] saída status=%s elapsed=%.1fs", rid, result["status"], time.monotonic() - req_start,
    )
    return _chat_response_or_pending(req.model, req.user, result)


# Quantas vezes o modo tools nega sozinho um pedido de permissão do agy antes
# de desistir do processo. Em modo tools as ferramentas são do CLIENTE; o agy
# não deve rodar nada próprio.
_TOOL_MODE_MAX_DENIALS = 5


async def _run_tool_turn(prompt: str, real_model: str, rid: str) -> str:
    """Roda um turno stateless do modo tools e devolve o texto do agy."""
    result = await _run_agy(prompt, real_model=real_model, rid=rid, fresh=True)
    denials = 0
    while result["status"] == "permission_required":
        pending = _pending_approvals.pop(result["approval_id"], None)
        if pending is None:
            raise HTTPException(502, "pedido de permissão do agy expirou no modo tools")
        if denials >= _TOOL_MODE_MAX_DENIALS:
            logger.warning(
                "[%s] pid=%s insistiu em tools próprias %d vezes, matando", rid, pending.proc.pid, denials,
            )
            try:
                pending.proc.kill()
                await pending.proc.wait()
            finally:
                _agy_semaphore.release()
            raise HTTPException(502, "agy insistiu em usar ferramentas próprias no modo tools")
        denials += 1
        logger.info("[%s] modo tools: negando tool própria do agy: %r", rid, result["command"])
        pending.decision = False
        pending.decision_event.set()
        result = await _resume_sync(pending, False, rid)
    return result["output"]


def _tool_turn_prompt(req: ChatRequest) -> str:
    messages = [m.model_dump() for m in req.messages]
    try:
        return tool_calling.render_tool_prompt(messages, req.tools, req.tool_choice)
    except tool_calling.PromptTooLarge as exc:
        raise HTTPException(413, str(exc)) from exc


async def _tool_chat_completion(req: ChatRequest, real_model: str, rid: str, req_start: float):
    prompt = _tool_turn_prompt(req)
    logger.info("[%s] modo tools: %d tools, %d mensagens, prompt=%d bytes",
                rid, len(req.tools), len(req.messages), len(prompt.encode()))
    if req.stream:
        return StreamingResponse(_stream_tool_completion(req, real_model, prompt, rid),
                                 media_type="text/event-stream")
    output = await _run_tool_turn(prompt, real_model, rid)
    content, calls = tool_calling.parse_tool_calls(output, req.tools)
    logger.info("[%s] saída modo tools tool_calls=%d elapsed=%.1fs",
                rid, len(calls), time.monotonic() - req_start)
    message = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": req.model,
        "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if calls else "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


async def _stream_tool_completion(req: ChatRequest, real_model: str, prompt: str, rid: str):
    """SSE do modo tools: bufferiza a saída (só dá pra saber se é chamada no fim)
    e manda keepalive enquanto o agy roda, pro cliente não estourar timeout."""
    completion_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    created = int(time.time())

    def _sse(delta: dict, finish_reason: str | None = None) -> str:
        payload = {
            "id": completion_id, "object": "chat.completion.chunk", "created": created, "model": req.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    yield _sse({"role": "assistant"})
    # A task é dona do processo/semáforo (_run_agy limpa tudo em cancelamento).
    task = asyncio.create_task(_run_tool_turn(prompt, real_model, rid))
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=_KEEPALIVE_SECONDS)
            if done:
                break
            yield ": keepalive\n\n"
        try:
            output = task.result()
        except HTTPException as exc:
            yield _sse({"content": f"[erro] {exc.detail}"}, finish_reason="stop")
            yield "data: [DONE]\n\n"
            return
        content, calls = tool_calling.parse_tool_calls(output, req.tools)
        if content:
            yield _sse({"content": content})
        for delta in tool_calling.stream_tool_call_deltas(calls):
            yield _sse(delta)
        yield _sse({}, finish_reason="tool_calls" if calls else "stop")
        yield "data: [DONE]\n\n"
    except BaseException:
        # cliente desconectou (GeneratorExit/CancelledError): cancela a task,
        # que mata o agy e libera o semáforo nos próprios handlers de _run_agy.
        if not task.done():
            task.cancel()
            try:
                await task
            except BaseException:
                pass
        raise


class ApprovalRequest(BaseModel):
    approved: bool


def _chat_response_or_pending(model: str, user: str | None, result: dict):
    if result["status"] == "permission_required":
        return JSONResponse(status_code=202, content={
            "status": "permission_required",
            "approval_id": result["approval_id"],
            "command": result["command"],
            "hint": (
                f"POST /v1/approvals/{result['approval_id']} "
                'com {"approved": true|false} pra continuar'
            ),
        })

    if user and result["new_conversation_id"]:
        _set_user_conversation(user, result["new_conversation_id"])

    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": result["output"]},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


@app.post("/v1/approvals/{approval_id}", dependencies=[Depends(_require_api_key)])
async def approve(approval_id: str, body: ApprovalRequest):
    rid = uuid.uuid4().hex[:8]
    logger.info("[%s] POST /v1/approvals/%s approved=%s", rid, approval_id, body.approved)
    pending = _pending_approvals.pop(approval_id, None)
    if pending is None:
        logger.warning("[%s] approval_id=%s não encontrado, já respondido ou expirado", rid, approval_id)
        raise HTTPException(404, "approval_id não encontrado, já respondido ou expirado")

    pending.decision = body.approved
    pending.decision_event.set()

    if pending.mode == "stream":
        return {
            "status": "ok",
            "note": "resposta registrada — acompanhe o stream original de /v1/chat/completions",
        }

    result = await _resume_sync(pending, body.approved, rid)
    return _chat_response_or_pending(pending.model_name, pending.user, result)


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "version": __version__,
        "models_loaded": len(MODEL_REGISTRY),
        "models_source": MODELS_SOURCE,
        "subscription": SUBSCRIPTION,
        "tools_mode": TOOLS_MODE,
        "model_prefix": MODEL_PREFIX,
    }
