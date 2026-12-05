# agy-gateway-ng

Gateway HTTP **OpenAI-compatible** (`/v1/chat/completions`, `/v1/models`) que expõe
o [Antigravity CLI](https://github.com/) (`agy`) como se fosse um backend de LLM
qualquer — dá pra apontar qualquer client/SDK que fale API da OpenAI (curl, código,
extensões de editor, etc.) direto pro `agy` rodando localmente.

Projeto irmão: [agy-gateway](https://github.com/antoniocarlos97ss/agy-gateway) —
mesma ideia, só que como bridge de Telegram em vez de API HTTP.

---

## Como funciona

Cada request HTTP dispara um processo `agy --print` (modo sem TUI), captura a saída
e devolve no formato `chat.completion` da OpenAI. Por trás disso:

- **Execuções serializadas** — o `agy` trava um banco local por processo; o gateway
  usa um semáforo (`AGY_MAX_CONCURRENT`, default 1) pra nunca rodar dois ao mesmo
  tempo.
- **Conversa isolada por cliente** — manda o campo `user` (padrão OpenAI) e o
  gateway mantém sua conversa separada das dos outros clientes.
- **Streaming de verdade** — `stream: true` devolve Server-Sent Events incrementais,
  não só o texto todo de uma vez.
- **Aprovação de comandos** — se o `agy` pedir permissão pra rodar algo no meio do
  caminho, o gateway não trava: devolve um `approval_id` e o cliente aprova/nega via
  outro endpoint.
- **Auth opcional** — `AGY_API_KEY` liga checagem de `Authorization: Bearer`.

Detalhes de arquitetura e invariantes internas estão em [`CLAUDE.md`](CLAUDE.md).

---

## Instalação

```bash
git clone git@github.com:ataliba/agy-gateway-ng.git
cd agy-gateway-ng
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
```

Pré-requisito: `agy` (Antigravity CLI) instalado e autenticado na máquina
(`agy` rodado ao menos uma vez pra validar login).

## Configuração (`.env`)

| Var | Default | Uso |
|---|---|---|
| `AGY_BIN` | `agy` | binário/caminho do CLI |
| `AGY_CONTINUE` | `true` | continua a última conversa quando não há `user` no request |
| `MODELS_FILE` | `models.yaml` | registro de aliases de modelo |
| `AGY_TIMEOUT` | `300` | timeout de processo travado e de espera por aprovação |
| `BRAIN_DIR` | `~/.gemini/antigravity-cli/brain` | pasta onde o agy guarda conversas |
| `AGY_MAX_CONCURRENT` | `1` | quantos `agy` podem rodar ao mesmo tempo |
| `AGY_API_KEY` | (vazio) | se setado, exige Bearer token em `/v1/*` |
| `AGY_DISCOVER_MODELS` | `true` | descobre os modelos da conta via `agy models` |
| `AGY_MODELS_REFRESH` | `3600` | segundos entre redescobertas; `0` = só no startup |
| `AGY_SUBSCRIPTION` | (vazio) | plano Google AI da conta: `pro` ou `trial`/`partner` |
| `AGY_TOOLS_MODE` | `mixed` | `client`, `agent` ou `mixed` — ver "Ferramentas: client x agent" |
| `AGY_MODEL_PREFIX` | (vazio = `agy`) | ids em `/v1/models` viram `<prefixo>-<modelo>` |

Modelos expostos ficam em `models.yaml`, mapeando um alias (`agy-gemini-4-hydrogen-high`)
pro nome real que o `--model` do `agy` espera.

### Catálogo de modelos e plano da conta

O que o agy aceita depende do plano Google AI da conta: no Pro pago direto há
mais modelos; no Pro via parceiro/bundle/trial, só alguns (hoje os
`gemini-4-hydrogen-*`). O catálogo muda do lado do servidor, sem aviso.

- Com `AGY_DISCOVER_MODELS=true` o gateway roda `agy models` em background no
  startup e a cada `AGY_MODELS_REFRESH` segundos. `/v1/models` passa a listar só
  os aliases do `models.yaml` cujo modelo a conta aceita, mais `agy-<id>` pra
  modelo novo sem alias. Request com modelo fora da lista volta 400 na hora.
- Até a 1ª descoberta, ou se ela falhar (agy sem login, timeout), vale o
  `models.yaml`; depois de uma descoberta ok, uma falha mantém a última lista.
  Se o agy estiver ocupado com um request, a rodada é pulada.
- `AGY_SUBSCRIPTION` filtra as entradas do `models.yaml` marcadas com `tiers`
  (ver o cabeçalho do arquivo). Com `pro`, se a conta não listar nenhum modelo
  marcado só como `pro`, o log avisa de possível *entitlement desync* (conta que
  migrou de trial/parceiro e o backend ainda vê no plano antigo): refazer
  `agy login` costuma resolver.
- `/health` mostra `models_source` (`file` ou `agy`) e `subscription`.

### Ferramentas: client x agent

Quem executa as ferramentas — o cliente (ex.: Odysseus) ou o próprio agy — é
escolhido por instância com `AGY_TOOLS_MODE`:

| Modo | Request com `tools` | Request sem `tools` |
|---|---|---|
| `client` | agy devolve `tool_calls` pro cliente; ferramentas do agy bloqueadas | chat puro, ferramentas do agy bloqueadas |
| `agent` | `tools` ignoradas; agy resolve com as ferramentas dele e devolve texto | agy com as ferramentas dele |
| `mixed` (default) | como `client` | como `agent` |

"Bloqueadas" = o agy roda com `--settings` que nega `command(*)`, `read_file(*)`,
`write_file(*)` e `mcp(*)`. O `deny` vence o `allow` do `settings.json` da conta,
e o `--settings` vale só pra sessão (não altera o arquivo). A busca na web do
modelo (grounding do Google, do lado do servidor) continua funcionando.

No modo agent, o que o agy pode fazer é o `permissions.allow` do
`~/.gemini/antigravity-cli/settings.json` dele: o `agy -p` nunca pergunta, o que
não está liberado é negado. Mantenha esse allow-list enxuto.

Pra ter os dois papéis, suba duas instâncias da mesma imagem — cada uma com o
próprio volume `~/.gemini` (login e allow-list separados) e a própria fila de
`AGY_MAX_CONCURRENT`. Com o `docker-compose.prod.yml`, uma 2ª stack com
`AGY_TOOLS_MODE=agent`, `AGY_CONTAINER_NAME=agy-agent`, `AGY_PORT=8002` e
`AGY_MODEL_PREFIX=agy-agent`, e `agy login` dentro dela. O prefixo faz os modelos
da 2ª instância aparecerem como `agy-agent-gemini-4-hydrogen-high` etc., sem
colidir com os `agy-*` da 1ª no cliente. As duas gastam a cota da mesma conta.

## Rodando

```bash
.venv/bin/uvicorn main:app --reload --port 8000
```

Ou em produção via systemd (unit já pronta em `agy-gateway.service`):

```bash
mkdir -p ~/.config/systemd/user
cp agy-gateway.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agy-gateway
```

### Docker

A imagem já vem com o Antigravity CLI instalado (instalador oficial, dentro do
`Dockerfile`). Login e conversas ficam num volume próprio (`gemini_data`),
isolado do host — sobrevive a restart/rebuild, só some com
`docker compose down -v`.

```bash
cp .env.example .env
docker compose up -d --build
```

Pra usar a imagem já publicada no Docker Hub (`cybernetus/agy-gateway-ng`), sem
build local:

```bash
cp .env.example .env
docker compose -f docker-compose.prod.yml up -d
```

`docker-compose.prod.yml` não usa `env_file` — as vars vêm de `${VAR}` com
default embutido. É de propósito: deploy via **Portainer com agent** não envia
o `.env` junto do stack, só o YAML, então `env_file: .env` falha calado. No
Portainer, preencha as vars em "Environment variables" na tela do stack; via
`docker compose` na CLI, exporte-as no shell ou use `--env-file .env`.

Na primeira vez, entre no container e faça o login do Google (o `agy` mostra uma
URL pra abrir num navegador):

```bash
docker compose exec agy-gateway agy
```

Depois disso o gateway já usa essa sessão autenticada normalmente — não precisa
logar de novo a não ser que o volume `gemini_data` seja apagado.

`BRAIN_DIR` do `.env` é sobrescrito pelo compose pro caminho de dentro do
container (`/root/.gemini/antigravity-cli/brain`) — não precisa mexer nessa
variável pra rodar via Docker.

### LXC no Proxmox VE

Instalador standalone (não depende do framework community-scripts) que cria um
LXC Debian 13 e instala tudo nativo (venv + systemd, sem Docker, em
`/opt/api-gateway-ng`). Roda no shell do **host** Proxmox:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/ataliba/agy-gateway-ng/main/ct/agy-gateway-ng.sh)"
```

Customiza via env var antes do comando — mesma convenção do
community-scripts/ProxmoxVE (`var_cpu`, `var_ram`, `var_disk`, `var_version`,
`var_unprivileged`), mais `CTID`, `HOSTNAME`, `STORAGE`, `NET_CONFIG`,
`GATEWAY_PORT` (ver cabeçalho de `ct/agy-gateway-ng.sh`):

```bash
var_cpu=2 var_ram=1024 var_version=13 bash -c "$(curl -fsSL https://raw.githubusercontent.com/ataliba/agy-gateway-ng/main/ct/agy-gateway-ng.sh)"
```

No fim, falta só logar o `agy` dentro do container:

```bash
pct exec <CTID> -- agy
```

## Testando

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

---

## Uso

### Listar modelos

```bash
curl http://127.0.0.1:8000/v1/models
```

### Chat simples

```bash
curl -X POST http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "agy-gemini-4-hydrogen-high",
    "messages": [{"role": "user", "content": "oi"}],
    "user": "ataliba"
  }'
