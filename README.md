# LiteLLM ↔ Cursor / GitHub Copilot bridge

Use **any** LiteLLM model (Claude Code OAuth, OpenRouter, DeepSeek, …) inside
**Cursor** and **GitHub Copilot Chat** through their "custom OpenAI-compatible
endpoint" feature — with the request-shape fixups those editors need.

```
Cursor / Copilot  ──HTTPS──►  cloudflared tunnel  ──►  sanitizing proxy :4001  ──►  LiteLLM :4000  ──►  provider
```

## Why a proxy is needed

Cursor and Copilot can't reach `localhost` — they route requests through their
own cloud (`Access to private networks is forbidden`), so the endpoint must be
publicly reachable (hence the tunnel). They also send request shapes LiteLLM's
OpenAI parser rejects:

| Editor | Quirk the proxy fixes |
|---|---|
| Cursor | Anthropic-hybrid payload: flat `tools`, top-level `system` array, `tool_use`/`tool_result` content blocks, empty-name tools |
| Copilot | OpenAI-native tool calls whose `tool_calls` / `tool_call_id` must be preserved across turns |
| both | streaming framing (`Connection: close`), Anthropic-only `metadata` |

`tool_sanitizer_proxy.py` rewrites the body into clean OpenAI Chat Completions
before forwarding, and streams the response back.

## Components

| File | Purpose |
|---|---|
| `tool_sanitizer_proxy.py` | request-shape proxy, listens on `127.0.0.1:4001` → LiteLLM `:4000` |
| `bridge_tunnel.sh` | cloudflared **quick** tunnel (random URL) wrapper for `:4001` |
| `systemd/*.service` | run proxy + tunnel as user services (auto-restart, survive reboot) |
| `litellm-models.example.yaml` | model entries to add to your LiteLLM config (keys via env) |
| `claude_code_handler.patch.md` | patch enabling 1M context + thinking tiers on the `auth/` provider |
| `chatLanguageModels.example.json` | GitHub Copilot custom-model config |

## Setup

### 1. Have a LiteLLM proxy on `:4000`
Any LiteLLM instance works (this was built against Decepticon's). Append the
entries from `litellm-models.example.yaml` to your `model_list:` and set the
key env vars (`OPENROUTER_API_KEY`, `DEEPSEEK_API_KEY`). For the `auth/claude-*`
models also apply `claude_code_handler.patch.md`.

### 2. Run the proxy
```bash
cp tool_sanitizer_proxy.py ~/.decepticon/        # or anywhere
python3 ~/.decepticon/tool_sanitizer_proxy.py    # foreground test
```

### 3. Expose it with a tunnel
**Stable URL (recommended)** — needs a Cloudflare account + a domain:
```bash
cloudflared tunnel login                          # authorize your zone
cloudflared tunnel create my-bridge
cloudflared tunnel route dns my-bridge bridge.example.com
# ~/.cloudflared/config.yml:
#   tunnel: <ID>
#   credentials-file: ~/.cloudflared/<ID>.json
#   ingress:
#     - hostname: bridge.example.com
#       service: http://127.0.0.1:4001
#     - service: http_status:404
cloudflared --config ~/.cloudflared/config.yml tunnel run my-bridge
```
**Throwaway URL (no account)** — random `*.trycloudflare.com`, changes on every
restart; written to `~/.decepticon/tunnel_url.txt`:
```bash
./bridge_tunnel.sh
```

### 4. Run as services (optional, durable)
```bash
cp systemd/*.service ~/.config/systemd/user/
# edit cursor-bridge-tunnel.service: set your tunnel name (or use bridge_tunnel.sh)
systemctl --user daemon-reload
systemctl --user enable --now cursor-bridge-proxy cursor-bridge-tunnel
loginctl enable-linger "$USER"     # survive logout/reboot
```

### 5a. Point Cursor at it
Settings → Models → **OpenAI API Key** = your LiteLLM master key →
**Override OpenAI Base URL** = `https://YOUR_TUNNEL_HOST/v1`. Add model names
exactly as they appear in LiteLLM (e.g. `deepseek/deepseek-v4-pro`).

### 5b. Point GitHub Copilot at it
Edit `~/.config/Code/User/chatLanguageModels.json` (see
`chatLanguageModels.example.json`): set `url` to
`https://YOUR_TUNNEL_HOST/v1/chat/completions`, list your model ids, then
**Developer: Reload Window**. Enter the LiteLLM key when prompted for the secret.

## Notes & gotchas

- **Secrets**: never commit keys. They live in env vars / VS Code secret store.
- **`auth/claude-*`** uses a Claude Code subscription token that expires every
  ~8h; if you get `invalid_grant` / rate-limit, restart the LiteLLM container so
  it re-reads the fresh token. OpenRouter/DeepSeek keys don't expire.
- **Reasoning models** (DeepSeek V4, GLM, Kimi) return `content: null` if
  `max_tokens` is too small (reasoning eats it) — keep `maxOutputTokens` ≥ ~2k.
- **Small-context models** (GLM 200K, Kimi 256K) overflow on huge agent
  contexts; `transforms: [middle-out]` compresses, or use a 1M model.
- The tunnel script defaults to cloudflared `--protocol http2` (TCP) which is
  more reliable than QUIC on networks that throttle UDP.

## License

MIT. Provided as-is; you are responsible for your own API usage and costs.
