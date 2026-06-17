# Patch: `claude_code_handler.py` (Claude Code OAuth provider)

These changes apply to the `auth/` Claude-Code-OAuth handler shipped inside
the `decepticon-litellm` container (`/app/claude_code_handler.py`). They add
**1M context**, **extended-thinking tiers**, and fix two provider quirks.

> Apply by editing the file in the container, then `docker restart decepticon-litellm`.
> NOTE: in-container edits are lost if the container is recreated (image
> update / `docker compose up --force-recreate`). Re-apply, or bake into the image.

## 1) Module-level config (near `REQUIRED_BETAS`)
```python
ONEM_MODELS = ("opus-4-6", "opus-4-8")
THINKING_MODELS = ("opus-4-6", "opus-4-8")
THINKING_BUDGET = 24000      # default thinking budget
THINKING_OUT_ROOM = 8000     # output room above the budget
THINKING_TIERS = {"xhigh": 40000, "max": 56000}

def _strip_tier(model: str):
    for tier, budget in THINKING_TIERS.items():
        if model.endswith("-" + tier):
            return model[: -(len(tier) + 1)], budget
    return model, THINKING_BUDGET

def _wants_1m(model: str) -> bool:
    return any(m in (model or "") for m in ONEM_MODELS)

def _wants_thinking(model: str) -> bool:
    return any(m in (model or "") for m in THINKING_MODELS)
```

## 2) 1M-context beta in `_build_headers(access_token, model="")`
```python
betas = list(REQUIRED_BETAS)
if _wants_1m(model):
    betas.append("context-1m-2025-08-07")
headers["anthropic-beta"] = ",".join(betas)
```
…and pass the model at the call site: `_build_headers(access_token, actual_model)`.

## 3) Strip the tier suffix off the real model id
```python
actual_model = model.split("/", 1)[-1] if "/" in model else model
actual_model, thinking_budget = _strip_tier(actual_model)
```

## 4) Don't forward `top_p` to thinking models (opus-4-6/4-8 reject it)
```python
if "top_p" in opts and not _wants_thinking(actual_model):
    request_body["top_p"] = opts["top_p"]
```

## 5) Inject thinking (only when no prior assistant tool_use in history —
Cursor/Copilot can't round-trip thinking-block signatures across tool turns)
```python
if _wants_thinking(actual_model):
    has_prior_tool_use = any(
        isinstance(m, dict) and m.get("role") == "assistant"
        and isinstance(m.get("content"), list)
        and any(isinstance(b, dict) and b.get("type") == "tool_use" for b in m["content"])
        for m in api_messages
    )
    if not has_prior_tool_use:
        request_body.pop("temperature", None)
        request_body.pop("top_p", None)
        tc = request_body.get("tool_choice")
        if isinstance(tc, dict) and tc.get("type") in ("any", "tool"):
            request_body["tool_choice"] = {"type": "auto"}
        request_body["thinking"] = {"type": "enabled", "budget_tokens": thinking_budget}
        need = thinking_budget + THINKING_OUT_ROOM
        if request_body.get("max_tokens", 0) < need:
            request_body["max_tokens"] = need
```

## 6) Never return null content (clients hang on it) — surface refusals
After parsing `content_blocks` / `tool_calls` and computing `response_text`:
```python
if response_text is None and not tool_calls:
    stop = data.get("stop_reason")
    if stop == "refusal":
        response_text = "The model declined this request (safety refusal)."
    elif stop in ("max_tokens", "length"):
        response_text = "Response truncated: reasoning consumed the token limit. Raise max_tokens."
    else:
        response_text = f"Empty response (stop_reason={stop})."
```
