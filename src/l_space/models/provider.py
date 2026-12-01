"""The only module that knows how to talk to a language model.

Everything else depends on the ``ModelProvider`` protocol, so the local backend can be
swapped (or faked in tests) without touching the rest of the application.
"""

from typing import Any, Protocol

import httpx2

from l_space.core.settings import Settings


class ModelProvider(Protocol):
    model: str  # the model's name; its output is cached under it

    def generate(
        self,
        prompt: str,
        system: str | None = None,
        schema: dict[str, Any] | None = None,
        max_tokens: int | None = None,
    ) -> str:
        """Return the model's reply. With ``schema``, the reply is constrained to that JSON
        schema. ``max_tokens`` caps the length of the reply."""
        ...


class OllamaProvider:
    """Talks to an Ollama server over one shared HTTP client (connections are reused).

    ``connect_timeout`` bounds making the connection; ``timeout`` is the longest the server may
    stay silent once connected. Ollama sends nothing until the whole reply is ready
    (``stream`` is off), so for a question this is also how long the model may think.
    """

    def __init__(
        self,
        base_url: str,
        model: str,
        timeout: float = 120.0,
        *,
        connect_timeout: float = 5.0,
        keep_alive: str | None = "30m",
        transport: httpx2.BaseTransport | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.keep_alive = keep_alive or None
        self.client = httpx2.Client(
            timeout=httpx2.Timeout(timeout, connect=connect_timeout), transport=transport
        )

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.keep_alive:
            payload["keep_alive"] = self.keep_alive
        resp = self.client.post(f"{self.base_url}/api/generate", json=payload)
        resp.raise_for_status()
        return resp.json()

    def generate(
        self,
        prompt: str,
        system: str | None = None,
        schema: dict[str, Any] | None = None,
        max_tokens: int | None = None,
    ) -> str:
        options: dict[str, Any] = {"temperature": 0}  # repeatable answers and eval runs
        if max_tokens:
            options["num_predict"] = max_tokens
        payload: dict[str, Any] = {
            "model": self.model,
            "prompt": prompt,
            "stream": False,
            "options": options,
        }
        if system:
            payload["system"] = system
        if schema:
            payload["format"] = schema
        return self._post(payload)["response"]

    def warm(self) -> None:
        """Load the model into memory without generating anything (an empty prompt does that)."""
        self._post({"model": self.model, "prompt": "", "stream": False})

    def close(self) -> None:
        self.client.close()


def _ollama(settings: Settings, model: str) -> OllamaProvider:
    return OllamaProvider(
        settings.ollama_url,
        model,
        settings.ollama_timeout,
        connect_timeout=settings.ollama_connect_timeout,
        keep_alive=settings.ollama_keep_alive,
    )


def from_settings(settings: Settings) -> OllamaProvider:
    return _ollama(settings, settings.ollama_model)


def router_from_settings(settings: Settings, default: ModelProvider) -> ModelProvider:
    """The provider used to turn questions into plans: ``default`` unless a router model is set."""
    if settings.ollama_router_model and settings.ollama_router_model != settings.ollama_model:
        return _ollama(settings, settings.ollama_router_model)
    return default
