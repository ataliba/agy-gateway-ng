# agy-gateway-ng

**English** | [Português (Brasil)](README.pt-BR.md)

An **OpenAI-compatible** HTTP gateway (`/v1/chat/completions`, `/v1/models`) that
exposes the [Antigravity CLI](https://antigravity.google) (`agy`) as if it were any
other LLM backend. Any client or SDK that speaks the OpenAI API (curl, code, editor
extensions, agents such as Odysseus) can point straight at `agy`.

Sister project: [agy-gateway](https://github.com/antoniocarlos97ss/agy-gateway), the
same idea as a Telegram bridge instead of an HTTP API.

---

## How it works

Each request spawns an `agy -p` process (no TUI), captures its output and returns
it as an OpenAI `chat.completion`. Under the hood:

- **Serialized runs.** `agy` locks a local database per process, so the gateway
  uses a semaphore (`AGY_MAX_CONCURRENT`, default 1) to never run two at once.
- **Per-client conversations.** Send the `user` field (OpenAI standard) and the
  gateway keeps your conversation apart from other clients'.
- **Real streaming.** `stream: true` returns incremental Server-Sent Events, with
  keepalives while agy is thinking.
- **OpenAI tool-calling.** Send `tools` and the model returns `tool_calls` for the
  client to run.
- **agy's own tools under control.** Per instance, choose whether agy is just the
  model (`client`) or an agent with its own tools (`agent`).
- **Real model catalog.** The gateway asks `agy models` what the account accepts
  and advertises only that.
- **Optional auth.** `AGY_API_KEY` turns on `Authorization: Bearer` checks.

Architecture details and internal invariants are in [`CLAUDE.md`](CLAUDE.md)
(Portuguese).

### Endpoints

| Method | Route | Auth | Purpose |
|---|---|---|---|
| `GET` | `/v1/models` | yes | available models |
| `POST` | `/v1/chat/completions` | yes | chat, streaming and tool-calling |
| `POST` | `/v1/approvals/{approval_id}` | yes | approve or deny an agy permission request |
| `GET` | `/health` | no | status, version and effective configuration |

"Auth" applies only when `AGY_API_KEY` is set.

---

## Installation

```bash
git clone git@github.com:ataliba/agy-gateway-ng.git
cd agy-gateway-ng
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
```

Prerequisite: `agy` (Antigravity CLI) installed and signed in on the machine. Run
`agy` once to sign in.

## Configuration (`.env`)

| Var | Default | Purpose |
|---|---|---|
| `AGY_BIN` | `agy` | CLI binary/path |
| `AGY_CONTINUE` | `true` | continue the last conversation when the request has no `user` |
| `MODELS_FILE` | `models.yaml` | model alias registry |
| `AGY_TIMEOUT` | `300` | timeout for a stuck process and for approval waits (seconds) |
| `BRAIN_DIR` | `~/.gemini/antigravity-cli/brain` | where agy stores conversations |
| `AGY_MAX_CONCURRENT` | `1` | how many `agy` processes may run at once |
| `AGY_MAX_USERS` | `1000` | size limit of the `user` → conversation map (LRU) |
| `AGY_API_KEY` | (empty) | if set, requires a Bearer token on `/v1/*` |
| `AGY_SKIP_PERMISSIONS` | `false` | pass `--dangerously-skip-permissions` outside tool mode |
| `AGY_LOG_LEVEL` | `INFO` | log level |
| `AGY_DISCOVER_MODELS` | `true` | discover the account's models via `agy models` |
| `AGY_MODELS_REFRESH` | `3600` | seconds between rediscoveries; `0` = startup only |
| `AGY_SUBSCRIPTION` | (empty) | the account's Google AI plan: `pro` or `trial`/`partner` |
| `AGY_TOOLS_MODE` | `mixed` | `client`, `agent` or `mixed` (see [Tools](#tools-client-vs-agent)) |
| `AGY_MODEL_PREFIX` | (empty = `agy`) | ids in `/v1/models` become `<prefix>-<model>` |

Exposed models live in `models.yaml`, mapping an alias
(`agy-gemini-4-hydrogen-high`) to the real name `agy --model` expects.

### Model catalog and account plan

What agy accepts depends on the account's Google AI plan. Pro paid directly
unlocks more models. Pro through a partner, bundle or trial unlocks only some
(currently the `gemini-4-hydrogen-*` and `gemini-helium-*` families). The catalog
changes server-side, without notice.

- With `AGY_DISCOVER_MODELS=true`, the gateway runs `agy models` in the background
  at startup and every `AGY_MODELS_REFRESH` seconds. `/v1/models` then lists only
  the `models.yaml` aliases whose model the account accepts, plus
  `<prefix>-<id>` for new models without an alias. Requests for a model outside
  the list get a 400 right away.
- Until the first discovery, or if it fails (agy not signed in, timeout),
  `models.yaml` applies. After a successful discovery, a failure keeps the last
  list. If agy is busy with a request, that round is skipped.
- `AGY_SUBSCRIPTION` filters `models.yaml` entries tagged with `tiers` (see the
  file header). With `pro`, if the account lists none of the `pro`-only models,
  the log warns about a possible *entitlement desync*: the account moved from a
  trial/partner plan and the backend still sees the old one. Signing in again
  with `agy login` usually fixes it.
- `/health` shows `models_source` (`file` or `agy`) and `subscription`.

### Tools: client vs agent

Who runs the tools, the client or agy itself, is chosen per instance with
`AGY_TOOLS_MODE`:

| Mode | Request with `tools` | Request without `tools` |
|---|---|---|
| `client` | agy returns `tool_calls` to the client; agy's tools blocked | plain chat, agy's tools blocked |
| `agent` | `tools` ignored; agy solves it with its own tools and returns text | agy uses its own tools |
| `mixed` (default) | like `client` | like `agent` |

"Blocked" means agy runs with a `--settings` that denies `command(*)`,
`read_file(*)`, `write_file(*)` and `mcp(*)`. `deny` wins over the account's
`settings.json` `allow`, and `--settings` applies to that session only: the file
is not changed. The model's web search (Google grounding, server-side) keeps
working.

In `agent` mode, what agy may do is defined by `permissions.allow` in its
`~/.gemini/antigravity-cli/settings.json`. `agy -p` never asks: it approves what
is in the allow-list and denies the rest. Keep that allow-list small and free of
secrets (tokens inside `command(curl ...)` rules are stored there in plain text).

#### Two instances (client + agent)

Run two instances of the same image. Each one has its own `~/.gemini` volume
(separate sign-in and allow-list) and its own `AGY_MAX_CONCURRENT` queue, so a
long agent task does not block the client's chat. With `docker-compose.prod.yml`,
the second stack gets:

```
AGY_TOOLS_MODE=agent
AGY_MODEL_PREFIX=agy-agent
AGY_CONTAINER_NAME=agy-agent
AGY_PORT=8002
```

Then run `agy login` inside it. The prefix makes the second instance's models
show up as `agy-agent-gemini-4-hydrogen-high` and so on, without clashing with the
first one's `agy-*` ids in the client. Both use the same Google account's quota.

## Running

```bash
.venv/bin/uvicorn main:app --reload --port 8000
```

Or in production via systemd (the unit ships as `agy-gateway.service`):

```bash
mkdir -p ~/.config/systemd/user
cp agy-gateway.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agy-gateway
```

### Docker

The image ships with the Antigravity CLI installed (official installer, in the
`Dockerfile`). Sign-in and conversations live in their own volume
(`gemini_data`), isolated from the host. It survives restarts and rebuilds and
is removed only by `docker compose down -v`.

```bash
cp .env.example .env
docker compose up -d --build
```

To use the image published on Docker Hub
([`cybernetus/agy-gateway-ng`](https://hub.docker.com/r/cybernetus/agy-gateway-ng)),
without a local build:

```bash
cp .env.example .env
docker compose -f docker-compose.prod.yml up -d
```

`docker-compose.prod.yml` does not use `env_file`: variables come from `${VAR}`
with built-in defaults. This is on purpose. Deploying through **Portainer with an
agent** sends only the YAML, not the `.env`, so `env_file: .env` would fail
silently. In Portainer, fill in the variables under "Environment variables" on the
stack page. On the CLI, export them in the shell or use `--env-file .env`.

The first time, open a shell in the container and sign in to Google. `agy` prints
a URL to open in a browser:

```bash
docker compose exec agy-gateway agy
```

After that the gateway uses this session normally. You only need to sign in again
if the `gemini_data` volume is deleted.

`BRAIN_DIR` is pinned by the compose file to the in-container path
(`/root/.gemini/antigravity-cli/brain`); there is no need to change it for Docker.

### LXC on Proxmox VE

A standalone installer (no dependency on the community-scripts framework) that
creates a Debian 13 LXC and installs everything natively (venv + systemd, no
Docker, in `/opt/api-gateway-ng`). Run it in the Proxmox **host** shell:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/ataliba/agy-gateway-ng/main/ct/agy-gateway-ng.sh)"
```

Customize with environment variables before the command, following the
community-scripts/ProxmoxVE convention (`var_cpu`, `var_ram`, `var_disk`,
`var_version`, `var_unprivileged`), plus `CTID`, `HOSTNAME`, `STORAGE`,
`NET_CONFIG` and `GATEWAY_PORT` (see the header of `ct/agy-gateway-ng.sh`):

```bash
var_cpu=2 var_ram=1024 var_version=13 bash -c "$(curl -fsSL https://raw.githubusercontent.com/ataliba/agy-gateway-ng/main/ct/agy-gateway-ng.sh)"
```

At the end, just sign in to `agy` inside the container:

```bash
pct exec <CTID> -- agy
```

## Testing

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

---

## Usage

### Status

```bash
curl http://127.0.0.1:8000/health
```

```json
{"status": "ok", "version": "0.7.7", "models_loaded": 8, "models_source": "agy",
 "subscription": "trial", "tools_mode": "client", "model_prefix": "agy"}
```

### List models

```bash
curl http://127.0.0.1:8000/v1/models
```

### Simple chat

```bash
curl -X POST http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "agy-gemini-4-hydrogen-high",
    "messages": [{"role": "user", "content": "hi"}],
    "user": "my-client"
  }'
```

`user` is what makes the gateway remember your conversation across calls. Without
it, the request falls back to `--continue` and follows agy's last global
conversation.

### Streaming

```bash
curl -N -X POST http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "agy-gemini-4-hydrogen-high",
    "messages": [{"role": "user", "content": "hi"}],
    "stream": true,
    "user": "my-client"
  }'
```

While agy prints nothing, the stream sends an SSE `: keepalive` comment every
15 s so the client does not hit its read timeout.

### With tools (OpenAI tool-calling)

Send `tools` in OpenAI format. If the model wants to call a function, the
response comes with `tool_calls` and `finish_reason: "tool_calls"`. The client
runs the function and sends the result as a `role: "tool"` message in the next
request, with the full history: tool mode is stateless and does not use agy's
saved conversation.

```bash
curl -s localhost:8000/v1/chat/completions -H 'Content-Type: application/json' -d '{
  "model": "agy-gemini-4-hydrogen-low",
  "messages": [{"role": "user", "content": "what is the weather in Recife?"}],
  "tools": [{"type": "function", "function": {
    "name": "get_weather", "description": "Weather forecast",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}]
}'
```

In this mode agy's own tools are blocked (see [Tools](#tools-client-vs-agent));
the client runs the tools. On an `agent` instance, `tools` are ignored.

### When agy asks for approval

Outside tool mode, if agy asks for confirmation to run something, the gateway
does not hang: it replies `HTTP 202` with an `approval_id`.

```json
{
  "status": "permission_required",
  "approval_id": "45e08c8581d34915abf6151021c35de4",
  "command": "Run this command? [y/N]"
}
```

To approve or deny:

```bash
curl -X POST http://127.0.0.1:8000/v1/approvals/45e08c8581d34915abf6151021c35de4 \
  -H "Content-Type: application/json" \
  -d '{"approved": true}'
```

When streaming, the same notice arrives as an extra SSE chunk
(`"permission_required": {...}`), and the stream resumes once the approval
arrives through that route.

> With current agy versions (1.5.x), `agy -p` does not ask: it approves what is in
> the `settings.json` allow-list and denies the rest. In practice this flow rarely
> fires. agy's tools are controlled by the allow-list and `AGY_TOOLS_MODE`.

### With `AGY_API_KEY` set

```bash
curl http://127.0.0.1:8000/v1/models -H "Authorization: Bearer <your-key>"
```
