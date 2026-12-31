"""A client for the ``/chat/completions`` API that adapts to who is answering.

Dozens of services and local programs speak this API and each leaves out a
different part. Newer OpenAI models reject ``temperature``; some servers know
``max_tokens`` and others ``max_completion_tokens``; structured output exists in
three flavours or not at all. Instead of a table that goes stale, the client
reads what a refused request complained about, drops that field, and remembers
the shape that worked.
"""
from __future__ import annotations

import random
import re
import urllib.error
from dataclasses import dataclass, field
from http.client import HTTPException
from typing import Any

from ..errtext import http_error_body, http_error_detail, http_error_text, message_text
from ..runtime import download
from .base import CancelCheck, TranslationError, check, pause

#: Statuses that mean "not now" rather than "not like this".
_TRY_LATER = {408, 409, 425, 429, 500, 502, 503, 504, 529}
#: Reasons inside a 429 that waiting does not fix. The word "billing" alone says
#: nothing: Gemini has it in the text for its limit per minute as well.
_OUT_OF_MONEY = (
    "insufficient_quota",
    "credit_balance",
    "spend_limit",
    "usage_limit",
    "billing_hard_limit",
    "billing_not_active",
    "requestsperday",
)
#: Inside a refused request: it is about what the text says, not how it was sent.
_OBJECTION = re.compile(r"flagged|moderation|invalid_prompt|content_filter|content_policy|content policy")
_MOST_ATTEMPTS = 5
_LONGEST_WAIT = 60.0


class Truncated(TranslationError):
    """The answer hit the length limit; ask for less at a time."""


class Refused(TranslationError):
    """The service declined to answer about this text."""


@dataclass
class ChatClient:
    """One endpoint and model."""

    base_url: str
    model: str
    api_key: str = ""
    #: Fields only this service understands, such as ``reasoning_effort``.
    extras: dict[str, Any] = field(default_factory=dict)
    temperature: float | None = None
    max_tokens: int = 8000
    timeout: float = 300
    _dropped: set[str] = field(default_factory=set, init=False, repr=False)
    _formats: list[str] = field(default_factory=lambda: ["json_schema", "json_object", ""], init=False, repr=False)
    _limit_field: str = field(default="max_completion_tokens", init=False, repr=False)

    def __post_init__(self) -> None:
        # The newer name is what current OpenAI models want and what the rest
        # may not know; only OpenAI itself is certain to accept it.
        if "api.openai.com" not in self.base_url:
            self._limit_field = "max_tokens"

    @property
    def endpoint(self) -> str:
        return f"{self.base_url.rstrip('/')}/chat/completions"

    @property
    def structured(self) -> bool:
        """Whether the last request could demand JSON of a given shape."""

        return bool(self._formats[0])

    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        schema: dict | None = None,
        is_cancelled: CancelCheck | None = None,
    ) -> str:
        """Send *messages* and return the text of the answer."""

        waits = 0
        changes = 0
        while True:
            check(is_cancelled)
            payload = self._payload(messages, schema)
            try:
                data = download.post_json(
                    self.endpoint, payload, headers=self._headers(), timeout=self.timeout
                )
            except urllib.error.HTTPError as exc:
                if exc.code in (400, 403) and _OBJECTION.search(http_error_body(exc).lower()):
                    raise Refused(f"The service refused this text. {http_error_detail(exc)}") from exc
                if exc.code in (400, 404, 415, 422) and changes < 8 and self._adapt(exc, payload):
                    changes += 1
                    continue
                if exc.code in _TRY_LATER and waits < _MOST_ATTEMPTS and not _is_final(exc):
                    pause(_retry_after(exc, waits), is_cancelled)
                    waits += 1
                    continue
                raise TranslationError(f"{self.model}: {http_error_text(exc)}") from exc
            except (urllib.error.URLError, ConnectionError, TimeoutError, HTTPException) as exc:
                if waits < 2 and not isinstance(getattr(exc, "reason", exc), ConnectionRefusedError):
                    pause(2.0 * (waits + 1), is_cancelled)
                    waits += 1
                    continue
                raise TranslationError(
                    f"No answer from {self.base_url}. {message_text(exc)}. "
                    "If this is a program on your computer, check that it is running."
                ) from exc
            problem = _late_error(data)
            if problem:
                code, text, about_this_text = problem
                if about_this_text or _OBJECTION.search(text.lower()):
                    raise Refused(f"The service refused this text. {text}")
                if code in _TRY_LATER and waits < _MOST_ATTEMPTS:
                    pause(_backoff(waits), is_cancelled)
                    waits += 1
                    continue
                raise TranslationError(f"{self.model}: {text}")
            return _read(data)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    def _payload(self, messages: list[dict[str, str]], schema: dict | None) -> dict[str, Any]:
        payload: dict[str, Any] = {"model": self.model, "messages": messages, "stream": False}
        if schema and self._formats[0] == "json_schema":
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "subtitle_lines", "strict": True, "schema": schema},
            }
        elif schema and self._formats[0] == "json_object":
            payload["response_format"] = {"type": "json_object"}
        optional = {self._limit_field: self.max_tokens, **self.extras}
        if self.temperature is not None:
            optional["temperature"] = self.temperature
        payload.update({name: value for name, value in optional.items() if name not in self._dropped})
        return payload

    def _adapt(self, exc: urllib.error.HTTPError, payload: dict[str, Any]) -> bool:
        """Change the one thing the service complained about. False when nothing helps."""

        complaint = http_error_body(exc).lower()
        # OpenRouter answers this when no provider knows every field it was sent.
        if exc.code == 404 and not re.search(r"response_format|requested parameters", complaint):
            return False
        if self._limit_field in payload and (
            self._limit_field in complaint or (self._limit_field == "max_tokens" and "max_completion" in complaint)
        ):
            other = "max_tokens" if self._limit_field == "max_completion_tokens" else "max_completion_tokens"
            if other in self._dropped:
                self._dropped.add(self._limit_field)
            else:
                self._dropped.add(self._limit_field)
                self._limit_field = other
            return True
        for name in ("temperature", *self.extras):
            if name in payload and name.lower() in complaint:
                self._dropped.add(name)
                return True
        if "response_format" in payload and re.search(r"response_format|json|schema|grammar|structured", complaint):
            self._formats.pop(0)
            return True
        # It did not say what was wrong: go down to the plainest request.
        for name in ("temperature", *self.extras):
            if name in payload:
                self._dropped.add(name)
                return True
        if "response_format" in payload:
            self._formats.pop(0)
            return True
        return False