```

`user` é o que faz o gateway lembrar da sua conversa entre chamadas — sem ele, cada
request sem contexto cai no `--continue` (segue a última conversa global do agy).

### Streaming

```bash
curl -N -X POST http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "agy-gemini-4-hydrogen-high",
    "messages": [{"role": "user", "content": "oi"}],
    "stream": true,
    "user": "ataliba"
  }'
```

### Quando o agy pede aprovação

Uma resposta pode vir com `HTTP 202`:

```json
{
  "status": "permission_required",
  "approval_id": "45e08c8581d34915abf6151021c35de4",
  "command": "Run this command? [y/N]"
}
```

Aprovar ou negar:

```bash
curl -X POST http://127.0.0.1:8000/v1/approvals/45e08c8581d34915abf6151021c35de4 \
  -H "Content-Type: application/json" \
  -d '{"approved": true}'
```

Em modo streaming, o mesmo aviso chega como um chunk SSE extra
(`"permission_required": {...}`) e o stream original continua depois que a
aprovação chegar por essa mesma rota.

### Com ferramentas (tool-calling OpenAI)

Mande `tools` no formato OpenAI. Se o modelo quiser chamar uma função, a resposta
vem com `tool_calls` e `finish_reason: "tool_calls"`; o cliente executa e manda o
resultado como mensagem `role: "tool"` no próximo request (com o histórico
inteiro — o modo tools é stateless, não usa a conversa salva do agy).

```bash
curl -s localhost:8000/v1/chat/completions -H 'Content-Type: application/json' -d '{
  "model": "agy-gemini-4-hydrogen-low",
  "messages": [{"role": "user", "content": "como está o tempo em Recife?"}],
  "tools": [{"type": "function", "function": {
    "name": "get_weather", "description": "Previsão do tempo",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}]
}'
```

No modo tools o agy não usa ferramentas próprias (pedidos de permissão dele são
negados automaticamente) — quem executa é o cliente.

### Com `AGY_API_KEY` configurado

```bash
curl http://127.0.0.1:8000/v1/models -H "Authorization: Bearer <sua-chave>"
```
