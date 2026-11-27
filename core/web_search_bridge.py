"""Plugin-side Pre-Search bridge for WebChat Gateway.

Executes web search BEFORE invoking the LLM and formats the retrieved
snippets into a per-turn system-prompt block. Because the LLM request
never carries `tools` / `func_tool`, this works uniformly across OpenAI,
Anthropic, and Google/Gemini providers — even behind upstream gateways
that block `tools` or `googleSearch` payloads.

Supports reusing AstrBot's own configured web search backend
(`provider="astrbot"`) as well as standalone search providers
(Tavily, Bocha, Brave, Exa, Firecrawl, Baidu AI Search, SerpAPI,
SearXNG).
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import json
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import aiohttp

from astrbot.api import logger

SUPPORTED_PROVIDERS: tuple[str, ...] = (
    "astrbot",
    "tavily",
    "bocha",
    "brave",
    "exa",
    "firecrawl",
    "baidu_ai_search",
    "serpapi",
    "searxng",
)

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

_RETRYABLE_HTTP_STATUSES = frozenset({401, 403, 429, 432, 433})
_MAX_QUERY_CHARS = 300
_MAX_TITLE_CHARS = 200
_MAX_SNIPPET_CHARS = 600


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
        trigger_mode: str = "manual",
        max_results: int = 5,
        timeout_seconds: int = 15,
    ) -> None:
        self._context = context
        self._enabled = bool(enabled)
        prov = (provider or "astrbot").strip().lower()
        self._provider = prov if prov in SUPPORTED_PROVIDERS else "astrbot"
        self._api_key = (api_key or "").strip()
        self._endpoint = (endpoint or "").strip().rstrip("/")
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

    def _read_astrbot_provider_settings(self) -> dict[str, Any]:
        if self._context is None:
            return {}
        getter = getattr(self._context, "get_config", None)
        if not callable(getter):
            return {}
        try:
            cfg = getter()
        except TypeError:
            try:
                cfg = getter(umo=None)
            except Exception:
                return {}
        except Exception:
            return {}
        if isinstance(cfg, dict):
            prov_settings = cfg.get("provider_settings")
            return prov_settings if isinstance(prov_settings, dict) else {}
        get_fn = getattr(cfg, "get", None)
        if callable(get_fn):
            prov_settings = get_fn("provider_settings", {})
            return prov_settings if isinstance(prov_settings, dict) else {}
        return {}

    def _resolve_backend(self) -> tuple[str, list[str], str]:
        """Resolve `(effective_provider, api_keys, endpoint)`."""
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
        if not self.enabled:
            return None, None, None

        raw_message = (message or "").strip()
        if not raw_message:
            return None, None, None

        prompt_override: str | None = None
        query: str | None = None

        if is_search_command(raw_message):
            stripped = strip_search_prefix(raw_message)
            if not stripped:
                return None, None, None
            prompt_override = stripped
            query = stripped
        elif explicit_flag is False:
            return None, None, None
        elif explicit_flag is True:
            query = raw_message
        elif self._trigger_mode == "always":
            query = raw_message
        elif self._trigger_mode == "auto":
            if query_rewriter is None:
                return None, None, None
            try:
                planned = await query_rewriter(raw_message)
            except Exception:
                logger.warning(
                    "[WebChatGateway] web search auto query planner failed",
                    exc_info=True,
                )
                return None, None, None
            query = (planned or "").strip() or None
            if not query:
                return None, None, None
        else:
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
