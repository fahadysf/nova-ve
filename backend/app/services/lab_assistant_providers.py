# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Readymade AI provider presets for the canvas Lab Assistant (#507).

Each preset provides sensible defaults (base URL, model, API protocol, optional
headers) so an administrator only needs to pick a provider and supply an API
key, while keeping every field customizable.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal

ProviderProtocol = Literal["openai_compat", "anthropic"]
VALID_PROTOCOLS: tuple[str, ...] = ("openai_compat", "anthropic")


@dataclass(frozen=True)
class ProviderPreset:
    id: str
    label: str
    description: str
    base_url: str
    default_model: str
    suggested_models: tuple[str, ...]
    protocol: ProviderProtocol
    requires_api_key: bool
    api_key_placeholder: str
    extra_headers: tuple[tuple[str, str], ...] = ()
    models_with_managed_temperature: tuple[str, ...] = ()
    manages_temperature: bool = False
    alternative_protocols: tuple[ProviderProtocol, ...] = ()
    default_temperature: float | None = None

    @property
    def supported_protocols(self) -> tuple[ProviderProtocol, ...]:
        return (self.protocol, *self.alternative_protocols)

    def to_public_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["suggested_models"] = list(self.suggested_models)
        data["models_with_managed_temperature"] = list(self.models_with_managed_temperature)
        data["supported_protocols"] = list(self.supported_protocols)
        data.pop("alternative_protocols")
        data.pop("extra_headers")
        return data


PROVIDER_PRESETS: tuple[ProviderPreset, ...] = (
    ProviderPreset(
        id="openrouter",
        label="OpenRouter",
        description="Unified gateway to Claude, GPT, Gemini, Kimi, and other models.",
        base_url="https://openrouter.ai/api/v1",
        default_model="anthropic/claude-sonnet-5.5",
        suggested_models=(
            "anthropic/claude-sonnet-5.5",
            "openai/gpt-6.2-sol",
            "google/gemini-4-hydrogen",
            "moonshotai/kimi-k3.1-pro",
        ),
        protocol="openai_compat",
        requires_api_key=True,
        api_key_placeholder="sk-or-v1-...",
        extra_headers=(("X-Title", "nova-ve"),),
        models_with_managed_temperature=("anthropic/claude-sonnet-5.5", "openai/gpt-6.2-sol"),
        alternative_protocols=("anthropic",),
    ),
    ProviderPreset(
        id="anthropic",
        label="Anthropic (Claude)",
        description="Direct Anthropic Messages API for Claude models.",
        base_url="https://api.anthropic.com/v1",
        default_model="claude-sonnet-5-5",
        suggested_models=(
            "claude-sonnet-5-5",
            "claude-opus-5-5",
            "claude-haiku-5-5",
        ),
        protocol="anthropic",
        requires_api_key=True,
        api_key_placeholder="sk-ant-...",
        manages_temperature=True,
    ),
    ProviderPreset(
        id="openai",
        label="OpenAI",
        description="Direct OpenAI Chat Completions API.",
        base_url="https://api.openai.com/v1",
        default_model="gpt-6.2-sol",
        suggested_models=(
            "gpt-6.2-sol",
            "gpt-6.2-astra",
            "gpt-6-luna",
        ),
        protocol="openai_compat",
        requires_api_key=True,
        api_key_placeholder="sk-...",
        models_with_managed_temperature=("gpt-6.2-sol", "gpt-6.2-astra", "gpt-6-luna"),
    ),
    ProviderPreset(
        id="gemini",
        label="Google Gemini",
        description="Google AI Studio Gemini models via OpenAI-compatible endpoint.",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        default_model="gemini-4-hydrogen",
        suggested_models=(
            "gemini-4-hydrogen",
            "gemini-4-neon",
            "gemini-4-carbon",
            "gemini-4-argon",
        ),
        protocol="openai_compat",
        requires_api_key=True,
        api_key_placeholder="AIza...",
    ),
    ProviderPreset(
        id="meta",
        label="Meta (Muse)",
        description="Muse models via the OpenAI-compatible Meta Model API.",
        base_url="https://api.meta.ai/v1",
        default_model="muse-spark-1.3",
        suggested_models=(
            "muse-spark-1.3",
            "muse-ember-1.0",
            "muse-wonder-1.0",
        ),
        protocol="openai_compat",
        requires_api_key=True,
        api_key_placeholder="Meta Model API key",
        alternative_protocols=("anthropic",),
        default_temperature=1.0,
    ),
    ProviderPreset(
        id="ollama",
        label="Ollama (Local)",
        description="Self-hosted local models via Ollama OpenAI-compatible API.",
        base_url="http://127.0.0.1:11434/v1",
        default_model="qwen3.5:9b",
        suggested_models=(
            "qwen3.5:9b",
            "qwen3.6:35b",
            "gemma4:e2b",
        ),
        protocol="openai_compat",
        requires_api_key=False,
        api_key_placeholder="(optional)",
        alternative_protocols=("anthropic",),
    ),
    ProviderPreset(
        id="custom",
        label="Custom Endpoint",
        description="Any OpenAI-compatible or Anthropic-compatible model endpoint.",
        base_url="",
        default_model="",
        suggested_models=(),
        protocol="openai_compat",
        requires_api_key=False,
        api_key_placeholder="sk-...",
    ),
)

PRESETS_BY_ID: dict[str, ProviderPreset] = {preset.id: preset for preset in PROVIDER_PRESETS}


def get_preset(provider_id: str | None) -> ProviderPreset | None:
    if not provider_id:
        return None
    return PRESETS_BY_ID.get(provider_id.strip().lower())


def infer_provider_id(base_url: str | None) -> str:
    """Best-effort preset id from an existing base URL (e.g. env-configured)."""
    url = (base_url or "").strip().lower().rstrip("/")
    if not url:
        return ""
    if url == "https://api.llama.com/compat/v1" or url.startswith("https://api.llama.com/compat/v1/"):
        return "meta"
    for preset in PROVIDER_PRESETS:
        if preset.base_url and url.startswith(preset.base_url.lower().rstrip("/")):
            return preset.id
    return "custom"


def list_presets_public() -> list[dict[str, object]]:
    return [preset.to_public_dict() for preset in PROVIDER_PRESETS]


def preset_for_endpoint(base_url: str) -> ProviderPreset | None:
    """Match a built-in API base or its complete generation URL."""
    base_url = base_url.strip().rstrip("/").lower()
    base_url = base_url.removesuffix("/chat/completions").removesuffix("/messages")
    return next(
        (preset for preset in PROVIDER_PRESETS if preset.base_url and preset.base_url.lower() == base_url),
        None,
    )
