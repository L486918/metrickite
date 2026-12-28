"""Pluggable OpenAI-compatible LLM provider factory for MetricKite Studio."""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import getproxies

from dotenv import dotenv_values
from httpx2 import AsyncHTTPTransport
from pydantic_ai.models import create_async_httpx2_client
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.providers.deepseek import DeepSeekProvider
from pydantic_ai.providers.openai import OpenAIProvider


class ConfigurationError(ValueError):
    """Raised when required LLM environment variables or .env entries are missing or invalid."""


def configured_model() -> OpenAIChatModel:
    """Resolve the OpenAI-compatible chat model from workspace ``.env`` (falling back to os.environ)."""
    env_path = Path.cwd() / ".env"
    file_values: dict[str, str | None] = {}
    if env_path.is_file():
        try:
            file_values = dotenv_values(env_path, interpolate=False, encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise ConfigurationError("无法读取启动目录下的 .env，请检查文件权限和 UTF-8 编码。") from exc

    def setting(name: str) -> str:
        # Workspace .env takes precedence over shell env so stale shell exports
        # never mix providers (e.g. shell OPENAI_BASE_URL with .env DeepSeek key).
        file_val = (file_values.get(name) or "").strip()
        if file_val:
            return file_val
        return (os.getenv(name) or "").strip()

    raw_model = setting("METRICKITE_STUDIO_MODEL")
    api_key = setting("OPENAI_API_KEY")
    base_url = setting("OPENAI_BASE_URL").rstrip("/")
    if not api_key or not raw_model:
        raise ConfigurationError(
            "请设置 METRICKITE_STUDIO_MODEL 和 OPENAI_API_KEY（环境变量或启动目录下的 .env），"
            "兼容网关另设 OPENAI_BASE_URL。"
        )

    is_deepseek_prefix = raw_model.startswith("deepseek:")
    model_name = raw_model.removeprefix("openai:").removeprefix("deepseek:")
    scheme = "https"
    hostname: str | None = None
    if base_url:
        endpoint = urlsplit(base_url)
        if (
            endpoint.scheme not in {"http", "https"}
            or not endpoint.hostname
            or endpoint.username is not None
            or endpoint.path.endswith("/chat/completions")
            or endpoint.query
            or endpoint.fragment
        ):
            raise ConfigurationError(
                "OPENAI_BASE_URL 请填写服务根地址（http/https），去掉 /chat/completions 和查询参数。"
            )
        scheme = endpoint.scheme
        hostname = endpoint.hostname

    http_client = None
    if setting("METRICKITE_STUDIO_IPV4") == "1":
        proxies = getproxies()
        if not (proxies.get(scheme) or proxies.get("all")):
            http_client = create_async_httpx2_client(
                transport=AsyncHTTPTransport(local_address="0.0.0.0")
            )

    if hostname == "api.deepseek.com" or (is_deepseek_prefix and not base_url):
        provider = DeepSeekProvider(
            api_key=api_key,
            base_url=base_url or "https://api.deepseek.com",
            http_client=http_client,
        )
        return OpenAIChatModel(
            model_name,
            provider=provider,
            settings={"thinking": False},
            profile=OpenAIModelProfile(openai_chat_thinking_false_body={"thinking": {"type": "disabled"}}),
        )
    provider = OpenAIProvider(api_key=api_key, base_url=base_url or None, http_client=http_client)
    return OpenAIChatModel(model_name, provider=provider)
