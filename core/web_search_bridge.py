"""Plugin-side Pre-Search bridge for WebChat Gateway.

Executes web search BEFORE invoking the LLM and formats the retrieved
snippets into a per-turn system-prompt block. Because the LLM request
never carries `tools` / `func_tool`, this works uniformly across OpenAI,
Anthropic, and Google/Gemini providers — even behind upstream gateways
that block `tools` or `googleSearch` payloads.

Also supports zero-external-key model-native modes:
  * `provider="native"` (alias `gemini_native`): automatically adapts to the
    active chat provider per turn via a concurrency-safe `ContextVar` proxy:
      - Google Gemini (`googlegenai_chat_completion`): `gm_native_search`
      - OpenAI Responses (`openai_responses`): `custom_extra_body.tools`
        (`{"type": "web_search"}`)
      - Anthropic Claude (`anthropic_chat_completion`): `custom_extra_body.tools`
        (`{"type": "web_search_20250305", "name": "web_search", "max_uses": 5}`)
      - xAI Grok (`xai_chat_completion`): `xai_native_search`
      - OpenRouter (`openrouter_chat_completion` / `openrouter.ai`):
        `custom_extra_body.plugins` (`{"id": "web"}`)
    When the active chat provider has no native search adapter (e.g. generic
    `openai_chat_completion`), falls back to `gemini_search` pre-search if a
    Gemini provider is configured in AstrBot.
  * `provider="gemini_search"`: calls Gemini's `:generateContent` endpoint
    with `tools: [{"googleSearch": {}}]` (auto-reusing AstrBot's configured
    Gemini credentials/base URL or explicit overrides) and injects grounded
    results into any chat model.

Also supports reusing AstrBot's own configured web search backend
(`provider="astrbot"`) as well as standalone search providers (Tavily,
Bocha, Brave, Exa, Firecrawl, Baidu AI Search, SerpAPI, SearXNG).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import datetime as _dt
import json
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterator

import aiohttp

from astrbot.api import logger

SUPPORTED_PROVIDERS: tuple[str, ...] = (
    "astrbot",
    "native",
    "gemini_search",
    "tavily",
    "bocha",
    "brave",
    "exa",
    "firecrawl",
    "baidu_ai_search",
    "serpapi",
    "searxng",
)

_PROVIDER_ALIASES: dict[str, str] = {
    "gemini_native": "native",
}

SUPPORTED_TRIGGER_MODES: tuple[str, ...] = ("manual", "always", "auto")

_SEARCH_CMD_RE = re.compile(r"^/(?:search|web)(?:\s+([\s\S]*))?$", re.IGNORECASE)

_ASTRBOT_KEY_FIELD: dict[str, str] = {
    "tavily": "websearch_tavily_key",
    "bocha": "websearch_bocha_key",
    "brave": "websearch_brave_key",
    "exa": "websearch_exa_key",
    "firecrawl": "websearch_firecrawl_key",
    "baidu_ai_search": "websearch_baidu_app_builder_key",
    "serpapi": "websearch_serpapi_key",
}

_DEFAULT_ENDPOINTS: dict[str, str] = {
    "tavily": "https://api.tavily.com/search",
    "bocha": "https://api.bochaai.com/v1/web-search",
    "brave": "https://api.search.brave.com/res/v1/web/search",
    "exa": "https://api.exa.ai/search",
    "firecrawl": "https://api.firecrawl.dev/v2/search",
    "baidu_ai_search": "https://qianfan.baidubce.com/v2/ai_search/web_search",
    "serpapi": "https://serpapi.com/search.json",
}

_DEFAULT_GEMINI_API_BASE = "https://generativelanguage.googleapis.com"
_DEFAULT_GEMINI_SEARCH_MODEL = "gemini-2.5-flash"
_GEMINI_SEARCH_SYSTEM_INSTRUCTION = (
    "You are a web search retrieval assistant. Always use Google Search to "
    "look up the user's query. Respond with concise, factual points including "
    "concrete dates, versions, and numbers grounded in the retrieved sources. "
    "Do not fabricate information."
)

_RETRYABLE_HTTP_STATUSES = frozenset({401, 403, 429, 432, 433})
_MAX_QUERY_CHARS = 300
_MAX_TITLE_CHARS = 200
_MAX_SNIPPET_CHARS = 600
_MAX_GEMINI_SUMMARY_CHARS = 1200

_NATIVE_SEARCH_OVERRIDE: contextvars.ContextVar[tuple[str, bool] | None] = (
    contextvars.ContextVar("wcg_native_search", default=None)
)


def detect_native_search_kind_from_dict(cfg: dict[str, Any]) -> str | None:
    """Return native search adapter kind from a provider / source config dict."""
    ptype = str(cfg.get("type") or "").strip().lower()
    pvendor = str(cfg.get("provider") or "").strip().lower()
    api_base = str(cfg.get("api_base") or "").strip().lower()
    if "googlegenai" in ptype or "gemini" in ptype or pvendor == "google":
        return "gemini"
    if "responses" in ptype:
        return "openai_responses"
    if "anthropic" in ptype or pvendor == "anthropic":
        return "anthropic"
    if "xai" in ptype or pvendor == "xai":
        return "xai"
    if "openrouter" in ptype or pvendor == "openrouter" or "openrouter.ai" in api_base:
        return "openrouter"
    return None


def detect_native_search_kind(provider: Any) -> str | None:
    """Detect which native web-search mechanism an AstrBot provider supports."""
    if provider is None:
        return None
    cfg = getattr(provider, "provider_config", None)
    if isinstance(cfg, dict):
        kind = detect_native_search_kind_from_dict(cfg)
        if kind is not None:
            return kind
    api_base = str(getattr(provider, "api_base", "") or "").strip().lower()
    cls_name = type(provider).__name__.lower()
    if "googlegenai" in cls_name or "gemini" in cls_name:
        return "gemini"
    if "responses" in cls_name:
        return "openai_responses"
    if "anthropic" in cls_name:
        return "anthropic"
    if "xai" in cls_name:
        return "xai"
    if "openrouter" in cls_name or "openrouter.ai" in api_base:
        return "openrouter"
    return None


def is_gemini_provider(provider: Any) -> bool:
    """Return True when ``provider`` looks like an AstrBot Google/Gemini provider."""
    return detect_native_search_kind(provider) == "gemini"


def _is_openai_responses_search_tool(tool: Any) -> bool:
    return isinstance(tool, dict) and str(tool.get("type") or "").strip().lower().startswith(
        "web_search"
    )


def _is_anthropic_search_tool(tool: Any) -> bool:
    if not isinstance(tool, dict):
        return False
    ttype = str(tool.get("type") or "").strip().lower()
    tname = str(tool.get("name") or "").strip().lower()
    return ttype.startswith("web_search") or tname == "web_search"


def _is_openrouter_web_plugin(plugin: Any) -> bool:
    return isinstance(plugin, dict) and str(plugin.get("id") or "").strip().lower() == "web"


def _apply_native_extra_body(
    backing_extra: Any, kind: str, enabled: bool
) -> dict[str, Any]:
    """Return a fresh ``custom_extra_body`` copy with native search toggled."""
    out: dict[str, Any] = (
        dict(backing_extra) if isinstance(backing_extra, dict) else {}
    )
    if kind == "openai_responses":
        raw_tools = out.get("tools")
        tools = list(raw_tools) if isinstance(raw_tools, list) else []
        if enabled:
            if not any(_is_openai_responses_search_tool(t) for t in tools):
                tools.append({"type": "web_search"})
            out["tools"] = tools
        else:
            filtered = [t for t in tools if not _is_openai_responses_search_tool(t)]
            if filtered:
                out["tools"] = filtered
            else:
                out.pop("tools", None)
        return out

    if kind == "anthropic":
        raw_tools = out.get("tools")
        tools = list(raw_tools) if isinstance(raw_tools, list) else []
        if enabled:
            if not any(_is_anthropic_search_tool(t) for t in tools):
                tools.append(
                    {
                        "type": "web_search_20250305",
                        "name": "web_search",
                        "max_uses": 5,
                    }
                )
            out["tools"] = tools
        else:
            filtered = [t for t in tools if not _is_anthropic_search_tool(t)]
            if filtered:
                out["tools"] = filtered
            else:
                out.pop("tools", None)
        return out

    if kind == "openrouter":
        raw_plugins = out.get("plugins")
        plugins = list(raw_plugins) if isinstance(raw_plugins, list) else []
        if enabled:
            if not any(_is_openrouter_web_plugin(p) for p in plugins):
                plugins.append({"id": "web"})
            out["plugins"] = plugins
        else:
            filtered = [p for p in plugins if not _is_openrouter_web_plugin(p)]
            if filtered:
                out["plugins"] = filtered
            else:
                out.pop("plugins", None)
        return out

    return out


class _ContextAwareProviderConfig(dict):
    """Dict proxy applying task-local native search overrides safely.

    Other asyncio tasks sharing the same AstrBot provider instance continue
    reading the unmodified backing configuration dict.
    """

    def __init__(self, backing: dict[str, Any]) -> None:
        super().__init__(backing)
        self._backing = backing

    def _override_value(self, key: Any) -> tuple[bool, Any]:
        override = _NATIVE_SEARCH_OVERRIDE.get()
        if override is None:
            return False, None
        kind, enabled = override
        if kind == "gemini" and key == "gm_native_search":
            return True, enabled
        if kind == "xai" and key == "xai_native_search":
            return True, enabled
        if (
            kind in {"openai_responses", "anthropic", "openrouter"}
            and key == "custom_extra_body"
        ):
            return True, _apply_native_extra_body(
                self._backing.get("custom_extra_body"), kind, enabled
            )
        return False, None

    def get(self, key: Any, default: Any = None) -> Any:
        hit, val = self._override_value(key)
        if hit:
            return val
        return self._backing.get(key, default)

    def __getitem__(self, key: Any) -> Any:
        hit, val = self._override_value(key)
        if hit:
            return val
        return self._backing[key]

    def __setitem__(self, key: Any, value: Any) -> None:
        self._backing[key] = value
        super().__setitem__(key, value)

    def __delitem__(self, key: Any) -> None:
        del self._backing[key]
        super().__delitem__(key)

    def __contains__(self, key: object) -> bool:
        hit, _ = self._override_value(key)
        if hit:
            return True
        return key in self._backing


@contextlib.contextmanager
def native_search_override(
    provider: Any, enabled: bool | None
) -> Iterator[None]:
    """Scope a concurrency-safe native search override onto an AstrBot provider."""
    if enabled is None:
        yield
        return
    kind = detect_native_search_kind(provider)
    if kind is None:
        yield
        return
    cfg = getattr(provider, "provider_config", None)
    if not isinstance(cfg, dict):
        yield
        return
    if not isinstance(cfg, _ContextAwareProviderConfig):
        try:
            provider.provider_config = _ContextAwareProviderConfig(cfg)
        except Exception:
            logger.warning(
                "[WebChatGateway] failed to attach context-aware provider_config proxy",
                exc_info=True,
            )
            yield
            return
    token = _NATIVE_SEARCH_OVERRIDE.set((kind, bool(enabled)))
    try:
        yield
    finally:
        _NATIVE_SEARCH_OVERRIDE.reset(token)


gemini_native_search_override = native_search_override


def is_search_command(message: str) -> bool:
    """Return True when the message starts with `/search` or `/web`."""
    if not message:
        return False
    return bool(_SEARCH_CMD_RE.match(message.strip()))


def strip_search_prefix(message: str) -> str:
    """Remove a leading `/search` or `/web` prefix and return the query."""
    match = _SEARCH_CMD_RE.match((message or "").strip())
    if not match:
        return (message or "").strip()
    return (match.group(1) or "").strip()


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str


@dataclass(frozen=True)
class WebSearchOutcome:
    query: str
    results: list[SearchResult]
    attempted: bool = True
    error: str | None = None


def _normalize_keys(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        cleaned = raw.strip()
        return [cleaned] if cleaned else []
    if isinstance(raw, (list, tuple, set)):
        out: list[str] = []
        seen: set[str] = set()
        for item in raw:
            cleaned = str(item or "").strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                out.append(cleaned)
        return out
    return []


def _truncate(text: str, limit: int) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(0, limit - 1)].rstrip() + "…"


def _redact(text: str, secrets: list[str]) -> str:
    out = text
    for secret in secrets:
        if secret:
            out = out.replace(secret, "[redacted]")
    return out


class WebSearchBridge:
    """Executes pre-LLM web search and formats results for prompt injection."""

    def __init__(
        self,
        context: Any = None,
        *,
        enabled: bool = False,
        provider: str = "astrbot",
        api_key: str = "",
        endpoint: str = "",
        model: str = "",
        chat_provider_id: str = "",
        trigger_mode: str = "manual",
        max_results: int = 5,
        timeout_seconds: int = 15,
    ) -> None:
        self._context = context
        self._enabled = bool(enabled)
        prov = (provider or "astrbot").strip().lower()
        prov = _PROVIDER_ALIASES.get(prov, prov)
        self._provider = prov if prov in SUPPORTED_PROVIDERS else "astrbot"
        self._api_key = (api_key or "").strip()
        self._endpoint = (endpoint or "").strip().rstrip("/")
        self._model = (model or "").strip()
        self._chat_provider_id = (chat_provider_id or "").strip()
        mode = (trigger_mode or "manual").strip().lower()
        self._trigger_mode = mode if mode in SUPPORTED_TRIGGER_MODES else "manual"
        self._max_results = max(1, min(10, int(max_results or 5)))
        self._timeout_seconds = max(3, min(60, int(timeout_seconds or 15)))
        self._key_index = 0

    @property
    def trigger_mode(self) -> str:
        return self._trigger_mode

    @property
    def configured_provider(self) -> str:
        return self._provider

    @property
    def is_native_mode(self) -> bool:
        return self._provider == "native"

    def _read_astrbot_config(self) -> Any:
        if self._context is None:
            return {}
        getter = getattr(self._context, "get_config", None)
        if not callable(getter):
            return {}
        try:
            return getter()
        except TypeError:
            try:
                return getter(umo=None)
            except Exception:
                return {}
        except Exception:
            return {}

    def _read_astrbot_provider_settings(self) -> dict[str, Any]:
        cfg = self._read_astrbot_config()
        if isinstance(cfg, dict):
            prov_settings = cfg.get("provider_settings")
            return prov_settings if isinstance(prov_settings, dict) else {}
        get_fn = getattr(cfg, "get", None)
        if callable(get_fn):
            prov_settings = get_fn("provider_settings", {})
            return prov_settings if isinstance(prov_settings, dict) else {}
        return {}

    @staticmethod
    def _extract_gemini_from_provider(provider: Any) -> tuple[list[str], str, str]:
        if not is_gemini_provider(provider):
            return [], "", ""
        cfg = getattr(provider, "provider_config", None)
        cfg_dict = cfg if isinstance(cfg, dict) else {}
        keys = _normalize_keys(cfg_dict.get("key"))
        if not keys:
            keys = _normalize_keys(getattr(provider, "api_keys", None))
        if not keys:
            chosen = getattr(provider, "chosen_api_key", None)
            if isinstance(chosen, str) and chosen.strip():
                keys = [chosen.strip()]
        api_base = str(
            cfg_dict.get("api_base") or getattr(provider, "api_base", "") or ""
        ).strip().rstrip("/")
        model = ""
        get_model = getattr(provider, "get_model", None)
        if callable(get_model):
            try:
                model = str(get_model() or "").strip()
            except Exception:
                model = ""
        if not model:
            model = str(cfg_dict.get("model") or "").strip()
        return keys, api_base, model

    def _discover_astrbot_gemini(self) -> tuple[list[str], str, str, bool]:
        """Return ``(keys, api_base, model, found_gemini_provider)`` from AstrBot."""
        found_provider = False
        candidates: list[Any] = []
        if self._context is not None:
            if self._chat_provider_id:
                get_by_id = getattr(self._context, "get_provider_by_id", None)
                if callable(get_by_id):
                    try:
                        prov = get_by_id(self._chat_provider_id)
                        if prov is not None:
                            candidates.append(prov)
                    except Exception:
                        pass
            get_all = getattr(self._context, "get_all_providers", None)
            if callable(get_all):
                try:
                    all_provs = get_all() or []
                    candidates.extend(all_provs)
                except Exception:
                    pass

        for prov in candidates:
            if is_gemini_provider(prov):
                found_provider = True
                keys, api_base, model = self._extract_gemini_from_provider(prov)
                if keys or api_base or model:
                    return keys, api_base, model, True

        cfg = self._read_astrbot_config()
        sources = (
            cfg.get("provider_sources")
            if isinstance(cfg, dict)
            else getattr(cfg, "get", lambda *_: None)("provider_sources")
        )
        providers = (
            cfg.get("provider")
            if isinstance(cfg, dict)
            else getattr(cfg, "get", lambda *_: None)("provider")
        )
        if isinstance(sources, list):
            source_by_id: dict[str, dict[str, Any]] = {}
            for src in sources:
                if not isinstance(src, dict):
                    continue
                if src.get("enable") is False:
                    continue
                ptype = str(src.get("type") or "").strip().lower()
                pvendor = str(src.get("provider") or "").strip().lower()
                if "googlegenai" in ptype or "gemini" in ptype or pvendor == "google":
                    sid = str(src.get("id") or "").strip()
                    if sid:
                        source_by_id[sid] = src
                    found_provider = True
            if source_by_id:
                chosen_src: dict[str, Any] | None = None
                chosen_model = ""
                if isinstance(providers, list):
                    if self._chat_provider_id:
                        for p in providers:
                            if not isinstance(p, dict) or p.get("enable") is False:
                                continue
                            if str(p.get("id") or "").strip() == self._chat_provider_id:
                                sid = str(p.get("provider_source_id") or "").strip()
                                if sid in source_by_id:
                                    chosen_src = source_by_id[sid]
                                    chosen_model = str(p.get("model") or "").strip()
                                    break
                    if chosen_src is None:
                        for p in providers:
                            if not isinstance(p, dict) or p.get("enable") is False:
                                continue
                            sid = str(p.get("provider_source_id") or "").strip()
                            if sid in source_by_id:
                                chosen_src = source_by_id[sid]
                                chosen_model = str(p.get("model") or "").strip()
                                break
                if chosen_src is None:
                    chosen_src = next(iter(source_by_id.values()))
                keys = _normalize_keys(chosen_src.get("key"))
                api_base = str(chosen_src.get("api_base") or "").strip().rstrip("/")
                return keys, api_base, chosen_model, True

        return [], "", "", found_provider

    def _resolve_gemini_backend(self) -> tuple[list[str], str, str, bool]:
        """Resolve ``(keys, endpoint, model, found_provider)`` for Gemini search."""
        auto_keys, auto_base, auto_model, found_provider = (
            self._discover_astrbot_gemini()
        )
        keys = [self._api_key] if self._api_key else auto_keys
        endpoint = self._endpoint or auto_base or _DEFAULT_GEMINI_API_BASE
        model = self._model or auto_model or _DEFAULT_GEMINI_SEARCH_MODEL
        return keys, endpoint, model, found_provider

    @staticmethod
    def _build_gemini_generate_url(endpoint: str, model: str) -> str:
        cleaned = (endpoint or _DEFAULT_GEMINI_API_BASE).strip().rstrip("/")
        if ":generateContent" in cleaned:
            return cleaned
        if cleaned.endswith("/v1beta"):
            cleaned = cleaned[: -len("/v1beta")]
        chosen_model = (model or _DEFAULT_GEMINI_SEARCH_MODEL).strip()
        return f"{cleaned}/v1beta/models/{chosen_model}:generateContent"

    def _has_native_capable_provider(self) -> bool:
        if self._context is not None:
            if self._chat_provider_id:
                get_by_id = getattr(self._context, "get_provider_by_id", None)
                if callable(get_by_id):
                    try:
                        prov = get_by_id(self._chat_provider_id)
                        if detect_native_search_kind(prov) is not None:
                            return True
                    except Exception:
                        pass
            get_all = getattr(self._context, "get_all_providers", None)
            if callable(get_all):
                try:
                    for prov in get_all() or []:
                        if detect_native_search_kind(prov) is not None:
                            return True
                except Exception:
                    pass
        cfg = self._read_astrbot_config()
        sources = (
            cfg.get("provider_sources")
            if isinstance(cfg, dict)
            else getattr(cfg, "get", lambda *_: None)("provider_sources")
        )
        if isinstance(sources, list):
            for src in sources:
                if not isinstance(src, dict) or src.get("enable") is False:
                    continue
                if detect_native_search_kind_from_dict(src) is not None:
                    return True
        return False

    def _resolve_backend(self) -> tuple[str, list[str], str]:
        """Resolve `(effective_provider, api_keys, endpoint)`."""
        if self._provider in {"native", "gemini_search"}:
            keys, endpoint, _, _ = self._resolve_gemini_backend()
            return self._provider, keys, endpoint

        if self._provider == "astrbot":
            prov_settings = self._read_astrbot_provider_settings()
            effective = str(
                prov_settings.get("websearch_provider") or "tavily"
            ).strip().lower()
            key_field = _ASTRBOT_KEY_FIELD.get(effective)
            if self._api_key:
                keys = [self._api_key]
            elif key_field:
                keys = _normalize_keys(prov_settings.get(key_field))
            else:
                keys = []
            return effective, keys, self._endpoint

        keys = [self._api_key] if self._api_key else []
        return self._provider, keys, self._endpoint

    @property
    def enabled(self) -> bool:
        """Return True only when enabled AND backend credentials/endpoint are ready."""
        if not self._enabled:
            return False
        if self._provider == "native":
            if self._has_native_capable_provider():
                return True
            keys, _, _, found_provider = self._resolve_gemini_backend()
            return found_provider or bool(keys)
        if self._provider == "gemini_search":
            keys, _, _, _ = self._resolve_gemini_backend()
            return bool(keys)
        effective, keys, endpoint = self._resolve_backend()
        if effective == "searxng":
            return endpoint.startswith(("http://", "https://"))
        if effective in _ASTRBOT_KEY_FIELD:
            return bool(keys)
        return False

    def _ordered_keys(self, keys: list[str]) -> list[str]:
        if len(keys) <= 1:
            return list(keys)
        start = self._key_index % len(keys)
        self._key_index = (start + 1) % len(keys)
        return keys[start:] + keys[:start]

    def _resolve_url(self, effective: str, endpoint: str) -> str:
        if endpoint:
            if effective == "searxng":
                return endpoint if endpoint.endswith("/search") else f"{endpoint}/search"
            return endpoint
        return _DEFAULT_ENDPOINTS[effective]

    async def search(self, query: str) -> list[SearchResult]:
        """Execute a web search and return normalized results."""
        cleaned_query = " ".join((query or "").split())[:_MAX_QUERY_CHARS]
        if not cleaned_query:
            return []
        if self._provider in {"gemini_search", "native"}:
            keys, endpoint, model, _ = self._resolve_gemini_backend()
            if not keys:
                raise RuntimeError("search_api_key_missing:gemini_search")
            return await self._search_gemini(
                query=cleaned_query,
                keys=self._ordered_keys(keys),
                endpoint=endpoint,
                model=model,
            )
        effective, keys, endpoint = self._resolve_backend()
        if effective == "searxng":
            if not endpoint.startswith(("http://", "https://")):
                raise RuntimeError("searxng_endpoint_not_configured")
            return await self._search_searxng(cleaned_query, endpoint)
        if effective not in _ASTRBOT_KEY_FIELD:
            raise RuntimeError(f"unsupported_search_provider:{effective}")
        if not keys:
            raise RuntimeError(f"search_api_key_missing:{effective}")
        return await self._search_with_keys(
            effective=effective,
            query=cleaned_query,
            keys=self._ordered_keys(keys),
            endpoint=endpoint,
        )

    async def _search_gemini(
        self,
        *,
        query: str,
        keys: list[str],
        endpoint: str,
        model: str,
    ) -> list[SearchResult]:
        url = self._build_gemini_generate_url(endpoint, model)
        timeout = aiohttp.ClientTimeout(total=self._timeout_seconds)
        payload = {
            "systemInstruction": {
                "parts": [{"text": _GEMINI_SEARCH_SYSTEM_INSTRUCTION}]
            },
            "contents": [{"role": "user", "parts": [{"text": query}]}],
            "tools": [{"googleSearch": {}}],
        }
        last_error: Exception | None = None
        async with aiohttp.ClientSession(trust_env=True, timeout=timeout) as session:
            for key in keys:
                headers = {
                    "Content-Type": "application/json",
                    "x-goog-api-key": key,
                }
                try:
                    async with session.post(
                        url, json=payload, headers=headers
                    ) as resp:
                        status, data, raw_text = await self._read_response(resp)
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    raise RuntimeError(
                        f"gemini_search request failed: {_redact(str(exc), keys)}"
                    ) from exc

                if status == 200 and isinstance(data, dict):
                    return self._parse_gemini_search_results(data)

                safe_text = _redact(raw_text[:240], keys)
                err = RuntimeError(
                    f"gemini_search failed: status={status} body={safe_text}"
                )
                if status in _RETRYABLE_HTTP_STATUSES:
                    last_error = err
                    continue
                raise err

        if last_error is not None:
            raise last_error
        raise RuntimeError("gemini_search failed with all configured keys")

    def _parse_gemini_search_results(
        self, data: dict[str, Any]
    ) -> list[SearchResult]:
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            return []
        first = candidates[0] if isinstance(candidates[0], dict) else {}
        content = first.get("content") if isinstance(first.get("content"), dict) else {}
        parts = content.get("parts") if isinstance(content.get("parts"), list) else []
        text_chunks: list[str] = []
        for part in parts:
            if not isinstance(part, dict) or part.get("thought"):
                continue
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                text_chunks.append(text.strip())
        summary_text = "\n".join(text_chunks).strip()

        grounding = (
            first.get("groundingMetadata")
            if isinstance(first.get("groundingMetadata"), dict)
            else {}
        )
        chunks = (
            grounding.get("groundingChunks")
            if isinstance(grounding.get("groundingChunks"), list)
            else []
        )
        supports = (
            grounding.get("groundingSupports")
            if isinstance(grounding.get("groundingSupports"), list)
            else []
        )

        snippets_by_idx: dict[int, list[str]] = {}
        for sup in supports:
            if not isinstance(sup, dict):
                continue
            seg = sup.get("segment")
            seg_text = (
                str(seg.get("text") or "").strip() if isinstance(seg, dict) else ""
            )
            indices = sup.get("groundingChunkIndices")
            if not seg_text or not isinstance(indices, list):
                continue
            for idx in indices:
                if isinstance(idx, int):
                    snippets_by_idx.setdefault(idx, []).append(seg_text)

        web_items: list[SearchResult] = []
        seen_urls: set[str] = set()
        for idx, chunk in enumerate(chunks):
            if not isinstance(chunk, dict):
                continue
            web = chunk.get("web")
            if not isinstance(web, dict):
                continue
            uri = str(web.get("uri") or "").strip()
            title = _truncate(str(web.get("title") or ""), _MAX_TITLE_CHARS)
            if uri and uri in seen_urls:
                continue
            if uri:
                seen_urls.add(uri)
            snippet = _truncate(
                " ".join(snippets_by_idx.get(idx, [])), _MAX_SNIPPET_CHARS
            )
            if uri or title or snippet:
                web_items.append(
                    SearchResult(title=title, url=uri, snippet=snippet)
                )

        results: list[SearchResult] = []
        if summary_text:
            results.append(
                SearchResult(
                    title="Google Search Grounded Summary",
                    url="",
                    snippet=_truncate(summary_text, _MAX_GEMINI_SUMMARY_CHARS),
                )
            )
        remaining = max(0, self._max_results - len(results))
        if remaining > 0:
            results.extend(web_items[:remaining])
        elif not results:
            results.extend(web_items[: self._max_results])
        return results

    async def _search_with_keys(
        self,
        *,
        effective: str,
        query: str,
        keys: list[str],
        endpoint: str,
    ) -> list[SearchResult]:
        url = self._resolve_url(effective, endpoint)
        timeout = aiohttp.ClientTimeout(total=self._timeout_seconds)
        last_error: Exception | None = None
        async with aiohttp.ClientSession(trust_env=True, timeout=timeout) as session:
            for key in keys:
                try:
                    status, data, raw_text = await self._dispatch_provider(
                        session=session,
                        effective=effective,
                        url=url,
                        api_key=key,
                        query=query,
                    )
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    raise RuntimeError(
                        f"{effective} search request failed: {_redact(str(exc), keys)}"
                    ) from exc

                if status == 200 and isinstance(data, dict):
                    if effective == "serpapi":
                        meta_status = (data.get("search_metadata") or {}).get("status")
                        if meta_status == "Error" or (
                            data.get("error") and meta_status != "Success"
                        ):
                            reason = _redact(
                                str(data.get("error") or "Unknown API error"), keys
                            )
                            raise RuntimeError(f"serpapi search failed: {reason}")
                    return self._parse_results(effective, data)

                safe_text = _redact(raw_text[:240], keys)
                err = RuntimeError(
                    f"{effective} search failed: status={status} body={safe_text}"
                )
                retryable = status in _RETRYABLE_HTTP_STATUSES
                if effective == "brave" and status == 422:
                    try:
                        err_obj = json.loads(raw_text).get("error", {})
                    except Exception:
                        err_obj = {}
                    retryable = (
                        isinstance(err_obj, dict)
                        and err_obj.get("code") == "SUBSCRIPTION_TOKEN_INVALID"
                    )
                if retryable:
                    last_error = err
                    continue
                raise err

        if last_error is not None:
            raise last_error
        raise RuntimeError(f"{effective} search failed with all configured keys")

    async def _search_searxng(
        self, query: str, endpoint: str
    ) -> list[SearchResult]:
        url = self._resolve_url("searxng", endpoint)
        timeout = aiohttp.ClientTimeout(total=self._timeout_seconds)
        params = {"q": query, "format": "json"}
        headers = {"Accept": "application/json"}
        async with aiohttp.ClientSession(trust_env=True, timeout=timeout) as session:
            async with session.get(url, params=params, headers=headers) as resp:
                if resp.status != 200:
                    body = (await resp.text())[:240]
                    raise RuntimeError(
                        f"searxng search failed: status={resp.status} body={body}"
                    )
                data = await resp.json()
                if not isinstance(data, dict):
                    return []
                return self._parse_results("searxng", data)

    async def _dispatch_provider(
        self,
        *,
        session: aiohttp.ClientSession,
        effective: str,
        url: str,
        api_key: str,
        query: str,
    ) -> tuple[int, Any, str]:
        if effective == "tavily":
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
            payload = {
                "query": query,
                "max_results": self._max_results,
                "search_depth": "basic",
            }
            async with session.post(url, json=payload, headers=headers) as resp:
                return await self._read_response(resp)

        if effective == "bocha":
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept-Encoding": "gzip, deflate",
            }
            payload = {
                "query": query,
                "count": self._max_results,
                "summary": True,
            }
            async with session.post(url, json=payload, headers=headers) as resp:
                return await self._read_response(resp)

        if effective == "brave":
            headers = {
                "Accept": "application/json",
                "X-Subscription-Token": api_key,
            }
            params = {"q": query, "count": self._max_results}
            async with session.get(url, params=params, headers=headers) as resp:
                return await self._read_response(resp)

        if effective == "exa":
            headers = {
                "x-api-key": api_key,
                "Content-Type": "application/json",
            }
            payload = {
                "query": query,
                "numResults": self._max_results,
                "contents": {"highlights": True},
            }
            async with session.post(url, json=payload, headers=headers) as resp:
                return await self._read_response(resp)

        if effective == "firecrawl":
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
            payload = {
                "query": query,
                "limit": self._max_results,
            }
            async with session.post(url, json=payload, headers=headers) as resp:
                return await self._read_response(resp)

        if effective == "baidu_ai_search":
            headers = {
                "Authorization": f"Bearer {api_key}",
                "X-Appbuilder-Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
            payload = {
                "messages": [{"role": "user", "content": query[:72]}],
                "search_source": "baidu_search_v2",
                "resource_type_filter": [
                    {"type": "web", "top_k": self._max_results}
                ],
            }
            async with session.post(url, json=payload, headers=headers) as resp:
                return await self._read_response(resp)

        if effective == "serpapi":
            params = {
                "q": query,
                "num": self._max_results,
                "engine": "google",
                "api_key": api_key,
            }
            async with session.get(url, params=params) as resp:
                return await self._read_response(resp)

        raise RuntimeError(f"unsupported_search_provider:{effective}")

    @staticmethod
    async def _read_response(
        resp: aiohttp.ClientResponse,
    ) -> tuple[int, Any, str]:
        raw_text = await resp.text()
        if resp.status == 200:
            try:
                return resp.status, json.loads(raw_text), raw_text
            except ValueError:
                return resp.status, None, raw_text
        return resp.status, None, raw_text

    def _parse_results(
        self, effective: str, data: dict[str, Any]
    ) -> list[SearchResult]:
        items: list[SearchResult] = []
        rows: list[Any] = []
        if effective == "tavily":
            rows = data.get("results") or []
            for item in rows:
                if not isinstance(item, dict):
                    continue
                items.append(
                    SearchResult(
                        title=_truncate(str(item.get("title") or ""), _MAX_TITLE_CHARS),
                        url=str(item.get("url") or "").strip(),
                        snippet=_truncate(
                            str(item.get("content") or ""), _MAX_SNIPPET_CHARS
                        ),
                    )
                )
        elif effective == "bocha":
            rows = (
                ((data.get("data") or {}).get("webPages") or {}).get("value")
                or []
            )
            for item in rows:
                if not isinstance(item, dict):
                    continue
                snippet = item.get("summary") or item.get("snippet") or ""
                items.append(
                    SearchResult(
                        title=_truncate(str(item.get("name") or ""), _MAX_TITLE_CHARS),
                        url=str(item.get("url") or "").strip(),
                        snippet=_truncate(str(snippet), _MAX_SNIPPET_CHARS),
                    )
                )
        elif effective == "brave":
            rows = (data.get("web") or {}).get("results") or []
            for item in rows:
                if not isinstance(item, dict):
                    continue
                items.append(
                    SearchResult(
                        title=_truncate(str(item.get("title") or ""), _MAX_TITLE_CHARS),
                        url=str(item.get("url") or "").strip(),
                        snippet=_truncate(
                            str(item.get("description") or ""), _MAX_SNIPPET_CHARS
                        ),
                    )
                )
        elif effective == "exa":
            rows = data.get("results") or []
            for item in rows:
                if not isinstance(item, dict):
                    continue
                highlights = item.get("highlights")
                first_hl = (
                    highlights[0]
                    if isinstance(highlights, list) and highlights
                    else ""
                )
                snippet = item.get("text") or first_hl or item.get("summary") or ""
                items.append(
                    SearchResult(
                        title=_truncate(str(item.get("title") or ""), _MAX_TITLE_CHARS),
                        url=str(item.get("url") or "").strip(),
                        snippet=_truncate(str(snippet), _MAX_SNIPPET_CHARS),
                    )
                )
        elif effective == "firecrawl":
            raw_data = data.get("data")
            if isinstance(raw_data, dict):
                rows = raw_data.get("web") or []
            elif isinstance(raw_data, list):
                rows = raw_data
            for item in rows:
                if not isinstance(item, dict):
                    continue
                snippet = (
                    item.get("description")
                    or item.get("snippet")
                    or item.get("markdown")
                    or ""
                )
                items.append(
                    SearchResult(
                        title=_truncate(str(item.get("title") or ""), _MAX_TITLE_CHARS),
                        url=str(item.get("url") or "").strip(),
                        snippet=_truncate(str(snippet), _MAX_SNIPPET_CHARS),
                    )
                )
        elif effective == "baidu_ai_search":
            rows = data.get("references") or []
            for item in rows:
                if not isinstance(item, dict):
                    continue
                items.append(
                    SearchResult(
                        title=_truncate(str(item.get("title") or ""), _MAX_TITLE_CHARS),
                        url=str(item.get("url") or "").strip(),
                        snippet=_truncate(
                            str(item.get("content") or ""), _MAX_SNIPPET_CHARS
                        ),
                    )
                )
        elif effective == "serpapi":
            rows = data.get("organic_results") or []
            for item in rows:
                if not isinstance(item, dict):
                    continue
                items.append(
                    SearchResult(
                        title=_truncate(str(item.get("title") or ""), _MAX_TITLE_CHARS),
                        url=str(item.get("link") or "").strip(),
                        snippet=_truncate(
                            str(item.get("snippet") or ""), _MAX_SNIPPET_CHARS
                        ),
                    )
                )
        elif effective == "searxng":
            rows = data.get("results") or []
            for item in rows:
                if not isinstance(item, dict):
                    continue
                items.append(
                    SearchResult(
                        title=_truncate(str(item.get("title") or ""), _MAX_TITLE_CHARS),
                        url=str(item.get("url") or "").strip(),
                        snippet=_truncate(
                            str(item.get("content") or ""), _MAX_SNIPPET_CHARS
                        ),
                    )
                )

        filtered = [
            r for r in items if r.url or r.title or r.snippet
        ]
        return filtered[: self._max_results]

    @staticmethod
    def format_system_prompt_block(outcome: WebSearchOutcome) -> str:
        """Render search results into a self-contained system-prompt addendum."""
        today = _dt.date.today().isoformat()
        if outcome.results:
            lines = [
                "[Web Search Results]",
                f"Current date: {today}",
                f"Search query: {outcome.query}",
                (
                    "Use the following web search results as up-to-date reference "
                    "for the user's latest message. Prefer these sources for recent "
                    "facts, cite relevant links in Markdown [title](url) format "
                    "when helpful, and do not fabricate facts unsupported by the results."
                ),
                "",
            ]
            for idx, item in enumerate(outcome.results, start=1):
                title = item.title or item.url or f"Result {idx}"
                lines.append(f"{idx}. {title}")
                if item.url:
                    lines.append(f"   URL: {item.url}")
                if item.snippet:
                    lines.append(f"   Snippet: {item.snippet}")
            return "\n".join(lines)

        reason = "failed" if outcome.error else "returned no results"
        return (
            "[Web Search Notice]\n"
            f"Current date: {today}\n"
            f"Web search for query {outcome.query!r} {reason}. "
            "Answer using your existing knowledge and explicitly note if "
            "up-to-date real-time information is unavailable."
        )

    async def decide_search_turn(
        self,
        *,
        message: str,
        explicit_flag: bool | None = None,
        query_rewriter: Callable[[str], Awaitable[str | None]] | None = None,
    ) -> tuple[str | None, str | None]:
        """Decide whether this turn should search and return ``(prompt_override, query)``."""
        if not self.enabled:
            return None, None

        raw_message = (message or "").strip()
        if not raw_message:
            return None, None

        prompt_override: str | None = None
        query: str | None = None

        if is_search_command(raw_message):
            stripped = strip_search_prefix(raw_message)
            if not stripped:
                return None, None
            prompt_override = stripped
            query = stripped
        elif explicit_flag is False:
            return None, None
        elif explicit_flag is True:
            query = raw_message
        elif self._trigger_mode == "always":
            query = raw_message
        elif self._trigger_mode == "auto":
            if query_rewriter is None:
                return None, None
            try:
                planned = await query_rewriter(raw_message)
            except Exception:
                logger.warning(
                    "[WebChatGateway] web search auto query planner failed",
                    exc_info=True,
                )
                return None, None
            query = (planned or "").strip() or None
            if not query:
                return None, None
        else:
            return None, None

        return prompt_override, query

    async def resolve_search_prompt(
        self,
        *,
        message: str,
        explicit_flag: bool | None = None,
        query_rewriter: Callable[[str], Awaitable[str | None]] | None = None,
    ) -> tuple[str | None, str | None, WebSearchOutcome | None]:
        """Decide whether to search, run it safely, and return prompt additions.

        Returns `(prompt_override, system_block, outcome)`:
          * `prompt_override`: non-None only when the user typed `/search` or
            `/web`, so the LLM sees the clean question without the command.
          * `system_block`: formatted search results (or failure notice) to
            append to `system_prompt` for this turn only.
          * `outcome`: structured search result metadata for logging/testing.
        """
        prompt_override, query = await self.decide_search_turn(
            message=message,
            explicit_flag=explicit_flag,
            query_rewriter=query_rewriter,
        )
        if not query:
            return None, None, None

        try:
            results = await self.search(query)
            outcome = WebSearchOutcome(query=query, results=results, attempted=True)
        except Exception as exc:
            logger.warning(
                "[WebChatGateway] pre-search failed query=%r err=%s",
                query[:80],
                str(exc)[:200],
            )
            outcome = WebSearchOutcome(
                query=query,
                results=[],
                attempted=True,
                error=str(exc)[:200],
            )

        return (
            prompt_override,
            self.format_system_prompt_block(outcome),
            outcome,
        )
