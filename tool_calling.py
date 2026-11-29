"""Tool-calling OpenAI emulado em cima do `agy -p`.

O `agy` não tem protocolo de function calling acessível pelo CLI. Quando o
cliente (ex: Odysseus) manda `tools` no /v1/chat/completions, o gateway:

1. Renderiza um prompt *stateless* com instruções + catálogo das funções +
   transcript completo (system/user/assistant/tool). Stateless porque o
   cliente já manda o histórico inteiro, inclusive resultados de tools —
   misturar com a conversa persistida do agy duplicaria/embaralharia contexto.
2. Pede pro modelo responder só com blocos `<tool_call>{json}</tool_call>`
   quando quiser chamar funções.
3. Converte esses blocos em `tool_calls` no formato OpenAI. Quem executa as
   tools é o cliente (no Odysseus: request authority, aprovações etc. valem).

Funções puras, sem I/O — testáveis sem o binário `agy`.
"""
from __future__ import annotations

import json
import re
import uuid
from typing import Any

# Linux limita UM argumento de execve a MAX_ARG_STRLEN = 128 KiB, e o prompt
# vai inteiro em `agy -p <prompt>`. Margem pra não estourar com E2BIG.
MAX_PROMPT_BYTES = 120_000

_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.S)
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$")


class PromptTooLarge(ValueError):
    pass


def content_text(content: Any) -> str:
    """Texto de um `content` OpenAI: str, None ou lista de partes."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                if part.get("type") == "text":
                    parts.append(str(part.get("text", "")))
                elif part.get("type") in {"image_url", "input_image", "image"}:
                    parts.append("[imagem omitida: o gateway não repassa imagens pro agy]")
            elif isinstance(part, str):
                parts.append(part)
        return "\n".join(p for p in parts if p)
    return str(content)


def tools_active(tools: list | None, tool_choice: Any) -> bool:
    return bool(tools) and tool_choice != "none"


def _function(tool: dict) -> dict | None:
    if not isinstance(tool, dict):
        return None
    fn = tool.get("function") if tool.get("type", "function") == "function" else None
    if not isinstance(fn, dict) or not fn.get("name"):
        return None
    return fn


def tool_names(tools: list | None) -> set[str]:
    return {fn["name"] for fn in map(_function, tools or ()) if fn}


def _strip_descriptions(schema: Any) -> Any:
    """Schema compacto: remove descrições aninhadas, mantém tipos/required/enum."""
    if isinstance(schema, dict):
        return {k: _strip_descriptions(v) for k, v in schema.items() if k not in {"description", "examples", "title"}}
    if isinstance(schema, list):
        return [_strip_descriptions(v) for v in schema]
    return schema


def _render_functions(tools: list, compact: bool) -> str:
    lines = []
    for fn in map(_function, tools):
        if not fn:
            continue
        description = str(fn.get("description") or "").strip()
        parameters = fn.get("parameters") or {"type": "object", "properties": {}}
        if compact:
            description = description.split("\n", 1)[0][:200]
            parameters = _strip_descriptions(parameters)
        lines.append(json.dumps({"name": fn["name"], "description": description, "parameters": parameters},
                                ensure_ascii=False, separators=(",", ":")))
    return "\n".join(lines)


def _tool_choice_rule(tool_choice: Any) -> str:
    if tool_choice == "required":
        return "You MUST call at least one function in this reply."
    if isinstance(tool_choice, dict):
        name = (tool_choice.get("function") or {}).get("name")
        if name:
            return f"You MUST call the function `{name}` in this reply."
    return "Call functions only when they are needed to answer; otherwise reply in plain text."


def _render_call(call: dict) -> str:
    fn = call.get("function") or {}
    arguments = fn.get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments) if arguments.strip() else {}
        except ValueError:
            pass
    return "<tool_call>" + json.dumps({"name": fn.get("name"), "arguments": arguments if arguments is not None else {}},
                                       ensure_ascii=False) + "</tool_call>"


def _render_transcript(messages: list[dict]) -> str:
    call_names: dict[str, str] = {}
    blocks = []
    for message in messages:
        role = message.get("role")
        text = content_text(message.get("content")).strip()
        if role in {"system", "developer"}:
            blocks.append(f"[system]\n{text}")
        elif role == "user":
            blocks.append(f"[user]\n{text}")
        elif role == "assistant":
            calls = message.get("tool_calls") or []
            for call in calls:
                if isinstance(call, dict) and call.get("id"):
                    call_names[call["id"]] = (call.get("function") or {}).get("name", "")
            body = "\n".join(x for x in [text, *(_render_call(c) for c in calls if isinstance(c, dict))] if x)
            blocks.append(f"[assistant]\n{body}")
        elif role in {"tool", "function"}:
            call_id = message.get("tool_call_id") or ""
            name = message.get("name") or call_names.get(call_id, "")
            label = f"[tool result{': ' + name if name else ''}{' (' + call_id + ')' if call_id else ''}]"
            blocks.append(f"{label}\n{text}")
    return "\n\n".join(blocks)


_INSTRUCTIONS = """You are the language model behind an OpenAI-compatible chat API. The client application executes functions on your behalf.
Do NOT use any built-in tool of your own (shell, files, web, browser, MCP). The ONLY way to act is the functions listed below.

