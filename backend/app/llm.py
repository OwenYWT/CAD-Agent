import asyncio
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
import random
import ssl
import time
from typing import Any

import httpx
from openai import APIConnectionError, AsyncOpenAI, DefaultAsyncHttpxClient, OpenAIError, RateLimitError
from openai.types.chat import ChatCompletion

from app.config import Settings, settings
from app.contracts.provider_budget import (
    ProviderBudgetError, ProviderPaused, UNSENT_CONNECTION_FAILURES, provider_budget_context,
)
from app.model_job_context import model_job_context

logger = logging.getLogger(__name__)


class ProviderIdleTimeout(OpenAIError):
    """A durable provider call stopped making progress after dispatch."""


class ProviderStreamInterrupted(OpenAIError):
    """A dispatched request lost its response before completion."""


@dataclass
class _TransportTrace:
    phase: str = 'unobserved'
    failure_phase: str | None = None
    request_headers_started: bool = False

    async def record(self, event, info):
        self.phase = event
        if event in {'http11.send_request_headers.started', 'http2.send_request_headers.started'}:
            # Latch across redirects and connection-pool retries: a later TLS
            # failure cannot prove an earlier HTTP request was never sent.
            self.request_headers_started = True
        if event in {'connection.connect_tcp.started', 'connection.start_tls.started'}:
            self.failure_phase = None
        if event.endswith('.failed') and info.get('exception') is not None:
            self.failure_phase = event

    def evidence(self):
        return {'phase': self.phase, 'failure_phase': self.failure_phase,
                'request_headers_started': self.request_headers_started}


_transport_trace: ContextVar[_TransportTrace | None] = ContextVar('provider_transport_trace', default=None)


async def _observe_provider_request(request):
    trace = _transport_trace.get()
    if trace is not None:
        request.extensions['trace'] = trace.record


def _provider_failure(exc, *, attempt, trace):
    # Exception text, headers and URLs can contain credentials or model input.
    # Preserve the causal types and OS/TLS reason codes without copying them.
    chain, seen, current = [], set(), exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        item = {'type': type(current).__name__}
        if isinstance(current, OSError) and isinstance(current.errno, int):
            item['errno'] = current.errno
        if isinstance(current, ssl.SSLError) and getattr(current, 'reason', None):
            item['ssl_reason'] = current.reason
        chain.append(item)
        current = current.__cause__ or current.__context__
    return {'attempt': attempt, 'error_code': type(exc).__name__, 'cause_chain': chain,
            'http_status': getattr(exc, 'status_code', None), 'transport': trace.evidence()}


def provider_error_details(exc):
    current, seen = exc, set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        details = getattr(current, 'provider_diagnostics', None)
        if details:
            return details
        current = current.__cause__ or current.__context__
    return None


_QUOTA_MARKERS = (
    "insufficient balance",
    "insufficient_balance",
    "exceeded_current_quota",
    "billing",
    "quota exceeded",
)


_last_chat_completion_provenance: ContextVar[dict[str, Any] | None] = (
    ContextVar("last_chat_completion_provenance", default=None)
)


def reset_chat_completion_provenance() -> None:
    """Clear completion metadata in the current async task context."""
    _last_chat_completion_provenance.set(None)


def get_last_chat_completion_provenance() -> dict[str, Any] | None:
    """Return non-secret metadata for the latest completion in this task."""
    value = _last_chat_completion_provenance.get()
    return dict(value) if value is not None else None


def _request_hash(params: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(params, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, default=str).encode("utf-8")).hexdigest()


