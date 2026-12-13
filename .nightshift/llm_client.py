"""Unified LLM Client with Provider Profiles for Nightshift Kit.

4-layer architecture:
  Layer 1 — Provider ABC
  Layer 2 — Shared types & utils (TokenUsage, LLMResponse, errors, logging)
  Layer 3 — Concrete providers (ClaudeCode, OpenAI-compatible, Anthropic API)
  Layer 4 — High-level API (ProviderProfile, LLMClientRegistry, resolve_provider)

Stdlib-only: no third-party dependencies.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import time
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Iterator

# ---------------------------------------------------------------------------
# Layer 1 — Provider ABC
# ---------------------------------------------------------------------------


class LLMProvider(ABC):
    """Abstract base for all LLM providers."""

    @abstractmethod
    def complete(self, prompt: str, model: str, **kwargs) -> LLMResponse:
        """Send a prompt and return a complete response."""
        ...

    @abstractmethod
    def stream(self, prompt: str, model: str, **kwargs) -> Iterator[str]:
        """Send a prompt and yield response chunks."""
        ...


# ---------------------------------------------------------------------------
# Layer 2 — Shared types & utilities
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TokenUsage:
    """Token counts for a single LLM call."""

    input_tokens: int
    output_tokens: int

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens

    def __add__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
        )


@dataclass(frozen=True)
class LLMResponse:
    """Immutable result of an LLM call."""

    text: str
    model: str
    provider: str
    tokens_used: TokenUsage
    duration_ms: int
    raw_response: dict | None = None


@dataclass(frozen=True)
class StructuredPrompt:
    """Prompt split into a reusable stable prefix and volatile per-step suffix."""

    stable_prefix: str
    volatile_suffix: str = ""

    @property
    def full_prompt(self) -> str:
        return f"{self.stable_prefix}{self.volatile_suffix}"


def _coerce_prompt(prompt: str | StructuredPrompt) -> StructuredPrompt:
    if isinstance(prompt, StructuredPrompt):
        return prompt
    return StructuredPrompt(stable_prefix="", volatile_suffix=str(prompt))


# -- Error taxonomy ---------------------------------------------------------


class LLMError(Exception):
    """Base exception for LLM client errors."""

    def __init__(self, provider: str, model: str, detail: str):
        self.provider = provider
        self.model = model
        self.detail = detail
        super().__init__(f"{provider}/{model}: {detail}")


class LLMTimeoutError(LLMError):
    pass


class LLMRateLimitError(LLMError):
    pass


class LLMAuthError(LLMError):
    pass


class LLMContextOverflowError(LLMError):
    pass


class LLMProviderError(LLMError):
    pass


# -- Call logging -----------------------------------------------------------

_logger = logging.getLogger("nightshift.llm")


def _log_call(
    provider: str,
    model: str,
    prompt: str,
    tokens_used: TokenUsage | None,
    duration_ms: int,
    status: str,
    error_detail: str | None = None,
) -> None:
    """Log an LLM call without leaking prompt/response text."""
    prompt_hash = hashlib.sha256(prompt.encode()).hexdigest()[:12]
    _logger.info(
        "llm_call",
        extra={
            "provider": provider,
            "model": model,
            "prompt_hash": prompt_hash,
            "input_tokens": tokens_used.input_tokens if tokens_used else -1,
            "output_tokens": tokens_used.output_tokens if tokens_used else -1,
            "duration_ms": duration_ms,
            "status": status,
            "error_detail": error_detail,
        },
    )


# ---------------------------------------------------------------------------
# Layer 3 — Concrete provider implementations
# ---------------------------------------------------------------------------


class ClaudeCodeProvider(LLMProvider):
    """Invoke Claude via the ``claude`` CLI (``claude --print``)."""

    def __init__(self, profile: ProviderProfile) -> None:
        self.profile = profile

    def complete(self, prompt: str, model: str, **kwargs) -> LLMResponse:
        prompt_parts = _coerce_prompt(prompt)
        prompt_text = prompt_parts.full_prompt
        merged = {**self.profile.extra, **kwargs}
        timeout = merged.pop("timeout_s", self.profile.timeout_s)

        cmd = ["claude", "--print", "--model", model]
        t0 = time.monotonic()
        try:
            result = subprocess.run(
                cmd,
                input=prompt_text.encode(),
                capture_output=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            duration_ms = int((time.monotonic() - t0) * 1000)
            _log_call(self.profile.name, model, prompt_text, None, duration_ms, "timeout")
            raise LLMTimeoutError(self.profile.name, model, f"Timed out after {timeout}s")

        duration_ms = int((time.monotonic() - t0) * 1000)
        text = result.stdout.decode().strip()
        tokens = TokenUsage(0, 0)

        _log_call(self.profile.name, model, prompt_text, tokens, duration_ms, "ok")
        return LLMResponse(
            text=text,
            model=model,
            provider=self.profile.name,
            tokens_used=tokens,
            duration_ms=duration_ms,
        )

    def stream(self, prompt: str, model: str, **kwargs) -> Iterator[str]:
        # Claude CLI doesn't support streaming; fall back to complete
        response = self.complete(prompt, model, **kwargs)
        yield response.text


class OpenAICompatibleProvider(LLMProvider):
    """Any endpoint that speaks the OpenAI ``/v1/chat/completions`` protocol."""

    def __init__(self, profile: ProviderProfile) -> None:
        self.profile = profile

    # -- internal helpers ---------------------------------------------------

    def _api_key(self) -> str | None:
        if self.profile.api_key_env:
            return os.environ.get(self.profile.api_key_env)
        return None

    def _build_request(self, prompt: str | StructuredPrompt, model: str, stream: bool = False, **extra) -> urllib.request.Request:
        api_base = (self.profile.api_base or "").rstrip("/")
        url = f"{api_base}/chat/completions"
        prompt_parts = _coerce_prompt(prompt)

        payload: dict = {
            "model": model,
            "messages": [{"role": "user", "content": prompt_parts.full_prompt}],
        }
        if stream:
            payload["stream"] = True
        payload.update(extra)

        headers = {"Content-Type": "application/json"}
        api_key = self._api_key()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        return urllib.request.Request(
            url,
            data=json.dumps(payload).encode(),
            headers=headers,
            method="POST",
        )

    def _handle_http_error(self, err: urllib.error.HTTPError, model: str, body_bytes: bytes | None = None) -> None:
        body = ""
        if body_bytes is None:
            try:
                body = err.read().decode()
            except Exception:
                pass
        else:
            body = body_bytes.decode() if isinstance(body_bytes, bytes) else str(body_bytes)

        if err.code == 429:
            raise LLMRateLimitError(self.profile.name, model, f"Rate limited (429): {body}")
        if err.code == 401:
            raise LLMAuthError(self.profile.name, model, f"Auth error (401): {body}")
        if "context_length_exceeded" in body:
            raise LLMContextOverflowError(self.profile.name, model, f"Context overflow: {body}")
        raise LLMProviderError(self.profile.name, model, f"HTTP {err.code}: {body}")

    # -- public API ---------------------------------------------------------

    def complete(self, prompt: str, model: str, **kwargs) -> LLMResponse:
        prompt_parts = _coerce_prompt(prompt)
        prompt_text = prompt_parts.full_prompt
        merged = {**self.profile.extra, **kwargs}
        timeout = merged.pop("timeout_s", self.profile.timeout_s)

        req = self._build_request(prompt, model, stream=False, **merged)
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            duration_ms = int((time.monotonic() - t0) * 1000)
            _log_call(self.profile.name, model, prompt_text, None, duration_ms, "error", str(exc))
            self._handle_http_error(exc, model)
            return None  # unreachable, but keeps type checker happy
        except (TimeoutError, OSError) as exc:
            duration_ms = int((time.monotonic() - t0) * 1000)
            _log_call(self.profile.name, model, prompt_text, None, duration_ms, "timeout")
            raise LLMTimeoutError(self.profile.name, model, f"Timed out after {timeout}s") from exc

        duration_ms = int((time.monotonic() - t0) * 1000)
        data = json.loads(raw_bytes)
        text = data["choices"][0]["message"]["content"]
        usage = data.get("usage", {})
        tokens = TokenUsage(
            input_tokens=usage.get("prompt_tokens", 0),
            output_tokens=usage.get("completion_tokens", 0),
        )

        _log_call(self.profile.name, model, prompt_text, tokens, duration_ms, "ok")
        return LLMResponse(
            text=text,
            model=model,
            provider=self.profile.name,
            tokens_used=tokens,
            duration_ms=duration_ms,
            raw_response=data,
        )

    def stream(self, prompt: str, model: str, **kwargs) -> Iterator[str]:
        merged = {**self.profile.extra, **kwargs}
        timeout = merged.pop("timeout_s", self.profile.timeout_s)

        req = self._build_request(prompt, model, stream=True, **merged)
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            self._handle_http_error(exc, model)
        except (TimeoutError, OSError) as exc:
            raise LLMTimeoutError(self.profile.name, model, f"Timed out after {timeout}s") from exc

        try:
            for raw_line in resp:
                line = raw_line.decode().strip()
                if not line or not line.startswith("data:"):
                    continue
                payload = line[len("data:"):].strip()
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                    delta = chunk.get("choices", [{}])[0].get("delta", {})
                    content = delta.get("content")
                    if content:
                        yield content
                except json.JSONDecodeError:
                    continue
        finally:
            resp.close()


class AnthropicAPIProvider(LLMProvider):
    """Direct Anthropic Messages API (``/v1/messages``)."""

    def __init__(self, profile: ProviderProfile) -> None:
        self.profile = profile

    # -- internal helpers ---------------------------------------------------

    def _api_key(self) -> str | None:
        if self.profile.api_key_env:
            return os.environ.get(self.profile.api_key_env)
        return None

    def _build_request(self, prompt: str | StructuredPrompt, model: str, stream: bool = False, **extra) -> urllib.request.Request:
        api_base = (self.profile.api_base or "https://api.anthropic.com/v1").rstrip("/")
        url = f"{api_base}/messages"
        prompt_parts = _coerce_prompt(prompt)

        max_tokens = extra.pop("max_tokens", 4096)
        content: str | list[dict[str, object]]
        if prompt_parts.stable_prefix:
            content = [
                {
                    "type": "text",
                    "text": prompt_parts.stable_prefix,
                    "cache_control": {"type": "ephemeral"},
                },
                {"type": "text", "text": prompt_parts.volatile_suffix},
            ]
        else:
            content = prompt_parts.volatile_suffix

        payload: dict = {
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "max_tokens": max_tokens,
        }
        if stream:
            payload["stream"] = True
        payload.update(extra)

        headers = {
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
        }
        api_key = self._api_key()
        if api_key:
            headers["x-api-key"] = api_key

        return urllib.request.Request(
            url,
            data=json.dumps(payload).encode(),
            headers=headers,
            method="POST",
        )

    def _handle_http_error(self, err: urllib.error.HTTPError, model: str) -> None:
        try:
            body = err.read().decode()
        except Exception:
            body = ""

        if err.code == 429:
            raise LLMRateLimitError(self.profile.name, model, f"Rate limited (429): {body}")
        if err.code == 401:
            raise LLMAuthError(self.profile.name, model, f"Auth error (401): {body}")
        if "context_length_exceeded" in body:
            raise LLMContextOverflowError(self.profile.name, model, f"Context overflow: {body}")
        raise LLMProviderError(self.profile.name, model, f"HTTP {err.code}: {body}")

    # -- public API ---------------------------------------------------------

    def complete(self, prompt: str, model: str, **kwargs) -> LLMResponse:
        prompt_parts = _coerce_prompt(prompt)
        prompt_text = prompt_parts.full_prompt
        merged = {**self.profile.extra, **kwargs}
        timeout = merged.pop("timeout_s", self.profile.timeout_s)

        req = self._build_request(prompt, model, stream=False, **merged)
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            duration_ms = int((time.monotonic() - t0) * 1000)
            _log_call(self.profile.name, model, prompt_text, None, duration_ms, "error", str(exc))
            self._handle_http_error(exc, model)
            return None  # unreachable
        except (TimeoutError, OSError) as exc:
            duration_ms = int((time.monotonic() - t0) * 1000)
            _log_call(self.profile.name, model, prompt_text, None, duration_ms, "timeout")
            raise LLMTimeoutError(self.profile.name, model, f"Timed out after {timeout}s") from exc

        duration_ms = int((time.monotonic() - t0) * 1000)
        data = json.loads(raw_bytes)
        # Anthropic returns content as a list of blocks
        text = ""
        for block in data.get("content", []):
            if block.get("type") == "text":
                text += block.get("text", "")

        usage = data.get("usage", {})
        tokens = TokenUsage(
            input_tokens=usage.get("input_tokens", 0),
            output_tokens=usage.get("output_tokens", 0),
        )

        _log_call(self.profile.name, model, prompt_text, tokens, duration_ms, "ok")
        return LLMResponse(
            text=text,
            model=model,
            provider=self.profile.name,
            tokens_used=tokens,
            duration_ms=duration_ms,
            raw_response=data,
        )

    def stream(self, prompt: str, model: str, **kwargs) -> Iterator[str]:
        merged = {**self.profile.extra, **kwargs}
        timeout = merged.pop("timeout_s", self.profile.timeout_s)

        req = self._build_request(prompt, model, stream=True, **merged)
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            self._handle_http_error(exc, model)
        except (TimeoutError, OSError) as exc:
            raise LLMTimeoutError(self.profile.name, model, f"Timed out after {timeout}s") from exc

        try:
            for raw_line in resp:
                line = raw_line.decode().strip()
                if not line or not line.startswith("data:"):
                    continue
                payload = line[len("data:"):].strip()
                if payload == "[DONE]":
                    break
                try:
                    event = json.loads(payload)
                    if event.get("type") == "content_block_delta":
                        delta = event.get("delta", {})
                        text = delta.get("text")
                        if text:
                            yield text
                except json.JSONDecodeError:
                    continue
        finally:
            resp.close()


# ---------------------------------------------------------------------------
# Layer 4 — High-level API
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProviderProfile:
    """Declarative configuration for one LLM provider endpoint."""

    name: str
    provider_type: str  # "claude-code" | "openai-compatible" | "anthropic-api"
    api_base: str | None = None
    api_key_env: str | None = None
    default_model: str = ""
    timeout_s: int = 120
    extra: dict = field(default_factory=dict)


class LLMClientRegistry:
    """Central registry of named provider profiles."""

    def __init__(self) -> None:
        self._providers: dict[str, LLMProvider] = {}
        self._profiles: dict[str, ProviderProfile] = {}

    def register(self, profile: ProviderProfile) -> None:
        if profile.name in self._providers:
            raise ValueError(
                f"Profile '{profile.name}' already registered. "
                f"Available: {self.list_profiles()}"
            )
        provider = self._create_provider(profile)
        self._providers[profile.name] = provider
        self._profiles[profile.name] = profile

    def get(self, name: str) -> LLMProvider:
        if name not in self._providers:
            raise KeyError(
                f"Profile '{name}' not found. Available: {self.list_profiles()}"
            )
        return self._providers[name]

    def complete(
        self,
        profile_name: str,
        prompt: str,
        model: str | None = None,
        **kwargs,
    ) -> LLMResponse:
        provider = self.get(profile_name)
        profile = self._profiles[profile_name]
        actual_model = model or profile.default_model
        return provider.complete(prompt, actual_model, **kwargs)

    def stream(
        self,
        profile_name: str,
        prompt: str,
        model: str | None = None,
        **kwargs,
    ) -> Iterator[str]:
        provider = self.get(profile_name)
        profile = self._profiles[profile_name]
        actual_model = model or profile.default_model
        return provider.stream(prompt, actual_model, **kwargs)

    def list_profiles(self) -> list[str]:
        return sorted(self._providers.keys())

    def load_from_config(self, config: dict) -> None:
        for raw in config.get("providers", []):
            profile = ProviderProfile(
                name=raw["name"],
                provider_type=raw["provider_type"],
                api_base=raw.get("api_base"),
                api_key_env=raw.get("api_key_env"),
                default_model=raw.get("default_model", ""),
                timeout_s=raw.get("timeout_s", 120),
                extra=raw.get("extra", {}),
            )
            if profile.name not in self._providers:
                self.register(profile)

    def _create_provider(self, profile: ProviderProfile) -> LLMProvider:
        if profile.provider_type == "claude-code":
            return ClaudeCodeProvider(profile)
        elif profile.provider_type == "openai-compatible":
            return OpenAICompatibleProvider(profile)
        elif profile.provider_type == "anthropic-api":
            return AnthropicAPIProvider(profile)
        else:
            raise ValueError(f"Unknown provider_type: {profile.provider_type}")


def resolve_provider(
    stylesheet_result: dict,
    registry: LLMClientRegistry,
) -> str:
    """Match a model-stylesheet result to a registered provider profile.

    Priority: api_base match → harness/provider_type match → first profile.
    """
    # 1. Match by api_base
    api_base = stylesheet_result.get("api_base")
    if api_base:
        for name in registry.list_profiles():
            profile = registry._profiles[name]
            if profile.api_base == api_base:
                return name

    # 2. Match by harness → provider_type
    harness = stylesheet_result.get("harness")
    if harness:
        for name in registry.list_profiles():
            profile = registry._profiles[name]
            if profile.provider_type == harness:
                return name

    # 3. Fallback to first profile
    profiles = registry.list_profiles()
    if not profiles:
        raise KeyError("No profiles registered in the registry")
    return profiles[0]