# Functions
<functions>
{functions}
</functions>

# How to call functions
To call one or more functions, reply with ONLY tool-call blocks, one per call, and nothing else:
<tool_call>{{"name": "<function name>", "arguments": {{<arguments as a JSON object>}}}}</tool_call>
Use exact function names and valid JSON matching each function's parameters. Do not invent results: the client runs the calls and sends the results back as [tool result] entries.
When no function is needed, answer directly in plain text with no tool-call block, in the same language as the user.
{choice_rule}

# Conversation
{transcript}

[assistant]
"""


def render_tool_prompt(messages: list[dict], tools: list, tool_choice: Any = None) -> str:
    transcript = _render_transcript(messages)
    for compact in (False, True):
        prompt = _INSTRUCTIONS.format(functions=_render_functions(tools, compact),
                                      choice_rule=_tool_choice_rule(tool_choice), transcript=transcript)
        if len(prompt.encode()) <= MAX_PROMPT_BYTES:
            return prompt
    raise PromptTooLarge(
        f"prompt com tools tem {len(prompt.encode())} bytes, acima do limite de {MAX_PROMPT_BYTES} "
        "de um argumento do agy -p; reduza tools ou histórico enviados")


def _loads_call(raw: str) -> dict | None:
    raw = _FENCE_RE.sub("", raw.strip())
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def parse_tool_calls(output: str, tools: list | None) -> tuple[str | None, list[dict]]:
    """(content, tool_calls OpenAI). Sem chamada válida: (output, [])."""
    allowed = tool_names(tools)
    calls = []
    for match in _TOOL_CALL_RE.finditer(output or ""):
        obj = _loads_call(match.group(1))
        if not obj or obj.get("name") not in allowed:
            continue
        arguments = obj.get("arguments", obj.get("parameters", {}))
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments) if arguments.strip() else {}
            except ValueError:
                continue
        if not isinstance(arguments, dict):
            continue
        calls.append({
            "id": f"call_{uuid.uuid4().hex[:24]}",
            "type": "function",
            "function": {"name": obj["name"], "arguments": json.dumps(arguments, ensure_ascii=False)},
        })
    if not calls:
        return output, []
    content = _TOOL_CALL_RE.sub("", output).strip()
    return content or None, calls


def stream_tool_call_deltas(calls: list[dict]) -> list[dict]:
    """Deltas `tool_calls` de chunk SSE (um por chamada, com index)."""
    return [{"tool_calls": [{"index": i, **call}]} for i, call in enumerate(calls)]