def _completion_provenance(
    *,
    params: dict[str, Any],
    response: Any,
    provider: str,
) -> dict[str, Any]:
    choices = list(getattr(response, "choices", ()) or ())
    first = choices[0] if choices else None
    message = getattr(first, "message", None)
    content = str(getattr(message, "content", "") or "")
    tool_calls = getattr(message, "tool_calls", None)
    response_bytes = content.encode("utf-8")
    if tool_calls:
        response_bytes = json.dumps({"content": content, "tool_calls": [
            call.model_dump(mode="json", exclude_none=True) for call in tool_calls
        ]}, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    safe_tool_calls = []
    for call in tool_calls or ():
        function = getattr(call, "function", None)
        name = str(getattr(function, "name", "") or "")
        arguments = str(getattr(function, "arguments", "") or "")
        if name:
            safe_tool_calls.append({
                "name": name,
                "arguments_hash": hashlib.sha256(arguments.encode("utf-8")).hexdigest(),
            })
    usage = getattr(response, "usage", None)
    if usage is None:
        usage_payload: dict[str, Any] = {}
    elif hasattr(usage, "model_dump"):
        usage_payload = usage.model_dump(mode="json", exclude_none=True)
    else:
        usage_payload = {
            key: value
            for key in (
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
            )
            if (value := getattr(usage, key, None)) is not None
        }
    return {
        "provider": provider,
        "request_model": params["model"],
        "model": str(getattr(response, "model", "") or params["model"]),
        "provider_response_id": (
            str(getattr(response, "id", "") or "") or None
        ),
        "request_hash": _request_hash(params),
        "response_hash": hashlib.sha256(response_bytes).hexdigest(),
        "finish_reason": (
            str(getattr(first, "finish_reason", "") or "") or None
        ),
        "usage": usage_payload,
        **({"tool_calls": safe_tool_calls} if safe_tool_calls else {}),
    }


def find_provider_exception(exc: BaseException) -> OpenAIError | None:
    """Return the first OpenAI-compatible provider exception in a wrapped chain."""

    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, OpenAIError):
            return current
        current = current.__cause__ or current.__context__
    return None


def is_provider_quota_error(exc: BaseException) -> bool:
    provider_error = find_provider_exception(exc)
    if getattr(provider_error, "status_code", None) == 402:
        return True
    if not isinstance(provider_error, RateLimitError):
        return False
    body = getattr(provider_error, "body", None)
    text = f"{provider_error} {body}".lower()
    return any(marker in text for marker in _QUOTA_MARKERS)


def is_nonretryable_provider_error(exc: BaseException) -> bool:
    """Identify provider failures that another identical request cannot repair."""

    provider_error = find_provider_exception(exc)
    if provider_error is None:
        return False
    if isinstance(provider_error, (ProviderIdleTimeout, ProviderStreamInterrupted)) or is_provider_quota_error(provider_error):
        return True
    status_code = getattr(provider_error, "status_code", None)
    return status_code in {400, 401, 403, 404, 422}


def build_chat_params(
    *,
    model: str,
    messages: list[dict[str, Any]],
    max_tokens: int | None = None,
    temperature: float | None = None,
    llm_settings: Settings = settings,
    **extra: Any,
) -> dict[str, Any]:
    params: dict[str, Any] = {"model": model, "messages": messages}
    params.update(extra)
    # Output length is provider-owned. Ignore legacy callers and all aliases.
    for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
        params.pop(key, None)
    if isinstance(params.get("extra_body"), dict):
        params["extra_body"] = {key: value for key, value in params["extra_body"].items()
                                if key not in {"max_tokens", "max_completion_tokens", "max_output_tokens"}}

    if model != llm_settings.llm_model or "model" in (params.get("extra_body") or {}):
        raise ValueError("All CAD calls must use deepseek-flash")
    # Flash uses thinking mode by default. Sampling temperature is not supported.
    if llm_settings.llm_reasoning_effort:
        params.setdefault("reasoning_effort", llm_settings.llm_reasoning_effort)
    return params


from app.contracts.usage import UsageSink


