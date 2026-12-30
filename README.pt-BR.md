# agy-gateway-ng

[English](README.md) | **Português (Brasil)**

Gateway HTTP **compatível com a API da OpenAI** (`/v1/chat/completions`, `/v1/models`)
que expõe o [Antigravity CLI](https://antigravity.google) (`agy`) como se fosse um
backend de LLM qualquer. Qualquer cliente ou SDK que fale a API da OpenAI (curl,
código, extensões de editor, agentes como o Odysseus) pode apontar direto pro `agy`.

Projeto irmão: [agy-gateway](https://github.com/antoniocarlos97ss/agy-gateway), com a
mesma ideia, mas como bridge de Telegram em vez de API HTTP.

---

## Como funciona

Cada request dispara um processo `agy -p` (modo sem TUI), captura a saída e
devolve no formato `chat.completion` da OpenAI. Por trás disso:

- **Execuções serializadas.** O `agy` trava um banco local por processo, então o
  gateway usa um semáforo (`AGY_MAX_CONCURRENT`, default 1) pra nunca rodar dois
  ao mesmo tempo.
- **Conversa isolada por cliente.** Mande o campo `user` (padrão OpenAI) e o
  gateway mantém sua conversa separada da dos outros clientes.
- **Streaming de verdade.** `stream: true` devolve Server-Sent Events
  incrementais, com keepalive enquanto o agy pensa.
- **Tool-calling OpenAI.** Mande `tools` e o modelo devolve `tool_calls` pro
  cliente executar.
- **Ferramentas próprias do agy sob controle.** Por instância, você escolhe se o
  agy é só o modelo (`client`) ou um agente com as ferramentas dele (`agent`).
- **Catálogo de modelos real.** O gateway pergunta ao `agy models` o que a conta
  aceita e anuncia só isso.
- **Auth opcional.** `AGY_API_KEY` liga a checagem de `Authorization: Bearer`.

Detalhes de arquitetura e invariantes internas estão em [`CLAUDE.md`](CLAUDE.md).

### Endpoints

| Método | Rota | Auth | Uso |
|---|---|---|---|
| `GET` | `/v1/models` | sim | modelos disponíveis |
| `POST` | `/v1/chat/completions` | sim | chat, streaming e tool-calling |
| `POST` | `/v1/approvals/{approval_id}` | sim | aprova ou nega um pedido de permissão do agy |
| `GET` | `/health` | não | status, versão e configuração efetiva |

"Auth" só vale com `AGY_API_KEY` definido.

---

## Instalação

```bash
git clone git@github.com:ataliba/agy-gateway-ng.git
cd agy-gateway-ng
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
```

Pré-requisito: `agy` (Antigravity CLI) instalado e autenticado na máquina. Rode
`agy` uma vez pra fazer o login.

## Configuração (`.env`)

| Var | Default | Uso |
|---|---|---|
| `AGY_BIN` | `agy` | binário/caminho do CLI |
| `AGY_CONTINUE` | `true` | continua a última conversa quando não há `user` no request |
| `MODELS_FILE` | `models.yaml` | registro de aliases de modelo |
| `AGY_TIMEOUT` | `300` | timeout de processo travado e de espera por aprovação (segundos) |
| `BRAIN_DIR` | `~/.gemini/antigravity-cli/brain` | pasta onde o agy guarda conversas |
| `AGY_MAX_CONCURRENT` | `1` | quantos `agy` podem rodar ao mesmo tempo |
| `AGY_MAX_USERS` | `1000` | limite do mapa `user` → conversa (LRU) |
| `AGY_API_KEY` | (vazio) | se definido, exige Bearer token em `/v1/*` |
| `AGY_SKIP_PERMISSIONS` | `false` | passa `--dangerously-skip-permissions` fora do modo tools |
| `AGY_LOG_LEVEL` | `INFO` | nível de log |
| `AGY_DISCOVER_MODELS` | `true` | descobre os modelos da conta via `agy models` |
| `AGY_MODELS_REFRESH` | `3600` | segundos entre redescobertas; `0` = só no startup |
| `AGY_SUBSCRIPTION` | (vazio) | plano Google AI da conta: `pro` ou `trial`/`partner` |
| `AGY_TOOLS_MODE` | `mixed` | `client`, `agent` ou `mixed` (ver [Ferramentas](#ferramentas-client-x-agent)) |
| `AGY_MODEL_PREFIX` | (vazio = `agy`) | os ids em `/v1/models` viram `<prefixo>-<modelo>` |

Os modelos expostos ficam em `models.yaml`, mapeando um alias
(`agy-gemini-4-hydrogen-high`) pro nome real que o `--model` do `agy` espera.

### Catálogo de modelos e plano da conta

O que o agy aceita depende do plano Google AI da conta. O Pro pago direto libera
mais modelos. O Pro via parceiro, bundle ou trial libera só alguns (hoje, os
`gemini-4-hydrogen-*` e os `gemini-helium-*`). O catálogo muda do lado do servidor,
sem aviso.

- Com `AGY_DISCOVER_MODELS=true`, o gateway roda `agy models` em background no
  startup e a cada `AGY_MODELS_REFRESH` segundos. O `/v1/models` passa a listar
  só os aliases do `models.yaml` cujo modelo a conta aceita, mais
  `<prefixo>-<id>` pra modelo novo sem alias. Request com modelo fora da lista
  volta 400 na hora.
- Até a primeira descoberta, ou se ela falhar (agy sem login, timeout), vale o
  `models.yaml`. Depois de uma descoberta bem-sucedida, uma falha mantém a última
  lista. Se o agy estiver ocupado com um request, a rodada é pulada.
- `AGY_SUBSCRIPTION` filtra as entradas do `models.yaml` marcadas com `tiers`
  (ver o cabeçalho do arquivo). Com `pro`, se a conta não listar nenhum modelo
  marcado só como `pro`, o log avisa de possível *entitlement desync*: a conta
  migrou de trial/parceiro e o backend ainda a vê no plano antigo. Refazer o
  `agy login` costuma resolver.
- O `/health` mostra `models_source` (`file` ou `agy`) e `subscription`.

### Ferramentas: client x agent

Quem executa as ferramentas, o cliente ou o próprio agy, é escolhido por
instância com `AGY_TOOLS_MODE`:

| Modo | Request com `tools` | Request sem `tools` |
|---|---|---|
| `client` | o agy devolve `tool_calls` pro cliente; ferramentas do agy bloqueadas | chat puro, ferramentas do agy bloqueadas |
| `agent` | `tools` ignoradas; o agy resolve com as ferramentas dele e devolve texto | o agy usa as ferramentas dele |
| `mixed` (default) | como `client` | como `agent` |

"Bloqueadas" quer dizer que o agy roda com um `--settings` que nega `command(*)`,
`read_file(*)`, `write_file(*)` e `mcp(*)`. O `deny` vence o `allow` do
`settings.json` da conta, e o `--settings` vale só pra sessão: o arquivo não é
alterado. A busca na web do modelo (grounding do Google, do lado do servidor)
continua funcionando.

No modo `agent`, o que o agy pode fazer é definido pelo `permissions.allow` do
`~/.gemini/antigravity-cli/settings.json` dele. O `agy -p` nunca pergunta: aprova
o que está no allow-list e nega o resto. Mantenha esse allow-list enxuto e sem
segredos (tokens em regras `command(curl ...)` ficam em texto puro ali).

#### Duas instâncias (client + agent)

Suba duas instâncias da mesma imagem. Cada uma tem o próprio volume `~/.gemini`
(login e allow-list separados) e a própria fila de `AGY_MAX_CONCURRENT`, então
uma tarefa longa no agent não trava o chat do client. Com o
`docker-compose.prod.yml`, a segunda stack recebe:

```
AGY_TOOLS_MODE=agent
AGY_MODEL_PREFIX=agy-agent
AGY_CONTAINER_NAME=agy-agent
AGY_PORT=8002
```

Depois, faça o `agy login` dentro dela. O prefixo faz os modelos da segunda
instância aparecerem como `agy-agent-gemini-4-hydrogen-high` etc., sem colidir
com os `agy-*` da primeira no cliente. As duas gastam a cota da mesma conta Google.

## Rodando

```bash
.venv/bin/uvicorn main:app --reload --port 8000
```

Ou em produção via systemd (a unit já vem pronta em `agy-gateway.service`):

```bash
mkdir -p ~/.config/systemd/user
cp agy-gateway.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agy-gateway
```

### Docker

A imagem já vem com o Antigravity CLI instalado (instalador oficial, no
`Dockerfile`). Login e conversas ficam num volume próprio (`gemini_data`),
isolado do host. Ele sobrevive a restart e rebuild e só some com
`docker compose down -v`.

```bash
cp .env.example .env
docker compose up -d --build
```

Pra usar a imagem publicada no Docker Hub
([`cybernetus/agy-gateway-ng`](https://hub.docker.com/r/cybernetus/agy-gateway-ng)),
sem build local:

```bash
cp .env.example .env
docker compose -f docker-compose.prod.yml up -d
```

O `docker-compose.prod.yml` não usa `env_file`: as variáveis vêm de `${VAR}` com
default embutido. É de propósito. O deploy via **Portainer com agent** não envia
o `.env` junto da stack, só o YAML, então `env_file: .env` falharia sem aviso. No
Portainer, preencha as variáveis em "Environment variables" na tela da stack. Na
CLI, exporte-as no shell ou use `--env-file .env`.

Na primeira vez, entre no container e faça o login do Google. O `agy` mostra uma
URL pra abrir no navegador:

```bash
docker compose exec agy-gateway agy
```

Depois disso o gateway usa essa sessão normalmente. Só é preciso logar de novo se
o volume `gemini_data` for apagado.

O `BRAIN_DIR` é fixado pelo compose no caminho de dentro do container
(`/root/.gemini/antigravity-cli/brain`); não precisa mexer nele pra rodar via Docker.

### LXC no Proxmox VE

Instalador standalone (não depende do framework community-scripts) que cria um
LXC Debian 13 e instala tudo nativo (venv + systemd, sem Docker, em
`/opt/api-gateway-ng`). Rode no shell do **host** Proxmox:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/ataliba/agy-gateway-ng/main/ct/agy-gateway-ng.sh)"
```

Customize por variável de ambiente antes do comando, na mesma convenção do
community-scripts/ProxmoxVE (`var_cpu`, `var_ram`, `var_disk`, `var_version`,
`var_unprivileged`), mais `CTID`, `HOSTNAME`, `STORAGE`, `NET_CONFIG` e
`GATEWAY_PORT` (ver o cabeçalho de `ct/agy-gateway-ng.sh`):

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

### Status

```bash
curl http://127.0.0.1:8000/health
```

```json
{"status": "ok", "version": "0.7.7", "models_loaded": 8, "models_source": "agy",
 "subscription": "trial", "tools_mode": "client", "model_prefix": "agy"}
```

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
    "user": "meu-cliente"
  }'
```

O `user` é o que faz o gateway lembrar da sua conversa entre chamadas. Sem ele, o
request cai no `--continue` e segue a última conversa global do agy.

### Streaming

```bash
curl -N -X POST http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "agy-gemini-4-hydrogen-high",
    "messages": [{"role": "user", "content": "oi"}],
    "stream": true,
    "user": "meu-cliente"
  }'
```

Enquanto o agy não imprime nada, o stream manda um comentário SSE
`: keepalive` a cada 15 s, pra o cliente não estourar o timeout de leitura.

### Com ferramentas (tool-calling OpenAI)

Mande `tools` no formato OpenAI. Se o modelo quiser chamar uma função, a resposta
vem com `tool_calls` e `finish_reason: "tool_calls"`. O cliente executa a função
e manda o resultado como mensagem `role: "tool"` no próximo request, com o
histórico inteiro: o modo tools é stateless e não usa a conversa salva do agy.

```bash
curl -s localhost:8000/v1/chat/completions -H 'Content-Type: application/json' -d '{
  "model": "agy-gemini-4-hydrogen-low",
  "messages": [{"role": "user", "content": "como está o tempo em Recife?"}],
  "tools": [{"type": "function", "function": {
    "name": "get_weather", "description": "Previsão do tempo",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}]
}'
```

Nesse modo as ferramentas próprias do agy ficam bloqueadas (ver
[Ferramentas](#ferramentas-client-x-agent)); quem executa é o cliente. Numa
instância `agent`, as `tools` são ignoradas.

### Quando o agy pede aprovação

Fora do modo tools, se o agy pedir confirmação pra rodar algo, o gateway não
trava: responde `HTTP 202` com um `approval_id`.

```json
{
  "status": "permission_required",
  "approval_id": "45e08c8581d34915abf6151021c35de4",
  "command": "Run this command? [y/N]"
}
```

Pra aprovar ou negar:

```bash
curl -X POST http://127.0.0.1:8000/v1/approvals/45e08c8581d34915abf6151021c35de4 \
  -H "Content-Type: application/json" \
  -d '{"approved": true}'
```

Em streaming, o mesmo aviso chega como um chunk SSE extra
(`"permission_required": {...}`), e o stream continua depois que a aprovação
chega por essa rota.

> Nas versões atuais do agy (1.5.x), o `agy -p` não pergunta: aprova o que está no
> allow-list do `settings.json` e nega o resto. Na prática esse fluxo quase não
> dispara. Quem controla as ferramentas do agy é o allow-list e o `AGY_TOOLS_MODE`.

### Com `AGY_API_KEY` configurado

```bash
curl http://127.0.0.1:8000/v1/models -H "Authorization: Bearer <sua-chave>"
```
