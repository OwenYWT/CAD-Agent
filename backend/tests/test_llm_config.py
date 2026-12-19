"""Tests for LLM provider configuration."""

from app.services import llm_usage

from types import SimpleNamespace

import httpx
import pytest
from openai import APIConnectionError, RateLimitError

from app.config import Settings
from app.llm import (
    ChatCompletionAdapter,
    build_chat_params,
    create_llm_client,
    get_last_chat_completion_provenance,
    reset_chat_completion_provenance,
)


def test_deepseek_is_default_provider():
    settings = Settings(_env_file=None, deepseek_api_key="deepseek-key")

    assert settings.normalized_llm_provider == "deepseek"
    assert settings.llm_model == "deepseek-flash"
    assert settings.vision_model == ""
    assert settings.effective_vision_model == settings.llm_model
    assert settings.llm_base_url == "https://api.deepseek.com"
    assert settings.llm_api_key == "deepseek-key"
    assert settings.has_llm_credentials is True


@pytest.mark.parametrize("override", [
    {"llm_provider": "moonshot"}, {"llm_provider": "azure"},
    {"llm_model": "kimi-k2.7-code"}, {"vision_model": "other-vision"},
])
def test_stale_provider_or_model_is_rejected(override):
    with pytest.raises(ValueError):
        Settings(_env_file=None, **override)


def test_credentials_cannot_go_to_an_untrusted_endpoint():
    for endpoint in ("https://example.com", "http://127.0.0.1:1234/v1"):
        with pytest.raises(ValueError, match="LLM_BASE_URL"):
            create_llm_client(Settings(_env_file=None, deepseek_api_key="real-key",
                                       llm_base_url=endpoint), sink=llm_usage)


def test_old_key_is_never_reused(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("MOONSHOT_API_KEY", "old-key")
    assert not Settings(_env_file=None).has_llm_credentials


def test_deepseek_client_uses_async_openai():
    settings = Settings(_env_file=None, deepseek_api_key="deepseek-key")

    client = create_llm_client(settings, sink=llm_usage)

    assert client.raw_client.__class__.__name__ == "AsyncOpenAI"
    assert str(client.raw_client.base_url).startswith("https://api.deepseek.com")
    assert client.raw_client.max_retries == 0


def test_rejects_model_override_on_wire():
    for override in ({"model": "other"}, {"model": "deepseek-flash", "extra_body": {"model": "other"}}):
        with pytest.raises(ValueError, match="deepseek-flash"):
            build_chat_params(messages=[], **override)


def test_flash_reasoning_effort():
    params = build_chat_params(model="deepseek-flash", messages=[],
                               llm_settings=Settings(llm_reasoning_effort="high"))
    assert params["reasoning_effort"] == "high"


@pytest.mark.asyncio
async def test_flash_402_stops_immediately_and_is_reported_as_quota():
    from openai import APIStatusError
    from app.llm import is_provider_quota_error
    from unittest.mock import AsyncMock

    raw = AsyncMock()
    response = httpx.Response(402, request=httpx.Request("POST", "https://api.deepseek.com/chat/completions"))
    raw.create.side_effect = APIStatusError("Insufficient Balance", response=response, body={})
    adapter = ChatCompletionAdapter(raw, Settings(_env_file=None, llm_max_retries=2), sink=llm_usage)
    with pytest.raises(APIStatusError) as exc:
        await adapter.create(model="deepseek-flash", messages=[])
    assert is_provider_quota_error(exc.value)
    raw.create.assert_awaited_once()


def test_deepseek_drops_temperature_param():
    params = build_chat_params(
        model="deepseek-flash",
        messages=[{"role": "user", "content": "hello"}],
        max_tokens=1234,
        temperature=0.2,
        llm_settings=Settings(_env_file=None, llm_provider="deepseek"),
    )

    assert params["model"] == "deepseek-flash"
    assert "max_completion_tokens" not in params
    assert "max_tokens" not in params
    assert "temperature" not in params


@pytest.mark.asyncio
async def test_chat_adapter_never_retries_quota_failure():
    request = httpx.Request("POST", "https://api.example.test/v1/chat/completions")
    response = httpx.Response(429, request=request)

    class QuotaCompletions:
        calls = 0

        async def create(self, **_kwargs):
            self.calls += 1
            raise RateLimitError(
                "insufficient balance",
                response=response,
                body={"error": {"type": "exceeded_current_quota_error"}},
            )

    raw = QuotaCompletions()
    adapter = ChatCompletionAdapter(
        raw,
        Settings(_env_file=None, llm_max_retries=2),
    sink=llm_usage)

    with pytest.raises(RateLimitError):
        await adapter.create(
            model="deepseek-flash",
            messages=[{"role": "user", "content": "hello"}],
        )
    assert raw.calls == 1


@pytest.mark.asyncio
async def test_chat_adapter_retries_transient_connection_failure_with_bound():
    request = httpx.Request("POST", "https://api.example.test/v1/chat/completions")

    class TransientCompletions:
        calls = 0

        async def create(self, **_kwargs):
            self.calls += 1
            if self.calls < 3:
                raise APIConnectionError(request=request)
            return SimpleNamespace(choices=[])

    raw = TransientCompletions()
    adapter = ChatCompletionAdapter(
        raw,
        Settings(_env_file=None, llm_max_retries=2),
    sink=llm_usage)

    result = await adapter.create(
        model="deepseek-flash",
        messages=[{"role": "user", "content": "hello"}],
    )

    assert result.choices == []
    assert raw.calls == 3


@pytest.mark.asyncio
async def test_chat_adapter_records_non_secret_completion_provenance():
    class RecordedCompletions:
        async def create(self, **_kwargs):
            return SimpleNamespace(
                id="chatcmpl-controlled",
                model="controlled-model-2026-08-12",
                choices=[
                    SimpleNamespace(
                        finish_reason="stop",
                        message=SimpleNamespace(content="result = 42"),
                    )
                ],
                usage=SimpleNamespace(
                    prompt_tokens=7,
                    completion_tokens=3,
                    total_tokens=10,
                ),
            )

    reset_chat_completion_provenance()
    adapter = ChatCompletionAdapter(
        RecordedCompletions(),
        Settings(_env_file=None, llm_provider="deepseek"),
    sink=llm_usage)
    await adapter.create(
        model="deepseek-flash",
        messages=[{"role": "user", "content": "create"}],
    )

    provenance = get_last_chat_completion_provenance()
    assert provenance is not None
    assert provenance["provider"] == "deepseek"
    assert provenance["model"] == "controlled-model-2026-08-12"
    assert provenance["provider_response_id"] == "chatcmpl-controlled"
    assert len(provenance["request_hash"]) == 64
    assert len(provenance["response_hash"]) == 64
    assert provenance["usage"]["total_tokens"] == 10