class ProviderBalance:
    """One bounded, lazy balance probe per worker per minute. Never log account amounts."""

    def __init__(self, client: httpx.AsyncClient, configuration: Settings):
        self.client = client
        self.settings = configuration
        self._lock = asyncio.Lock()
        self._next_probe = 0.0
        self._available = None
        self._version = 0

    def exhausted(self):
        self._version += 1
        self._available = False
        self._next_probe = time.monotonic() + 60

    async def available(self) -> bool | None:
        async with self._lock:
            if time.monotonic() < self._next_probe:
                return self._available
            version = self._version
            available = None
            try:
                async with asyncio.timeout(5):
                    response = await self.client.get("https://api.deepseek.com/user/balance",
                        headers={"Authorization": f"Bearer {self.settings.llm_api_key}"},
                        timeout=5, follow_redirects=False)
                response.raise_for_status()
                body = response.json()
                if isinstance(body, dict) and type(body.get("is_available")) is bool:
                    available = body["is_available"]
                    if not available:
                        logger.warning("provider_balance_exhausted")
                    elif any(isinstance(row, dict) and row.get("currency") == "CNY"
                             and Decimal(str(row["total_balance"])) <= Decimal(str(self.settings.provider_balance_warning_cny))
                             for row in body.get("balance_infos", [])):
                        logger.warning("provider_balance_low currency=CNY")
            except (TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError, InvalidOperation):
                pass
            # A concurrent 402 supersedes an older successful probe.
            if version == self._version:
                if available is None:
                    logger.warning("provider_balance_unavailable")
                # After a rejection, a failed probe cannot authorize a new POST.
                if available is not None or self._available is not False:
                    self._available = available
                self._next_probe = time.monotonic() + 60
            return self._available


