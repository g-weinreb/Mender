"""Model layer. Mender talks to a model only through Model.complete(system, messages) -> text,
so any app can plug in the model it already uses (rule: no hard-coded provider).

- CallableModel wraps an app's own function, for example its existing chat helper.
- AnthropicModel calls Claude through the official SDK (optional dependency `anthropic`).
- FakeModel replays scripted answers, for tests.

Every step asks for one JSON object; parse_json() pulls it out of the text.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Protocol


class Model(Protocol):
    def complete(self, system: str, messages: list[dict]) -> str: ...


class ModelError(RuntimeError):
    pass


class CallableModel:
    """fn(system, messages) -> str. messages are {"role": "user"|"assistant", "content": str}."""

    def __init__(self, fn: Callable[[str, list[dict]], str]):
        self.fn = fn

    def complete(self, system: str, messages: list[dict]) -> str:
        return self.fn(system, messages)


class AnthropicModel:
    """Claude via the official SDK. Credentials resolve the SDK's usual way (ANTHROPIC_API_KEY,
    an `ant auth login` profile, ...) unless api_key is given."""

    def __init__(self, model: str = "claude-opus-5-5", effort: str = "medium", api_key: str | None = None,
                 max_tokens: int = 16000):
        import anthropic  # optional dependency
        self._anthropic = anthropic
        self.client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()
        self.model, self.effort, self.max_tokens = model, effort, max_tokens

    def complete(self, system: str, messages: list[dict]) -> str:
        try:
            response = self.client.messages.create(
                model=self.model, max_tokens=self.max_tokens, system=system, messages=messages,
                output_config={"effort": self.effort})
        except self._anthropic.AuthenticationError as exc:
            raise ModelError("The AI key was rejected. Check it in the app's settings.") from exc
        except self._anthropic.RateLimitError as exc:
            raise ModelError("The AI service is busy (rate limit). Try again in a minute.") from exc
        except self._anthropic.APIStatusError as exc:
            raise ModelError(f"The AI service answered with an error ({exc.status_code}).") from exc
        except self._anthropic.APIConnectionError as exc:
            raise ModelError("Could not reach the AI service. Check the internet connection.") from exc
        if response.stop_reason == "refusal":
            raise ModelError("The AI declined this request.")
        usage = getattr(response, "usage", None)
        self.last_usage = (usage.input_tokens, usage.output_tokens) if usage else None
        return "".join(b.text for b in response.content if b.type == "text")


class FakeModel:
    """Returns scripted answers in order. Each answer is a dict (sent as JSON) or a string, or a
    function(system, messages) -> dict|str. Records every call in .calls."""

    def __init__(self, answers: list[Any]):
        self.answers = list(answers)
        self.calls: list[tuple[str, list[dict]]] = []

    def complete(self, system: str, messages: list[dict]) -> str:
        self.calls.append((system, [dict(m) for m in messages]))
        if not self.answers:
            raise ModelError("FakeModel has no answer left")
        answer = self.answers.pop(0)
        if callable(answer):
            answer = answer(system, messages)
        return answer if isinstance(answer, str) else json.dumps(answer)


def parse_json(text: str) -> dict:
    """The first JSON object in text (inside a ```json fence or bare)."""
    decoder = json.JSONDecoder()
    text = text or ""
    for match in re.finditer(r"\{", text):
        try:
            value, _ = decoder.raw_decode(text, match.start())
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise ModelError("The AI did not answer with a JSON object")


def ask_json(model: Model, system: str, messages: list[dict], retries: int = 1) -> dict:
    """complete() then parse_json(), asking once more if the answer was not JSON."""
    messages = list(messages)
    for attempt in range(retries + 1):
        text = model.complete(system, messages)
        try:
            return parse_json(text)
        except ModelError:
            if attempt == retries:
                raise
            messages = messages + [{"role": "assistant", "content": text},
                                   {"role": "user", "content": "Answer again with one JSON object only."}]
    raise ModelError("unreachable")


class OpenAICompatibleModel:
    """Any service with the OpenAI chat-completions shape: OpenAI, OpenRouter, Groq, and local Ollama
    (http://localhost:11434/v1) or LM Studio (http://localhost:1234/v1). The key goes in a header."""

    def __init__(self, base_url: str, model: str, api_key: str = "", timeout: float = 300.0, http=None):
        import httpx
        self.base_url, self.model, self.api_key, self.timeout = base_url.rstrip("/"), model, api_key, timeout
        self.http = http or httpx

    def complete(self, system: str, messages: list[dict]) -> str:
        headers = {"content-type": "application/json"}
        if self.api_key:
            headers["authorization"] = f"Bearer {self.api_key}"
        body = {"model": self.model, "messages": [{"role": "system", "content": system}] + list(messages)}
        try:
            r = self.http.post(f"{self.base_url}/chat/completions", headers=headers, json=body, timeout=self.timeout)
        except Exception as exc:
            raise ModelError(f"Could not reach {self.base_url} ({type(exc).__name__}). Is the service running?") from exc
        if r.status_code in (401, 403):
            raise ModelError("The AI key was rejected. Check it in the app's settings.")
        if r.status_code == 429:
            raise ModelError("The AI service is busy or the free limit is used up (429). Try again later.")
        if r.status_code >= 400:
            raise ModelError(f"The AI service answered with an error ({r.status_code}).")
        try:
            return r.json()["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ModelError("The AI service sent an answer Mender could not read.") from exc


class GeminiModel:
    """Google Gemini REST API. The key is sent in the x-goog-api-key header, never in the URL."""

    BASE = "https://generativelanguage.googleapis.com/v1beta/models"

    def __init__(self, model: str, api_key: str, timeout: float = 300.0, http=None):
        import httpx
        self.model, self.api_key, self.timeout = model, api_key, timeout
        self.http = http or httpx

    def complete(self, system: str, messages: list[dict]) -> str:
        if not self.api_key:
            raise ModelError("No Gemini API key (GEMINI_API_KEY).")
        body = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
                             for m in messages]}
        try:
            r = self.http.post(f"{self.BASE}/{self.model}:generateContent", json=body, timeout=self.timeout,
                               headers={"x-goog-api-key": self.api_key, "content-type": "application/json"})
        except Exception as exc:
            raise ModelError(f"Could not reach Gemini ({type(exc).__name__}).") from exc
        if r.status_code in (401, 403):
            raise ModelError("The Gemini key was rejected. Check it in the app's settings.")
        if r.status_code == 429:
            raise ModelError("Gemini is busy or the free limit is used up (429). Try again later.")
        if r.status_code >= 400:
            raise ModelError(f"Gemini answered with an error ({r.status_code}).")
        try:
            parts = r.json()["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in parts)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ModelError("Gemini sent an answer Mender could not read.") from exc


class LazyModel:
    """Builds the real model on first use, so choosing a model never fails just because its SDK or
    service is missing; the report then ends with a plain message instead."""

    def __init__(self, build, label: str = "the chosen AI"):
        self.build, self.label, self._model = build, label, None

    @property
    def last_usage(self):
        return getattr(self._model, "last_usage", None)

    def complete(self, system: str, messages: list[dict]) -> str:
        if self._model is None:
            try:
                self._model = self.build()
            except ImportError as exc:
                raise ModelError(f"{self.label} needs a Python package that is not installed ({exc.name}).") from exc
        return self._model.complete(system, messages)


class CascadeModel:
    """Models tried in order (for example a local model, then a cloud model): the next one answers when
    one fails. starting_at(i) skips the first i, for a retry after an answer failed the checks."""

    def __init__(self, models: list, labels: list[str] | None = None, start: int = 0):
        self.models, self.labels, self.start = list(models), list(labels or []), start

    def starting_at(self, attempt: int) -> "CascadeModel":
        return CascadeModel(self.models, self.labels, min(self.start + attempt, len(self.models) - 1))

    def complete(self, system: str, messages: list[dict]) -> str:
        errors = []
        self.last_usage, self.last_index = None, self.start
        for i, model in enumerate(self.models[self.start:], self.start):
            try:
                text = model.complete(system, messages)
                self.last_usage, self.last_index = getattr(model, "last_usage", None), i
                return text
            except ModelError as exc:
                label = self.labels[i] if i < len(self.labels) else f"model {i + 1}"
                errors.append(f"{label}: {exc}")
        raise ModelError("Every chosen AI failed. " + " | ".join(errors))
