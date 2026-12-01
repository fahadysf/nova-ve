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

    def to_public_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["suggested_models"] = list(self.suggested_models)
        data.pop("extra_headers", None)
        return data


PROVIDER_PRESETS: tuple[ProviderPreset, ...] = (
    ProviderPreset(
        id="openrouter",
        label="OpenRouter",
        description="Unified gateway to Claude, GPT, Gemini, and Llama models.",
        base_url="https://openrouter.ai/api/v1",
        default_model="anthropic/claude-sonnet-4",
        suggested_models=(
            "anthropic/claude-sonnet-4",
            "openai/gpt-4.1-mini",
            "google/gemini-2.5-flash",
            "meta-llama/llama-4-maverick",
        ),
        protocol="openai_compat",
        requires_api_key=True,
        api_key_placeholder="sk-or-v1-...",
        extra_headers=(("X-Title", "nova-ve"),),
    ),
    ProviderPreset(
        id="anthropic",
        label="Anthropic (Claude)",
        description="Direct Anthropic Messages API for Claude models.",
        base_url="https://api.anthropic.com/v1",
        default_model="claude-sonnet-4-20250514",
        suggested_models=(
            "claude-sonnet-4-20250514",
            "claude-opus-4-20250514",
            "claude-3-5-haiku-latest",
        ),
        protocol="anthropic",
        requires_api_key=True,
        api_key_placeholder="sk-ant-...",
    ),
    ProviderPreset(
        id="openai",
        label="OpenAI",
        description="Direct OpenAI Chat Completions API.",
        base_url="https://api.openai.com/v1",
        default_model="gpt-4.1-mini",
        suggested_models=(
            "gpt-4.1-mini",
            "gpt-4.1",
            "gpt-4o-mini",
            "gpt-4o",
        ),
        protocol="openai_compat",
        requires_api_key=True,
        api_key_placeholder="sk-...",
    ),
    ProviderPreset(
        id="gemini",
        label="Google Gemini",
        description="Google AI Studio Gemini models via OpenAI-compatible endpoint.",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        default_model="gemini-2.5-flash",
        suggested_models=(
            "gemini-2.5-flash",
            "gemini-2.5-pro",
        ),
        protocol="openai_compat",
        requires_api_key=True,
        api_key_placeholder="AIza...",
    ),
    ProviderPreset(
        id="meta",
        label="Meta (Llama API)",
        description="Meta Llama API via OpenAI-compatible endpoint.",
        base_url="https://api.llama.com/compat/v1",
        default_model="Llama-4-Maverick-17B-128E-Instruct-FP8",
        suggested_models=(
            "Llama-4-Maverick-17B-128E-Instruct-FP8",
            "Llama-4-Scout-17B-16E-Instruct-FP8",
            "Llama-3.3-70B-Instruct",
        ),
        protocol="openai_compat",
        requires_api_key=True,
        api_key_placeholder="LLM|...",
    ),
    ProviderPreset(
        id="ollama",
        label="Ollama (Local)",
        description="Self-hosted local models via Ollama OpenAI-compatible API.",
        base_url="http://127.0.0.1:11434/v1",
        default_model="llama3.2",
        suggested_models=(
            "llama3.2",
            "qwen2.5:14b",
            "mistral",
        ),
        protocol="openai_compat",
        requires_api_key=False,
        api_key_placeholder="(optional)",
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
    for preset in PROVIDER_PRESETS:
        if preset.base_url and url.startswith(preset.base_url.lower().rstrip("/")):
            return preset.id
    return "custom"


def list_presets_public() -> list[dict[str, object]]:
    return [preset.to_public_dict() for preset in PROVIDER_PRESETS]