class ChatCompletionAdapter:
    def __init__(self, raw_completions: Any, llm_settings: Settings, *, sink: UsageSink):
        self._usage = sink
        self.balance: ProviderBalance | None = None
        self._raw_completions = raw_completions
        self._settings = llm_settings

    async def _provider_response(self, params: dict[str, Any]) -> ChatCompletion:
        idle_s = self._settings.worker_provider_idle_timeout_s
        deadline = asyncio.timeout(idle_s if model_job_context.get() is not None else None)

        def record_progress() -> None:
            if deadline.when() is not None:
                deadline.reschedule(asyncio.get_running_loop().time() + idle_s)

        try:
            async with deadline:
                response = await self._raw_completions.create(**params)
                if params.get("stream"):
                    try:
                        return await _complete_stream(response, record_progress)
                    except (httpx.RemoteProtocolError, httpx.ReadError, httpx.ReadTimeout) as exc:
                        raise ProviderStreamInterrupted(
                            "模型服务的响应中途断开，本次未收到完整结果。请求已发出，未自动重发。"
                        ) from exc
                return response
        except APIConnectionError as exc:
            # The SDK also wraps disconnects while waiting for response headers.
            # Once sending started, a second POST could duplicate a billed call.
            trace = _transport_trace.get()
            if trace and trace.request_headers_started:
                raise ProviderStreamInterrupted("模型请求已开始发送，连接在收到结果前断开，未自动重发。") from exc
            raise
        except TimeoutError as exc:
            if not deadline.expired():
                raise
            raise ProviderIdleTimeout(f"模型服务连续 {idle_s:g} 秒未返回有效响应，本次调用已终止。") from exc

    async def create(self, **kwargs: Any):
        max_tokens = kwargs.pop("max_tokens", None)
        temperature = kwargs.pop("temperature", None)
        params = build_chat_params(
            model=kwargs.pop("model"),
            messages=kwargs.pop("messages"),
            max_tokens=max_tokens,
            temperature=temperature,
            llm_settings=self._settings,
            **kwargs,
        )
        # Explicit None disables SDK/HTTP timeouts, including caller overrides.
        # Omitting this option would inherit the SDK or client default instead.
        params["timeout"] = None
        if params.get("stream"):
            params["stream_options"] = {**params.get("stream_options", {}), "include_usage": True}
        budget = provider_budget_context.get()
        logical_call = None
        if budget is not None:
            params = await budget.prepare_request(params, provider=self._settings.normalized_llm_provider)
            logical_call = budget.logical_call_id()
        request_hash = _request_hash(params)
        reset_chat_completion_provenance()
        context = model_job_context.get()
        recover = bool(context and context.recover_provider and budget is not None)
        pause = (context.prior_pause or {}) if recover else {}
        waiting = pause.get("code") == "provider_balance_wait"
        # Reconstruct earlier messages exclusively from the persisted receipts.
        # Wait for a positive balance observation before retrying a rejected request.
        if pause.get("logical_call_id") == logical_call and logical_call is not None and pause["request_digest"] != request_hash:
            raise ProviderBudgetError("provider_budget_identity_conflict", "Paused request changed during recovery")
        if recover and (not pause or pause["logical_call_id"] == logical_call):
            available = await self.balance.available() if self.balance else None
            if available is False or (waiting and available is None):
                raise ProviderPaused("provider_balance_wait", logical_call, request_hash)
        failures = []
        for attempt in range(self._settings.llm_max_retries + 1):
            reservation = None
            if budget is not None:
                try:
                    reservation = await budget.reserve_attempt(logical_call_id=logical_call, attempt=attempt + 1,
                        request_digest=request_hash, provider=self._settings.normalized_llm_provider, model=params['model'])
                except ProviderBudgetError as exc:
                    if not failures:
                        raise
                    cause = ' → '.join(item['type'] for item in failures[-1]['cause_chain'])
                    raise ProviderBudgetError(exc.code,
                        f'模型请求失败（{cause}）；重试未能开始：{exc}',
                        details={'provider_attempts': failures,
                                 'retry_blocked': {'code': exc.code}}) from exc
                cached = await budget.claim_dispatch(reservation)
                if cached is not None:
                    response = ChatCompletion.model_validate(cached)
                    _last_chat_completion_provenance.set(_completion_provenance(params=params, response=response,
                        provider=self._settings.normalized_llm_provider))
                    return response
            handle = await self._usage.start_call(provider=self._settings.normalized_llm_provider,
                                      model=params["model"], request_hash=request_hash, attempt=attempt + 1)
            started = time.perf_counter()
            provenance = None
            error = None
            trace = _TransportTrace()
            trace_token = _transport_trace.set(trace)
            try:
                response = await self._provider_response(params)
                _last_chat_completion_provenance.set(
                    _completion_provenance(
                        params=params,
                        response=response,
                        provider=self._settings.normalized_llm_provider,
                    )
                )
                provenance = get_last_chat_completion_provenance()
                if budget is not None:
                    recorded_response = response.model_dump(mode='json')
                    # A usable response may outlive this worker or its job.
                    # Persist the receipt and retry intent before returning it;
                    # inability to record it must never become job success.
                    await budget.record_receipt(reservation, provenance=provenance, response=recorded_response)
                    try:
                        await budget.settle(reservation, provenance=provenance, response=recorded_response)
                    except Exception:
                        logger.exception('Provider receipt queued for settlement recovery; reservation retained')
                return response
            except OpenAIError as exc:
                error = exc
                if self.balance and getattr(exc, "status_code", None) == 402:
                    self.balance.exhausted()
                    if recover:
                        raise ProviderPaused("provider_balance_wait", logical_call, request_hash, rejected=True) from exc
                if (recover and isinstance(exc, APIConnectionError)
                        and trace.failure_phase not in UNSENT_CONNECTION_FAILURES):
                    # An unobserved transport provides no proof that the POST was unsent.
                    raise
                if (recover and isinstance(exc, APIConnectionError)
                        and attempt == self._settings.llm_max_retries
                        and not pause.get("connection_retried")
                        and trace.failure_phase in UNSENT_CONNECTION_FAILURES
                        and not trace.request_headers_started
                        and all(f["transport"]["failure_phase"] in UNSENT_CONNECTION_FAILURES
                                and not f["transport"]["request_headers_started"] for f in failures)):
                    raise ProviderPaused("provider_connection_wait", logical_call, request_hash) from exc
                if (
                    is_nonretryable_provider_error(exc)
                    or attempt >= self._settings.llm_max_retries
                ):
                    raise
            except BaseException as exc:
                error = exc
                raise
            finally:
                _transport_trace.reset(trace_token)
                if error is not None:
                    diagnostic = _provider_failure(error, attempt=attempt + 1, trace=trace)
                    failures.append(diagnostic)
                    error.provider_diagnostics = {'provider_attempts': list(failures)}
                    logger.warning('Provider attempt failed: %s', json.dumps(diagnostic))
                if budget is not None and error is not None:
                    try:
                        if trace.failure_phase in UNSENT_CONNECTION_FAILURES and not trace.request_headers_started:
                            await budget.release_unsent(reservation, diagnostics=diagnostic)
                        else:
                            await budget.mark_unknown(reservation, reason=type(error).__name__, diagnostics=diagnostic)
                    except Exception:
                        logger.exception('Provider dispatch remains unresolved; reservation retained')
                await self._usage.finish_call(handle, duration_ms=round((time.perf_counter() - started) * 1000),
                                  provenance=provenance, error=error)
            # Only a retryable error reaches here. Space out failed handshakes
            # without extending the retry budget or replaying a sent request.
            if trace.failure_phase in UNSENT_CONNECTION_FAILURES and not trace.request_headers_started:
                await asyncio.sleep(random.uniform(0.5, 1.5) * 2 ** min(attempt, 2))


