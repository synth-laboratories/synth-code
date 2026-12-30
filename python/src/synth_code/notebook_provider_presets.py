"""The providers that the notebook knows by name, and the ways to speak to one."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

__all__ = ("PROVIDER_PRESETS", "AuthPattern", "WirePattern")


class WirePattern(StrEnum):
    OPENAI_CHAT = "openai_chat"
    OPENAI_RESPONSES = "openai_responses"
    ANTHROPIC_MESSAGES = "anthropic_messages"


class AuthPattern(StrEnum):
    BEARER_API_KEY = "bearer_api_key"
    HEADER_API_KEY = "header_api_key"
    OAUTH_TOKEN_FILE = "oauth_token_file"
    NONE = "none"


PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "morph": {
        "id": "morph",
        "label": "Morph",
        "wire_pattern": WirePattern.OPENAI_CHAT.value,
        "auth_pattern": AuthPattern.BEARER_API_KEY.value,
        "base_url": "https://api.morphllm.com/v1",
        "chat_path": "/chat/completions",
        "models_path": "/models",
        "auth_header": "Authorization",
        "extra_headers": {},
        "models": ["morph-dsv41flash-1214", "morph-dsv41flash-1214-fast"],
        "default_model": "morph-dsv41flash-1214",
        "effort_levels": ["none", "minimal", "low", "medium", "high", "xhigh", "max"],
        "credential_sources": [
            {"kind": "env", "env_var": "MORPH_API_KEY"},
            {"kind": "owner_secret"},
            {"kind": "json_file", "path": "~/.config/morph/config.json", "json_path": "profiles.{activeProfile}.apiKey"},
        ],
    },
    "reflection": {
        "id": "reflection",
        "label": "Reflection AI",
        "wire_pattern": WirePattern.OPENAI_CHAT.value,
        "auth_pattern": AuthPattern.BEARER_API_KEY.value,
        "base_url": "https://api.reflection.ai/openai/v1",
        "chat_path": "/chat/completions",
        "models_path": "/models",
        "auth_header": "Authorization",
        "extra_headers": {},
        "models": ["Beam-501B-A23B"],
        "default_model": "Beam-501B-A23B",
        "effort_levels": ["low", "medium", "high", "xhigh", "max"],
        "credential_sources": [
            {"kind": "env", "env_var": "REFLECTION_API_KEY"},
            {"kind": "owner_secret"},
            {"kind": "dotenv_file", "path": "~/.reflection/.env", "env_var": "REFLECTION_API_KEY"},
        ],
    },
    "reflection_anthropic": {
        "id": "reflection-anthropic",
        "label": "Reflection AI (Anthropic)",
        "wire_pattern": WirePattern.ANTHROPIC_MESSAGES.value,
        "auth_pattern": AuthPattern.HEADER_API_KEY.value,
        "base_url": "https://api.reflection.ai/anthropic",
        "chat_path": "/v1/messages",
        "models_path": "/v1/models",
        "auth_header": "x-api-key",
        "extra_headers": {"anthropic-version": "2023-06-01"},
        "models": ["Beam-501B-A23B"],
        "default_model": "Beam-501B-A23B",
        "effort_levels": ["low", "medium", "high", "xhigh", "max"],
        "credential_sources": [
            {"kind": "env", "env_var": "REFLECTION_API_KEY"},
            {"kind": "owner_secret"},
        ],
    },
    "openrouter": {
        "id": "openrouter",
        "label": "OpenRouter",
        "wire_pattern": WirePattern.OPENAI_CHAT.value,
        "auth_pattern": AuthPattern.BEARER_API_KEY.value,
        "base_url": "https://openrouter.ai/api/v1",
        "chat_path": "/chat/completions",
        "models_path": "/models",
        "auth_header": "Authorization",
        "extra_headers": {},
        "models": [],
        "default_model": None,
        "effort_levels": ["low", "medium", "high"],
        "credential_sources": [
            {"kind": "env", "env_var": "OPENROUTER_API_KEY"},
            {"kind": "owner_secret"},
        ],
    },
    "anthropic": {
        "id": "anthropic",
        "label": "Anthropic",
        "wire_pattern": WirePattern.ANTHROPIC_MESSAGES.value,
        "auth_pattern": AuthPattern.HEADER_API_KEY.value,
        "base_url": "https://api.anthropic.com",
        "chat_path": "/v1/messages",
        "models_path": "/v1/models",
        "auth_header": "x-api-key",
        "extra_headers": {"anthropic-version": "2023-06-01"},
        "models": ["claude-opus-4-6", "claude-sonnet-4-6"],
        "default_model": "claude-sonnet-4-6",
        "effort_levels": ["low", "medium", "high", "max"],
        "credential_sources": [
            {"kind": "env", "env_var": "ANTHROPIC_API_KEY"},
            {"kind": "owner_secret"},
        ],
    },
    "openai": {
        "id": "openai",
        "label": "OpenAI API",
        "wire_pattern": WirePattern.OPENAI_CHAT.value,
        "auth_pattern": AuthPattern.BEARER_API_KEY.value,
        "base_url": "https://api.openai.com/v1",
        "chat_path": "/chat/completions",
        "models_path": "/models",
        "auth_header": "Authorization",
        "extra_headers": {},
        "models": ["gpt-5.4", "gpt-5-mini"],
        "default_model": "gpt-5.4",
        "effort_levels": ["low", "medium", "high", "xhigh"],
        "credential_sources": [
            {"kind": "env", "env_var": "OPENAI_API_KEY"},
            {"kind": "owner_secret"},
        ],
    },
    "generic_openai": {
        "id": "custom-openai",
        "label": "OpenAI-Compatible API",
        "wire_pattern": WirePattern.OPENAI_CHAT.value,
        "auth_pattern": AuthPattern.BEARER_API_KEY.value,
        "base_url": "https://api.example.com/v1",
        "chat_path": "/chat/completions",
        "models_path": "/models",
        "auth_header": "Authorization",
        "extra_headers": {},
        "models": [],
        "default_model": None,
        "effort_levels": ["low", "medium", "high"],
        "credential_sources": [{"kind": "owner_secret"}],
    },
    "generic_subscription": {
        "id": "custom-subscription",
        "label": "OAuth / Token Subscription",
        "wire_pattern": WirePattern.OPENAI_CHAT.value,
        "auth_pattern": AuthPattern.OAUTH_TOKEN_FILE.value,
        "base_url": "https://api.example.com/v1",
        "chat_path": "/chat/completions",
        "models_path": "/models",
        "auth_header": "Authorization",
        "extra_headers": {},
        "models": [],
        "default_model": None,
        "effort_levels": [],
        "credential_sources": [
            {"kind": "json_file", "path": "~/.config/provider/auth.json", "json_path": "access_token", "expires_json_path": "expires_at"}
        ],
    },
}
