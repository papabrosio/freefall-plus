"""Kilo AI Gateway: OpenAI-compatible provider for Freefall+.

Gateway base URL: https://ai-gateway.kilo.ai/api/v1
Chat completions: POST /chat/completions
Model list: GET /models (public, validates keys without spending)
Auth: Authorization: Bearer <token>. Tokens look like kilo_pat_...
Legacy JWT tokens are rejected with a clear message.

Free models (require token — anonymous calls fail 503/401):
  nvidia/nemotron-3.5-super-vl:free         (default)
  nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free
  openrouter/free
Paid options (need credits):
  google/gemini-2.5-flash
  anthropic/claude-sonnet-4.6

Reasoning models may return content:null if max_tokens is too small —
we use a generous max_tokens and handle null content gracefully.
"""

from __future__ import annotations

import re
from typing import Any, AsyncIterator, Sequence

from ..config import _is_loopback
from ..redact import redact_provider_text
from ._http import sse_json
from .base import Frame, Message, ProviderError, StreamTiming, ToolSpec
from .openai_compatible import OpenAICompatibleProvider

BASE_URL = "https://ai-gateway.kilo.ai/api/v1"
KEY_ENV = "KILO_API_KEY"

# Tokens must start with this prefix; legacy JWTs are rejected.
KILO_PAT_PREFIX = "kilo_pat_"

# Free models that support image input + tool calls.
FREE_MODELS = [
    "nvidia/nemotron-3.5-super-vl:free",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
    "openrouter/free",
]

# Paid models that need credits.
PAID_MODELS = [
    "google/gemini-2.5-flash",
    "anthropic/claude-sonnet-4.6",
]

# Reasoning headroom so reasoning models don't exhaust max_tokens and return
# content:null.
REASONING_HEADROOM = 4096

_JWT_HEADER = re.compile(r"^eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")


def _is_kilo_token(key: str | None) -> bool:
    """True if the key looks like a Kilo PAT (kilo_pat_...)."""
    return bool(key) and key.startswith(KILO_PAT_PREFIX)


def _is_jwt(key: str | None) -> bool:
    """True if the key looks like a legacy JWT."""
    return bool(key) and bool(_JWT_HEADER.match(key))


class KiloProvider(OpenAICompatibleProvider):
    """Kilo AI Gateway provider.

    Model IDs are provider/model-name, e.g. kilo:nvidia/nemotron-3.5-super-vl:free.
    The vendor portion before the slash is routed through Kilo's gateway.
    """

    vendor = "kilo"
    supports_images = True
    supports_audio_in = False

    def __init__(
        self,
        model: str,
        api_key: str | None,
        base_url: str | None = None,
    ):
        super().__init__(
            model,
            api_key,
            base_url or BASE_URL,
            vendor="kilo",
        )
        if _is_jwt(api_key):
            raise ProviderError(
                "Kilo legacy JWT tokens are not accepted. "
                "Create a kilo_pat_ Personal Access Token at "
                "https://app.kilo.ai/profile and set KILO_API_KEY."
            )
        if api_key and not _is_kilo_token(api_key):
            raise ProviderError(
                "Kilo API keys must start with kilo_pat_. "
                "Create one at https://app.kilo.ai/profile and set KILO_API_KEY."
            )

    def headers(self) -> dict[str, str]:
        if not self._key:
            raise ProviderError(
                "no Kilo API key (set KILO_API_KEY or paste it in Settings > Models)"
            )
        if not _is_kilo_token(self._key):
            raise ProviderError(
                "Kilo API keys must start with kilo_pat_. "
                "Create one at https://app.kilo.ai/profile."
            )
        h = super().headers()
        return h

    def payload(
        self,
        messages: list[Message],
        images: Sequence[Frame],
        max_tokens: int,
    ) -> dict:
        p = super().payload(messages, images, max_tokens)
        # Give reasoning models headroom so they don't return content:null.
        if "reasoning" not in p:
            p["max_tokens"] = max_tokens + REASONING_HEADROOM
        return p

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        if not self.base_url:
            raise ProviderError("no base URL for kilo")
        self.timing = StreamTiming()
        calls: dict[int, dict[str, str]] = {}
        async for ev in sse_json(
            f"{self.base_url}/chat/completions",
            headers=self.headers(),
            payload=self.request(messages, images, tools, max_tokens),
            timing=self.timing,
            base_url=self.base_url,
            model_spec=self.name,
        ):
            if "error" in ev:
                err = ev["error"]
                msg = err.get("message", "") if isinstance(err, dict) else str(err)
                raise ProviderError(f"kilo error: {redact_provider_text(msg)[:200]}")
            for choice in ev.get("choices") or []:
                delta = choice.get("delta") or {}
                text = delta.get("content")
                if text:
                    self.timing.mark_token()
                    yield text
                for tc in delta.get("tool_calls") or []:
                    slot = calls.setdefault(
                        int(tc.get("index", len(calls))), {"name": "", "arguments": ""}
                    )
                    fn = tc.get("function") or {}
                    slot["name"] += fn.get("name") or ""
                    slot["arguments"] += fn.get("arguments") or ""
                if choice.get("finish_reason") == "length":
                    self.timing.truncated = True
            usage = ev.get("usage")
            if usage:
                self.timing.input_tokens = usage.get("prompt_tokens")
                self.timing.output_tokens = usage.get("completion_tokens")
        for _, call in sorted(calls.items()):
            if call["name"]:
                self.timing.mark_token()
                yield "\n" + tool_call_line(call["name"], call["arguments"], tools) + "\n"
        self.timing.mark_done()

    def request(
        self,
        messages: list[Message],
        images: Sequence[Frame],
        tools: Sequence[ToolSpec],
        max_tokens: int,
    ) -> dict:
        p = self.payload(messages, images, max_tokens)
        if tools:
            p["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters or {"type": "object", "properties": {}},
                    },
                }
                for t in tools
            ]
            p["tool_choice"] = "auto"
        return p


