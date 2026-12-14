"""xAI (Grok) API client for the decision layer.

The client is deliberately defensive: a trading bot must never crash because
the LLM endpoint hiccuped.  Every failure mode (missing API key, timeout,
malformed JSON, exhausted token budget) degrades into a
:class:`DecisionResult` with ``degraded=True`` and ``decision=None``.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping

from ..config import GrokConfig
from ..errors import ApiError, AuthError, GrokBotError, TransportError
from ..http import ResilientSession
from ..logging_setup import get_logger
from .prompts import DEFAULT_SYSTEM_PROMPT, MAX_NEWS, build_messages, build_system_prompt
from .schema import (
    DecisionError,
    TradingDecision,
    build_response_format,
    estimate_tokens,
    extract_json_object,
)

logger = get_logger("llm")

#: Signature of an injectable transport: ``(method, url, payload) -> dict``.
Transport = Callable[[str, str, dict[str, Any]], dict[str, Any]]

#: Labels accepted by :meth:`GrokClient.sentiment_summary`.
SENTIMENT_LABELS = ("bullish", "bearish", "neutral")


class BudgetExceededError(GrokBotError):
    """The daily token budget would be exceeded by another request."""


def _accepts_timeout(func: Callable[..., Any]) -> bool:
    """Return ``True`` when ``func`` accepts a ``timeout_s`` keyword argument."""
    import inspect

    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):  # pragma: no cover - builtins without signature
        return False
    for parameter in signature.parameters.values():
        if parameter.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if parameter.name == "timeout_s" and parameter.kind in (
            inspect.Parameter.KEYWORD_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            return True
    return False


@dataclass
class ChatResult:
    """Result of a single chat completion."""

    content: str
    raw: dict[str, Any]
    latency_s: float
    prompt_tokens: int
    completion_tokens: int
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    #: The conversation as it was sent (and, after a tool round, as it was
    #: accumulated).  Kept verbatim so the operator can read what the model
    #: actually saw and answered.
    messages: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class DecisionRequest:
    """Everything needed to ask the model for one trade proposal."""

    symbol: str
    context: dict[str, Any]
    news: list[dict[str, Any]] = field(default_factory=list)
    system_prompt: str | None = None
    tools: list[dict[str, Any]] | None = None
    handlers: dict[str, Callable[[dict[str, Any]], Any]] | None = None


@dataclass
class DecisionResult:
    """Outcome of a decision request (possibly degraded)."""

    decision: TradingDecision | None
    raw: dict[str, Any]
    latency_s: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    error: str = ""
    degraded: bool = False
    #: The messages that were sent to the model (system + user).
    prompt_messages: list[dict[str, Any]] = field(default_factory=list)
    #: The whole conversation, including tool rounds and the answers.
    conversation: list[dict[str, Any]] = field(default_factory=list)
    #: The raw text of the model's answer (before it was parsed).
    assistant_content: str = ""


class GrokClient:
    """Thin, defensive wrapper around the xAI chat-completions endpoint."""

    def __init__(
        self,
        config: GrokConfig,
        session: ResilientSession | None = None,
        *,
        transport: Transport | None = None,
    ) -> None:
        """Create a client.

        Args:
            config: Grok settings (endpoint, model, budget, ...).
            session: Optional HTTP session; created on demand when absent.
            transport: Optional transport override used by the tests.  When
                supplied the HTTP session is not used at all.
        """
        self.config = config
        self._session = session
        self._transport = transport
        self._stats: dict[str, int] = {
            "requests": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "errors": 0,
            "budget_exhausted": 0,
        }

    # -- credentials -------------------------------------------------------
    def api_key(self) -> str:
        """Return the API key from the environment.

        Raises:
            AuthError: when the configured environment variable is unset or empty.
        """
        name = self.config.api_key_env
        key = (os.environ.get(name) or "").strip()
        if not key:
            raise AuthError(f"missing API key: environment variable '{name}' is not set")
        return key

    # -- statistics --------------------------------------------------------
    @property
    def stats(self) -> dict[str, int]:
        """Return a copy of the token/usage counters."""
        return dict(self._stats)

    def reset_daily_budget(self) -> None:
        """Reset the token counters so a new trading day starts fresh."""
        self._stats["prompt_tokens"] = 0
        self._stats["completion_tokens"] = 0
        self._stats["total_tokens"] = 0
        self._stats["budget_exhausted"] = 0

    # -- low level ---------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        """Build the request headers (the API key is never logged)."""
        return {
            "Authorization": f"Bearer {self.api_key()}",
            "Content-Type": "application/json",
        }

    def _endpoint(self) -> str:
        """Return the chat-completions endpoint URL."""
        return f"{self.config.base_url.rstrip('/')}/chat/completions"

    def _default_transport(self, method: str, url: str, payload: dict[str, Any],
                           timeout_s: float) -> dict[str, Any]:
        """Perform the request through the resilient HTTP session."""
        session = self._session
        if session is None:
            session = ResilientSession(timeout_s=timeout_s)
            self._session = session
        # The timeout is applied to this request only; the shared session keeps
        # its own default so other clients are unaffected.
        response = session.post(url, json=payload, headers=self._headers(), timeout=timeout_s)
        if response.status_code >= 400:
            raise ApiError(
                f"grok api error {response.status_code}: {response.text[:400]}",
                status_code=response.status_code,
                payload=response.text,
            )
        return response.json()

    def _call_transport(self, payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        """Call the configured transport, normalising error types."""
        method = "POST"
        url = self._endpoint()
        try:
            if self._transport is not None:
                if _accepts_timeout(self._transport):
                    return self._transport(method, url, payload, timeout_s=timeout_s)
                return self._transport(method, url, payload)
            return self._default_transport(method, url, payload, timeout_s)
        except GrokBotError:
            raise
        except Exception as exc:  # noqa: BLE001 - transport failures degrade downstream
            raise TransportError(f"grok request failed: {exc}") from exc

    def _check_budget(self, prompt_estimate: int) -> None:
        """Raise :class:`BudgetExceededError` when the daily cap would be hit.

        Raises:
            BudgetExceededError: when the cap is configured and exceeded.
        """
        budget = self.config.daily_token_budget
        if budget <= 0:
            return
        if self._stats["total_tokens"] + prompt_estimate > budget:
            self._stats["budget_exhausted"] += 1
            raise BudgetExceededError("token budget exhausted")

    def _build_payload(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        response_format: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Build the JSON body for a chat completion request."""
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
            "stream": False,
        }
        if response_format:
            payload["response_format"] = response_format
        merged_tools = list(tools or [])
        if self.config.enable_live_search:
            merged_tools.append({"type": "web_search"})
        if merged_tools:
            payload["tools"] = merged_tools
        if self.config.conversation_id:
            payload["conversation_id"] = self.config.conversation_id
        return payload

    @staticmethod
    def _extract_message(raw: dict[str, Any]) -> dict[str, Any]:
        """Extract ``choices[0].message`` from a response payload."""
        choices = raw.get("choices") or []
        if not choices:
            return {}
        message = choices[0].get("message") or {}
        return message if isinstance(message, dict) else {}

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> ChatResult:
        """Request a chat completion.

        Raises:
            AuthError: when the API key is missing.
            BudgetExceededError: when the daily token budget is exhausted.
            ApiError: when the API answers with an error payload.
            TransportError: on network failures.
        """
        timeout = timeout_s if timeout_s is not None else self.config.timeout_s
        payload = self._build_payload(messages, tools, response_format)
        prompt_estimate = estimate_tokens(json.dumps(messages, default=str))
        self._check_budget(prompt_estimate)

        started = time.monotonic()
        raw = self._call_transport(payload, timeout)
        latency = time.monotonic() - started

        usage = raw.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        self._stats["requests"] += 1
        self._stats["prompt_tokens"] += prompt_tokens
        self._stats["completion_tokens"] += completion_tokens
        self._stats["total_tokens"] += prompt_tokens + completion_tokens

        message = self._extract_message(raw)
        content = message.get("content") or ""
        tool_calls = message.get("tool_calls") or []
        if not isinstance(tool_calls, list):
            tool_calls = []
        logger.info(
            "grok chat ok model=%s latency=%.2fs prompt_tokens=%d completion_tokens=%d",
            self.config.model, latency, prompt_tokens, completion_tokens,
        )
        return ChatResult(
            content=content if isinstance(content, str) else str(content),
            raw=raw if isinstance(raw, dict) else {},
            latency_s=latency,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            tool_calls=tool_calls,
            messages=[dict(message) for message in messages],
        )

    # -- decisions ---------------------------------------------------------
    def decide(self, request: DecisionRequest) -> DecisionResult:
        """Ask the model for one trade proposal.

        Never raises: network, timeout, credential and parse failures are all
        reported as a degraded :class:`DecisionResult`.
        """
        started = time.monotonic()
        prompt_messages: list[dict[str, Any]] = []
        try:
            # Fail fast (and degrade) when no credential is configured: the
            # request cannot succeed without one.
            self.api_key()
            messages = build_messages(request.symbol, request.context, request.news)
            base_prompt = request.system_prompt or self.config.system_prompt or DEFAULT_SYSTEM_PROMPT
            system_prompt = build_system_prompt(base_prompt, self.config.price_band_pct)
            if messages and messages[0].get("role") == "system":
                messages[0] = {"role": "system", "content": system_prompt}
            else:
                messages.insert(0, {"role": "system", "content": system_prompt})
            prompt_messages = [dict(message) for message in messages]
            result = self.chat(
                messages,
                tools=request.tools,
                response_format=build_response_format(),
            )
            # The model may answer with tool calls instead of a decision; run
            # the tool loop (bounded by ``max_tool_rounds``) to let it finish.
            if result.tool_calls and request.handlers:
                result = self.run_tool_loop(
                    messages,
                    request.tools or [],
                    request.handlers,
                    initial=result,
                    response_format=build_response_format(),
                )
        except BudgetExceededError as exc:
            self._stats["errors"] += 1
            logger.warning("grok decision degraded (budget): %s", exc)
            return DecisionResult(
                decision=None,
                raw={},
                latency_s=time.monotonic() - started,
                error="token budget exhausted",
                degraded=True,
            )
        except AuthError as exc:
            self._stats["errors"] += 1
            logger.warning("grok decision degraded (auth): %s", exc)
            return DecisionResult(
                decision=None,
                raw={},
                latency_s=time.monotonic() - started,
                error=str(exc),
                degraded=True,
            )
        except (ApiError, TransportError, GrokBotError) as exc:
            self._stats["errors"] += 1
            logger.warning("grok decision degraded: %s", exc)
            return DecisionResult(
                decision=None,
                raw={},
                latency_s=time.monotonic() - started,
                error=str(exc),
                degraded=True,
            )
        except Exception as exc:  # noqa: BLE001 - never crash the trading loop
            self._stats["errors"] += 1
            logger.warning("grok decision degraded (unexpected): %s", exc)
            return DecisionResult(
                decision=None,
                raw={},
                latency_s=time.monotonic() - started,
                error=str(exc),
                degraded=True,
            )

        latency = result.latency_s or (time.monotonic() - started)
        # Tool calls still pending mean the model never produced a decision.
        pending_tool_calls = bool(result.tool_calls)
        try:
            payload = extract_json_object(result.content)
        except (TypeError, ValueError, DecisionError) as exc:
            self._stats["errors"] += 1
            if pending_tool_calls:
                error = f"tool calls not completed: {exc}"
            else:
                error = f"invalid decision json: {exc}"
            logger.warning("grok decision degraded: %s", error)
            return DecisionResult(
                decision=None,
                raw=result.raw,
                latency_s=latency,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                error=error,
                degraded=True,
                prompt_messages=prompt_messages,
                conversation=[dict(message) for message in (result.messages or prompt_messages)],
                assistant_content=result.content,
            )
        if not isinstance(payload, dict):
            self._stats["errors"] += 1
            return DecisionResult(
                decision=None,
                raw=result.raw,
                latency_s=latency,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                error="invalid decision json: payload is not an object",
                degraded=True,
                prompt_messages=prompt_messages,
                conversation=[dict(message) for message in (result.messages or prompt_messages)],
                assistant_content=result.content,
            )
        try:
            decision = TradingDecision.from_dict(payload)
        except DecisionError as exc:
            self._stats["errors"] += 1
            # The payload was valid JSON but violated the schema (unknown
            # action, confidence out of range, ...).  Log the reason so a
            # degraded decision is diagnosable instead of silent.
            logger.warning(
                "grok decision degraded (schema): %s | raw=%s",
                exc,
                result.content[:400],
            )
            return DecisionResult(
                decision=None,
                raw=result.raw,
                latency_s=latency,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                error=f"invalid decision json: {exc}",
                degraded=True,
                prompt_messages=prompt_messages,
                conversation=[dict(message) for message in (result.messages or prompt_messages)],
                assistant_content=result.content,
            )
        return DecisionResult(
            decision=decision,
            raw=result.raw,
            latency_s=latency,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            prompt_messages=prompt_messages,
            conversation=[dict(message) for message in (result.messages or prompt_messages)],
            assistant_content=result.content,
        )

    # -- tool calling ------------------------------------------------------
    def run_tool_loop(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        handlers: Mapping[str, Callable[[dict[str, Any]], Any]],
        max_rounds: int | None = None,
        *,
        initial: ChatResult | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> ChatResult:
        """Run the assistant/tool/assistant loop until no tool calls remain.

        Args:
            messages: Initial conversation.
            tools: Tool schemas offered to the model.
            handlers: Mapping of tool name to handler.
            max_rounds: Maximum number of tool rounds (defaults to the config).
            initial: An already performed chat result.  When given, the first
                chat request is skipped and this result is used as the start
                of the loop.
            response_format: Optional JSON schema constraint for every chat
                request of the loop.

        Returns:
            The final :class:`ChatResult`.  Its ``prompt_tokens`` and
            ``completion_tokens`` are the *sums over every round of the loop*
            (including the initial request), so that the usage of one
            decision can be compared with the accumulated client statistics.
        """
        rounds = self.config.max_tool_rounds if max_rounds is None else max_rounds
        conversation = list(messages)
        if initial is not None:
            result = initial
        else:
            result = self.chat(conversation, tools=tools, response_format=response_format)
        prompt_tokens = result.prompt_tokens
        completion_tokens = result.completion_tokens
        for _ in range(max(0, rounds)):
            message = self._extract_message(result.raw)
            calls = message.get("tool_calls") or []
            if not calls:
                break
            assistant = {"role": "assistant", "content": message.get("content") or ""}
            if message.get("tool_calls"):
                assistant["tool_calls"] = message["tool_calls"]
            conversation.append(assistant)
            for call in calls:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") or {}
                name = str(function.get("name") or "")
                if not name:
                    continue
                raw_args = function.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except (TypeError, ValueError):
                    args = {}
                handler = handlers.get(name)
                if handler is None:
                    content: Any = {"error": "unknown tool"}
                else:
                    try:
                        content = handler(args)
                    except Exception as exc:  # noqa: BLE001 - tool errors are reported, not raised
                        content = {"error": str(exc)}
                conversation.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(call.get("id") or ""),
                        "name": name,
                        "content": json.dumps(content, default=str),
                    }
                )
            result = self.chat(conversation, tools=tools, response_format=response_format)
            prompt_tokens += result.prompt_tokens
            completion_tokens += result.completion_tokens
        # Keep the whole conversation (prompt, tool calls and answers) so it can
        # be recorded verbatim.
        result.messages = [dict(message) for message in conversation]
        if prompt_tokens != result.prompt_tokens or completion_tokens != result.completion_tokens:
            result = replace(
                result,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
            )
        return result

    # -- sentiment ---------------------------------------------------------
    def sentiment_summary(
        self,
        news_items: list[dict[str, Any]],
        symbol: str,
    ) -> dict[str, Any] | None:
        """Summarise the sentiment of ``news_items`` for ``symbol``.

        Args:
            news_items: The news items to summarise.
            symbol: Market symbol the sentiment refers to.

        Returns:
            A dict with ``label`` (``bullish``/``bearish``/``neutral``),
            ``score`` (float in ``[-1, 1]``) and ``summary`` (str), or ``None``
            when the model could not be used or the answer was unusable.
        """
        try:
            if not news_items:
                return None
            self.api_key()
            digest = json.dumps(list(news_items)[:MAX_NEWS], ensure_ascii=False, default=str)
            messages = [
                {
                    "role": "system",
                    "content": (
                        "You are a market news analyst. Summarise the sentiment of the news "
                        "for one symbol. Answer with a single JSON object with the keys "
                        '"label" (bullish, bearish or neutral), "score" (a number between -1 and 1) '
                        'and "summary" (one short sentence), and nothing else.'
                    ),
                },
                {"role": "user", "content": f"Symbol: {symbol}\nNews items:\n{digest}"},
            ]
            result = self.chat(messages, timeout_s=self.config.timeout_s)
            payload = extract_json_object(result.content)
            if not isinstance(payload, dict):
                return None
            label = str(payload.get("label") or "neutral").strip().lower()
            if label not in SENTIMENT_LABELS:
                label = "neutral"
            try:
                score = float(payload.get("score") or 0.0)
            except (TypeError, ValueError):
                score = 0.0
            score = max(-1.0, min(1.0, score))
            summary = str(payload.get("summary") or "").strip()
            return {"label": label, "score": score, "summary": summary}
        except Exception as exc:  # noqa: BLE001 - sentiment is best effort
            logger.warning("grok sentiment summary unavailable: %s", exc)
            return None


__all__ = [
    "BudgetExceededError",
    "ChatResult",
    "DecisionRequest",
    "DecisionResult",
    "GrokClient",
    "Transport",
]
