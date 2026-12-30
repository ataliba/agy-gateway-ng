# Changelog

Formato baseado em [Keep a Changelog](https://keepachangelog.com/pt-BR/1.0.0/).

## [0.7.7] - 2026-12-30

### Added

- `models.yaml`: aliases `agy-gemini-helium-{xhigh,high,medium,low}`, família nova
  listada pelo `agy models`. Os `agy-gemini-4-hydrogen-*` continuam valendo.
  Testado com agy 1.6.6.

## [0.7.6] - 2026-12-04

### Added

- `AGY_TOOLS_MODE` (`client` | `agent` | `mixed`, default `mixed`): papel da
  instância quanto a ferramentas. `client`: o agy é só o modelo, ferramentas
  locais dele sempre bloqueadas. `agent`: o agy usa as ferramentas dele e as
  `tools` do cliente são ignoradas. `mixed`: comportamento anterior (com `tools`
  = client, sem = agent). `/health` mostra `tools_mode`.
- `AGY_MODEL_PREFIX`: prefixo dos ids em `/v1/models`. Vazio = `agy-<modelo>`
  (como antes); com valor = `<valor>-<modelo>`. Troca o `agy-` dos aliases do
  `models.yaml` e vale pros modelos descobertos. Evita ids iguais quando duas
  instâncias aparecem no mesmo cliente. `/health` mostra `model_prefix`.
- `docker-compose.prod.yml`: `AGY_CONTAINER_NAME` e `AGY_PORT` pra subir uma 2ª
  stack (ex.: uma `client` e uma `agent`), cada uma com volume próprio.

### Fixed

- Modo tools não impedia o agy de usar ferramentas próprias liberadas no
  allow-list do `settings.json` (ex.: MCP do Gmail, `curl`, `python3`): o `agy -p`
  nunca pede permissão — aprova o que está no allow-list e nega o resto calado —
  então a negação pelo pedido de permissão (0.7.3) nunca disparava. Agora o modo
  tools (e todo request em `client`) roda o agy com `--settings` negando
  `command(*)`, `read_file(*)`, `write_file(*)` e `mcp(*)`; o `deny` vence o
  `allow` do arquivo. Testado com agy 1.5.23/1.5.24.

## [0.7.5] - 2026-12-04

### Added

- Descoberta de modelos (`AGY_DISCOVER_MODELS`, default `true`): o gateway roda
  `agy models` em background no startup e a cada `AGY_MODELS_REFRESH` segundos
  (default 3600; `0` = só no startup) e anuncia em `/v1/models` só o que a conta
  aceita — aliases do `models.yaml` cujo modelo existe + `agy-<id>` pra modelo
  novo. Falha na descoberta mantém a lista atual; agy ocupado pula a rodada.
- `AGY_SUBSCRIPTION` (`pro` | `trial`/`partner`): plano Google AI da conta.
  Filtra entradas do `models.yaml` com `tiers: [...]` e, com `pro`, avisa no log
  de possível entitlement desync quando nenhum modelo exclusivo do Pro aparece.
- `/health` mostra `models_source` e `subscription`.

### Changed

- Funções do catálogo de modelos em `model_catalog.py` (Dockerfile copia o
  arquivo).
- Testes desligam `protected-access` do pylint; o workflow de lint volta a passar.

## [0.7.4] - 2026-12-04

### Fixed

- Vazamento do semáforo quando o cliente desconecta no meio de um turno do modo
  tools (stream). O generator cancela a task do agy e o cancelamento do próprio
  request chega de novo enquanto a limpeza de `_run_agy` está em
  `await proc.wait()`; o 2º `CancelledError` pulava o `release()`. Com
  `AGY_MAX_CONCURRENT=1` o gateway parava de spawnar agy: todo request seguinte
  ficava esperando o semáforo até o cliente estourar o timeout (visto em prod a
  partir de 2026-11-30). Kill + release agora passam por `_kill_and_release`,
  com `release()` em `finally` — mesma proteção que `_finalize_sync` já tinha
  desde a 0.6.4 — em `_run_agy`, `_resume_sync` e `_expire_pending`.

### Changed

- `models.yaml` passa a listar só `gemini-4-hydrogen-{xhigh,high,medium,low}`,
  que é o que `agy models` lista hoje para a conta. `gemini-3.8-flash-*`,
  `claude-*-4-6` e `gpt-oss-120b-medium` deixaram de ser aceitos pelo agy
  (`invalid model selection`), mas o gateway seguia anunciando esses aliases em
  `/v1/models`. O catálogo depende do plano da conta Google AI: a do gateway
  passou de Pro via parceiro para trial, que só dá acesso aos hydrogen. Clientes
  que usam `agy-gemini-3.8-flash-*` precisam trocar para `agy-gemini-4-hydrogen-*`.

## [0.7.3] - 2026-11-30

### Fixed

- Modo tools ignorava a proteção contra ferramentas próprias do agy quando
  `AGY_SKIP_PERMISSIONS=true`: o `--dangerously-skip-permissions` ia junto, o agy
  não pedia permissão e rodava as tools dele sem o gateway poder negar. No modo
  tools a flag nunca é passada; fora dele nada muda.

## [0.7.2] - 2026-11-29

### Fixed

- Imagem 0.7.1 saiu com agy 1.1.5 (camada do instalador reaproveitada do cache
  do builder), que não reconhece `gemini-3.8-*`: toda request falhava com
  `invalid model selection`. Dockerfile ganhou `ARG AGY_CACHE_BUST` antes do
  instalador e `build.sh` passa um valor novo a cada build (+ `--pull`), então o
  agy instalado é sempre o mais recente. `build.sh` mostra a versão do agy da imagem.

## [0.7.1] - 2026-11-29

### Fixed

- Streaming sem `tools` ficava mudo até o agy terminar (`agy -p` imprime tudo
  só no fim); clientes com read timeout curto (60s) desconectavam e reenviavam
  o mesmo prompt, e o agy nunca chegava ao fim. Agora o gateway manda
  `: keepalive` (comentário SSE) a cada 15s enquanto o agy não imprime nada.
  `AGY_TIMEOUT` continua valendo, contado desde o último output.
- stderr do agy passa a ser logado quando ele sai com `returncode != 0` no
  streaming (antes só ia pro cliente).

## [0.7.0] - 2026-11-28

### Added

- Tool-calling no formato OpenAI (`tools`, `tool_choice`, `tool_calls`), pra
  clientes como o Odysseus usarem as próprias ferramentas através do agy. Com
  `tools` no request o gateway monta um prompt stateless (instruções + catálogo
  das funções + transcript inteiro, incluindo resultados de tool), roda o agy
  sem `--continue`/`--conversation` e converte blocos `<tool_call>{json}</tool_call>`
  da resposta em `tool_calls` com `finish_reason: "tool_calls"`. Quem executa as
  ferramentas é o cliente. Lógica pura em `tool_calling.py`.
- Modo tools em streaming: saída bufferizada (só no fim dá pra saber se é chamada)
  com keepalive SSE (`: keepalive`) a cada 15s pro cliente não estourar timeout.

### Changed

- Mensagens aceitam `content` nulo ou em lista de partes (texto; imagens viram
  aviso) e os campos `tool_calls`/`tool_call_id`/`name`. Antes esses requests
  davam 422.
- No modo tools, pedidos de permissão do agy pra usar ferramentas *próprias* são
  negados automaticamente (até 5 vezes, depois o processo é morto com 502).
- Prompt do modo tools acima de 120 KB (limite de um argumento do `agy -p`) tem as
  schemas compactadas; se ainda não couber, responde 413.

## [0.6.7] - 2026-11-25

### Added

- `models.yaml`: adicionados `agy-gemini-4-hydrogen-{xhigh,high,medium,low}`
  (novos em `agy models`, CLI 1.5.16).

## [0.6.6] - 2026-10-18

### Changed

- `models.yaml`: removidos `agy-gemini-3.7-flash-*`, `agy-gemini-3.6-flash-*` e
  `agy-gemini-3.1-pro-*` — não aparecem mais em `agy models`, e o agy rejeitava
  `--model` com `model ... is not recognized as a known model`.

## [0.6.5] - 2026-09-22

### Changed

- `models.yaml`: adicionados `agy-gemini-3.7-flash-*` e `agy-gemini-3.8-flash-*`;
  removidos `agy-gemini-3.5-flash-*` (não aparecem mais em `agy models`).

## [0.6.4] - 2026-09-22

### Fixed

- Semáforo `_agy_semaphore` não era liberado quando o client disconnect
  cancelava a task uma segunda vez durante o `await proc.wait()` da limpeza,
  pulando o `release()` logo em seguida. Com `AGY_MAX_CONCURRENT=1` isso
  travava toda request futura sem nunca spawnar o `agy` (visto em produção:
  requests seguidas sem log de "spawnado"). `release()` agora fica dentro de
  `finally` aninhado nos 5 pontos de cleanup (stream e sync), garantindo
  liberação mesmo sob cancelamento repetido.

## [0.6.3] - 2026-09-16

### Added

- Log de debug detalhado pra rastrear casos de gateway travado/mudo sob uso
  prolongado. `AGY_LOG_LEVEL` (env, default `INFO`) controla o nível — `DEBUG`
  loga espera de semáforo e args de cada spawn. Todo request ganha um `rid`
  (id curto) propagado por toda a cadeia (spawn, drain, timeout, aprovação,
  disconnect), permitindo isolar um request específico no log. Cobre: entrada
  e saída de cada request (model/user/stream/prompt_len/elapsed), spawn do
  processo `agy` (pid/model/conversation_id), espera >1s pelo semáforo,
  returncode/output_len/stderr_len na saída, timeout (mata processo órfão),
  exceção/cancelamento no meio do fluxo, pedido de permissão
  (comando/approval_id), expiração de approval sem resposta, e disconnect do
  cliente no meio de um stream.

## [0.6.2] - 2026-09-12

### Fixed

- Vazamento de semáforo/processo quando cliente derrubava a conexão no meio
  duma request (streaming ou aprovação pendente). O Starlette encerra o
  generator jogando `GeneratorExit`/`CancelledError` no ponto do último
  `yield` — nenhum dos dois é subclasse de `Exception`, então escapava dos
  `except Exception` existentes sem matar o processo `agy` nem liberar
  `_agy_semaphore`. Como `AGY_MAX_CONCURRENT` default é `1`, um único
  disconnect nesse ponto travava toda request futura pra sempre (gateway
  "parava de responder" depois de alguns dias de uso). Trocado por
  `except BaseException` nos pontos certos + `finally` em `_finalize_sync`
  (`main.py`: `_run_agy`, `_resume_sync`, `_finalize_sync`,
  `_stream_chat_completion`). Também corrigido: entrada de
  `_pending_approvals` (modo stream) que ficava órfã pra sempre no mesmo
  cenário.
- `_user_conversations` (mapa `user → conversation_id`) crescia sem limite —
  um cliente que manda `user` diferente a cada request (ex: UUID por sessão)
  vazava memória lentamente ao longo de dias. Virou `OrderedDict` com LRU
  limitado por `AGY_MAX_USERS` (default `1000`).

## [0.6.1] - 2026-08-29

### Fixed

- `agy` podia sair com `returncode 0` e stdout vazio (visto sob uso alto,
  provável rate-limit/quota do modelo engolido silenciosamente) e o gateway
  devolvia `200` com `content` vazio sem log nenhum — cliente só via "model
  returned empty response" sem pista da causa. Agora loga o `stderr` do
  processo e retorna `502` (modo sync) ou chunk de erro (streaming) em vez de
  completion vazio mudo (`main.py`: `_finalize_sync`,
  `_stream_chat_completion`). Projeto ganhou logging (`logger`), antes
  inexistente.

## [0.6.0] - 2026-08-13

### Added

- Variável `AGY_SKIP_PERMISSIONS` (default `false`): quando `true`, passa
  `--dangerously-skip-permissions` pro `agy`, pulando o fluxo de aprovação
  inteiro em vez de depender da heurística de detecção de prompt no stdout.

## [0.5.2] - 2026-08-09

### Fixed

- Workflow `Pylint` (`.github/workflows/pylint.yml`) quebrava em todo push:
  não instalava `requirements.txt`/`requirements-dev.txt`, gerando
  `import-error` em `yaml`/`fastapi`/`pydantic`, e travava no exit-code de
  score baixo. Adicionado `.pylintrc` alinhado às convenções do projeto
  (sem docstrings obrigatórias, sem limite artificial de args/atributos num
  arquivo único de propósito) e `main.py` reformatado — nota 10/10, sem
  mudança de comportamento.

## [0.5.1] - 2026-08-09

### Fixed

- Vazamento de `_agy_semaphore` quando uma exceção não-timeout (pipe quebrado
  no stdin, `agy` sumindo do PATH, etc) ocorria durante o processamento de um
  request — o semáforo só era liberado em `except asyncio.TimeoutError`,
  deixando qualquer outra falha travar todo `POST /v1/chat/completions`
  seguinte até o processo do gateway ser reiniciado (`main.py`: `_run_agy`,
  `_resume_sync`, `_stream_chat_completion`).

## [0.5.0] - 2026-07-22

Primeiro release.

### Added

- Gateway HTTP OpenAI-compatible (`main.py`) expondo o CLI `agy` via
  `/v1/chat/completions` e `/v1/models`, com streaming SSE e fluxo de
  aprovação de permissão (`/v1/approvals/{approval_id}`).
- `Dockerfile` e `docker-compose.yml` instalando o `agy` via instalador
  oficial, com volume nomeado `gemini_data` pra persistir login/conversas.
- Instalador de LXC pro Proxmox VE (`ct/agy-gateway-ng.sh`), seguindo a
  convenção `var_cpu`/`var_ram`/`var_disk`/`var_version` do
  community-scripts.
- README com instruções de instalação, configuração e exemplos de uso.
- `version` exposto em `GET /health` e no schema OpenAPI da app.

### Fixed

- Bugs conhecidos do template Debian 13 em LXC no instalador Proxmox.
- Diretório `/opt/api-gateway-ng` e template Debian 13 no instalador LXC.

[0.5.2]: https://github.com/ataliba/agy-gateway-ng/releases/tag/v0.5.2
[0.5.1]: https://github.com/ataliba/agy-gateway-ng/releases/tag/v0.5.1
[0.5.0]: https://github.com/ataliba/agy-gateway-ng/releases/tag/v0.5.0