async def list_models(base_url: str = BASE_URL) -> list[dict[str, Any]]:
    """Fetch the public model list from Kilo's gateway.

    Returns 401 with a bad key — used to validate keys without spending.
    """
    from ._http import client

    resp = await client(base_url).get(f"{base_url}/models")
    resp.raise_for_status()
    return resp.json().get("data", [])


async def validate_key(api_key: str, base_url: str = BASE_URL) -> tuple[bool, str | None]:
    """Validate a Kilo API key against GET /models without spending.

    Returns (is_valid, error_message). Never logs the key.
    """
    import httpx

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as c:
            resp = await c.get(
                f"{base_url}/models",
                headers={"Authorization": f"Bearer {api_key}", "User-Agent": "freefall/0.1"},
            )
            if resp.status_code == 200:
                return True, None
            if resp.status_code == 401:
                return False, "key not accepted by Kilo gateway (401)"
            return False, f"unexpected status {resp.status_code}"
    except httpx.ConnectError:
        return False, "cannot reach Kilo gateway — check your network"
    except httpx.TimeoutException:
        return False, "Kilo gateway timed out"
    except Exception as exc:  # noqa: BLE001
        return False, f"validation error: {type(exc).__name__}"


def is_free_model(model_id: str) -> bool:
    """True if the model is labeled free (:free or /free in the ID)."""
    model_lower = model_id.lower()
    return model_lower.endswith(":free") or "/free" in model_lower


def is_free_vision_tool_model(model_id: str) -> bool:
    """True if the model is a free model that supports image input + tool calls."""
    return is_free_model(model_id) and model_id in FREE_MODELS


def tool_call_line(name: str, arguments: str, tools: Sequence[ToolSpec] = ()) -> str:
    """One command line for a function call."""
    import json

    from ..commands import quote

    def _arg(value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        if isinstance(value, (int, float)):
            return str(value)
        return quote(str(value))

    name = name.strip()
    try:
        args = json.loads(arguments) if arguments.strip() else {}
    except json.JSONDecodeError:
        args = {}
    if not isinstance(args, dict):
        args = {}
    for key in ("line", "command"):
        if isinstance(args.get(key), str) and len(args) == 1:
            return args[key].strip()
    spec = next((t for t in tools if t.name == name), None)
    order = list((spec.parameters.get("properties") or {}) if spec else ())
    order += [k for k in args if k not in order]
    parts = [name] + [_arg(args[k]) for k in order if k in args and args[k] is not None]
    return " ".join(parts)


def create(model: str, config) -> KiloProvider:
    return KiloProvider(
        model,
        config.api_key("kilo"),
        config.base_url("kilo") or BASE_URL,
    )