def _is_final(exc: urllib.error.HTTPError) -> bool:
    body = http_error_body(exc).lower()
    return exc.code == 429 and any(reason in body for reason in _OUT_OF_MONEY)


def _retry_after(exc: urllib.error.HTTPError, attempt: int) -> float:
    value = exc.headers.get("Retry-After") if exc.headers else None
    if not value:  # Gemini writes it into the answer
        found = re.search(r'retry(?:delay"\s*:\s*"| in )(\d+(?:\.\d+)?)\s*s', http_error_body(exc), re.IGNORECASE)
        value = found and float(found.group(1)) + 1
    try:
        return min(_LONGEST_WAIT, max(0.5, float(value)))
    except (TypeError, ValueError):
        return _backoff(attempt)


def _backoff(attempt: int) -> float:
    return min(_LONGEST_WAIT, 2.0 * 2**attempt) * random.uniform(0.8, 1.2)


def _late_error(data: Any) -> tuple[int, str, bool] | None:
    """A failure inside an answer with status 200, which is how OpenRouter reports one.

    Returns its code, what it says, and whether only this text can be to blame:
    the model had begun to answer, and it is nothing that passes by waiting.
    """

    if not isinstance(data, dict):
        return None
    choice = next((item for item in data.get("choices") or [] if isinstance(item, dict)), {})
    error = choice.get("error") or data.get("error")
    if choice.get("finish_reason") != "error" and not isinstance(error, dict):
        return None
    details = error if isinstance(error, dict) else {}
    # The code can also be a word such as "server_error", or missing. Something
    # that broke off halfway is worth another try then.
    code = str(details.get("code") or "")
    number = int(code) if code.isdigit() else 502 if choice else 0
    text = str(details.get("message") or error or "The answer broke off.")[:300]
    return number, text, bool(choice) and number not in {*_TRY_LATER, 401, 402}


def _read(data: Any) -> str:
    choices = data.get("choices") if isinstance(data, dict) else None
    if not choices:
        raise TranslationError(f"The translation endpoint returned no choices: {str(data)[:200]}")
    choice = choices[0] or {}
    message = choice.get("message") or {}
    reason = str(choice.get("finish_reason") or "")
    if reason == "content_filter" or message.get("refusal"):
        raise Refused(str(message.get("refusal") or "The service declined to translate this text."))
    content = message.get("content") or ""
    if isinstance(content, list):  # some servers answer in typed parts
        content = "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    text = strip_reasoning(str(content))
    if reason == "length":
        raise Truncated("The answer was cut off.")
    return text


def strip_reasoning(text: str) -> str:
    """Drop thinking that a local model printed along with its answer."""

    text = re.sub(r"<think(?:ing)?>.*?</think(?:ing)?>", "", text, flags=re.DOTALL | re.IGNORECASE)
    # A template can open the block itself, leaving only the closing tag here.
    return re.sub(r"^.*?</think(?:ing)?>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()


def list_models(base_url: str, api_key: str = "", *, timeout: float = 5) -> list[str]:
    """Model names an endpoint offers, for the picker in Settings."""

    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    data = download.fetch_json(f"{base_url.rstrip('/')}/models", headers=headers, timeout=timeout)
    entries = data.get("data") if isinstance(data, dict) else data
    return [str(entry["id"]) for entry in entries or [] if isinstance(entry, dict) and entry.get("id")]