async def _complete_stream(stream, record_progress: Callable[[], None]) -> ChatCompletion:
    """Accumulate a complete response and report progress on generated output."""
    identity = None
    content, refusal, reasoning = [], [], []
    calls: dict[int, dict[str, Any]] = {}
    finish = None
    usage = None
    try:
        async for chunk in stream:
            if (
                not chunk.id
                and not chunk.model
                and not chunk.created
                and not chunk.choices
            ):
                if chunk.usage is not None:
                    usage = chunk.usage
                continue
            current = (chunk.id, chunk.model, chunk.created)
            if identity is None:
                identity = current
            if not chunk.id or current != identity:
                raise ValueError("model stream mixed completion identities")
            if chunk.usage is not None:
                usage = chunk.usage
            for choice in chunk.choices:
                if choice.index != 0 or choice.delta.function_call:
                    raise ValueError("model stream contains unsupported choices or legacy function calls")
                if finish is not None:
                    raise ValueError("model stream continued after its terminal choice")
                delta = choice.delta.content or ""
                content.append(delta)
                if choice.delta.refusal:
                    refusal.append(choice.delta.refusal)
                # Provider-owned context is round-tripped only to the model.
                # DeepSeek thinking tool conversations require this field on the
                # next assistant message; it is not user-facing task progress.
                reasoning_delta = getattr(choice.delta, "reasoning_content", None)
                made_progress = bool(delta or choice.delta.refusal or reasoning_delta or choice.finish_reason)
                if reasoning_delta is not None:
                    if not isinstance(reasoning_delta, str):
                        raise ValueError("model stream contains invalid reasoning context")
                    reasoning.append(reasoning_delta)
                for part in choice.delta.tool_calls or ():
                    if part.index < 0:
                        raise ValueError("model stream contains a negative tool index")
                    call = calls.setdefault(part.index, {"id": None, "type": None,
                        "function": {"name": "", "arguments": ""}})
                    for key in ("id", "type"):
                        value = getattr(part, key)
                        if value is not None:
                            if call[key] is None:
                                made_progress = True
                            elif call[key] != value:
                                raise ValueError("model stream mixed tool identities")
                            call[key] = value
                    if part.function:
                        for key in ("name", "arguments"):
                            fragment = getattr(part.function, key)
                            if fragment:
                                call["function"][key] += fragment
                                made_progress = True
                finish = choice.finish_reason
                if made_progress:
                    record_progress()
    finally:
        await stream.close()
    if identity is None or finish is None:
        raise ProviderStreamInterrupted("模型响应缺少结束标记，未收到完整结果。请求已发出，未自动重发。")
    ordered_calls = [calls[index] for index in sorted(calls)]
    if finish == "tool_calls" or calls:
        if finish not in {"tool_calls", "length", "content_filter"} or not calls:
            raise ValueError("model stream tool calls disagree with terminal reason")
        if finish == "tool_calls" and (
            sorted(calls) != list(range(len(calls)))
            or len({call["id"] for call in ordered_calls}) != len(calls)
            or any(not call["id"] or call["type"] != "function"
                   or not call["function"]["name"] for call in ordered_calls)
        ):
            raise ValueError("model stream ended with incomplete tool identities")
    # Truncated calls are not executable; preserve the reason for caller diagnostics.
    completed_calls = ordered_calls if finish == "tool_calls" else None
    return ChatCompletion(id=identity[0], model=identity[1], created=identity[2], object="chat.completion",
        choices=[{"index": 0, "finish_reason": finish,
                  "message": {"role": "assistant", "content": "".join(content),
                              "tool_calls": completed_calls, "refusal": "".join(refusal) or None,
                              **({"reasoning_content": "".join(reasoning)} if reasoning else {})}}],
        usage=usage)


class ChatAdapter:
    def __init__(self, raw_chat: Any, llm_settings: Settings, *, sink: UsageSink):
        self.completions = ChatCompletionAdapter(raw_chat.completions, llm_settings, sink=sink)


class LLMClientAdapter:
    def __init__(self, raw_client: Any, llm_settings: Settings, *, sink: UsageSink):
        self.raw_client = raw_client
        self._settings = llm_settings
        self.chat = ChatAdapter(raw_client.chat, llm_settings, sink=sink)

    @property
    def max_retries(self) -> int:
        return self._settings.llm_max_retries

    async def check_connection(self) -> dict:
        """Probe transport and authentication without a generation or reservation.

        A catalogue response is not proof of generation permissions or of a
        separately deployed worker's connectivity. Bound only this diagnostic
        GET; generation retains its existing wait policy.
        """
        failures = []
        for attempt in range(self.max_retries + 1):
            trace = _TransportTrace()
            token = _transport_trace.set(trace)
            try:
                models = await self.raw_client.models.list(timeout=10)
                balance = self.chat.completions.balance
                available = await balance.available() if balance else None
                status = ('unavailable' if available is False else
                          'unknown' if balance and available is None else 'ready')
                return {'status': status, 'provider': self._settings.normalized_llm_provider,
                        'model': self._settings.llm_model,
                        'model_listed': any(model.id == self._settings.llm_model for model in models.data),
                        'balance_available': available,
                        'generation_tested': False, 'attempts': attempt + 1,
                        'provider_attempts': failures}
            except OpenAIError as exc:
                failures.append(_provider_failure(exc, attempt=attempt + 1, trace=trace))
                exc.provider_diagnostics = {'provider_attempts': list(failures)}
                if is_nonretryable_provider_error(exc) or attempt >= self.max_retries:
                    raise
            finally:
                _transport_trace.reset(token)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.raw_client, name)


def create_llm_client(llm_settings: Settings = settings, *, sink: UsageSink):
    if not llm_settings.has_llm_credentials:
        raise RuntimeError(llm_settings.llm_credentials_error)

    http_client = DefaultAsyncHttpxClient(timeout=None, event_hooks={'request': [_observe_provider_request]},
        limits=httpx.Limits(max_connections=1000, max_keepalive_connections=100,
                            keepalive_expiry=llm_settings.llm_keepalive_expiry_s))
    raw_client = AsyncOpenAI(
        api_key=llm_settings.llm_api_key,
        base_url=llm_settings.llm_base_url,
        timeout=None,
        # Only the adapter can retry with a corresponding budget reservation.
        max_retries=0,
        http_client=http_client,
    )
    adapter = LLMClientAdapter(raw_client, llm_settings, sink=sink)
    if llm_settings.llm_base_url.rstrip('/') in {'https://api.deepseek.com', 'https://api.deepseek.com/v1'}:
        adapter.chat.completions.balance = ProviderBalance(http_client, llm_settings)
    return adapter
