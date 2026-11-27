"""Unit & integration tests for plugin-side Pre-Search (`WebSearchBridge`)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from astrbot_plugin_webchat_gateway.core.config import ConfigView
from astrbot_plugin_webchat_gateway.core.llm_bridge import LlmBridge
from astrbot_plugin_webchat_gateway.core.settings_schema import FIELDS
from astrbot_plugin_webchat_gateway.core.web_search_bridge import (
    SearchResult,
    WebSearchBridge,
    WebSearchOutcome,
    is_search_command,
    strip_search_prefix,
)
from astrbot_plugin_webchat_gateway.handlers.chat_common import _parse_payload
from astrbot_plugin_webchat_gateway.handlers.site import SiteDeps, make_site_handlers


class _StubAstrBotContext:
    def __init__(
        self,
        *,
        provider_settings: dict[str, Any] | None = None,
        provider: Any = None,
        persona_prompt: str | None = None,
        planner_reply: str = "NO_SEARCH",
    ) -> None:
        self._provider_settings = provider_settings or {}
        self._provider = provider
        self._persona_prompt = persona_prompt
        self._planner_reply = planner_reply
        self.llm_generate_calls: list[dict[str, Any]] = []
        self.persona_manager = self
        self.conversation_manager = self

    def get_config(self, umo: str | None = None) -> dict[str, Any]:
        return {"provider_settings": dict(self._provider_settings)}

    async def get_current_chat_provider_id(self, umo: str) -> str:
        return "prov-google"

    def get_provider_by_id(self, provider_id: str) -> Any:
        return self._provider

    async def get_persona(self, persona_id: str) -> Any:
        if self._persona_prompt is None:
            return None

        class _Persona:
            system_prompt = self._persona_prompt

        return _Persona()

    async def get_curr_conversation_id(self, umo: str) -> str | None:
        return "cid-1"

    async def new_conversation(self, umo: str, **kwargs: Any) -> str:
        return "cid-1"

    async def get_conversation(self, umo: str, cid: str) -> Any:
        class _Conv:
            history = "[]"

        return _Conv()

    async def llm_generate(self, **kwargs: Any) -> Any:
        self.llm_generate_calls.append(dict(kwargs))

        class _Resp:
            completion_text = self._planner_reply

        return _Resp()


class _RecordingProvider:
    def __init__(self, reply: str = "final answer") -> None:
        self._reply = reply
        self.text_chat_calls: list[dict[str, Any]] = []
        self.text_chat_stream_calls: list[dict[str, Any]] = []

    async def text_chat(self, **kwargs: Any) -> Any:
        self.text_chat_calls.append(dict(kwargs))

        class _Resp:
            completion_text = self._reply

        return _Resp()

    async def text_chat_stream(self, **kwargs: Any):
        self.text_chat_stream_calls.append(dict(kwargs))

        class _Chunk:
            is_chunk = True
            completion_text = self._reply

        yield _Chunk()


def test_slash_command_helpers() -> None:
    assert is_search_command("/search today weather")
    assert is_search_command("  /WEB python 3.13  ")
    assert not is_search_command("hello /search")
    assert strip_search_prefix("/search  latest news ") == "latest news"
    assert strip_search_prefix("/web") == ""


def test_enabled_gating_reuses_astrbot_keys_even_when_global_web_search_off() -> None:
    ctx = _StubAstrBotContext(
        provider_settings={
            "web_search": False,
            "websearch_provider": "tavily",
            "websearch_tavily_key": ["tvly-key-1"],
        }
    )
    bridge = WebSearchBridge(ctx, enabled=True, provider="astrbot")
    assert bridge.enabled is True

    disabled_bridge = WebSearchBridge(ctx, enabled=False, provider="astrbot")
    assert disabled_bridge.enabled is False

    no_key_ctx = _StubAstrBotContext(
        provider_settings={"websearch_provider": "tavily", "websearch_tavily_key": []}
    )
    assert WebSearchBridge(no_key_ctx, enabled=True, provider="astrbot").enabled is False
    assert (
        WebSearchBridge(
            no_key_ctx, enabled=True, provider="astrbot", api_key="override-key"
        ).enabled
        is True
    )


def test_enabled_gating_searxng_and_standalone() -> None:
    assert WebSearchBridge(None, enabled=True, provider="searxng").enabled is False
    assert (
        WebSearchBridge(
            None, enabled=True, provider="searxng", endpoint="https://searx.local"
        ).enabled
        is True
    )
    assert WebSearchBridge(None, enabled=True, provider="tavily").enabled is False
    assert (
        WebSearchBridge(
            None, enabled=True, provider="tavily", api_key="tvly-123"
        ).enabled
        is True
    )


def test_parse_results_for_all_supported_providers() -> None:
    bridge = WebSearchBridge(None, enabled=True, provider="tavily", api_key="k", max_results=2)

    tavily = bridge._parse_results(
        "tavily",
        {
            "results": [
                {"title": "T1", "url": "https://a.test", "content": "C1"},
                {"title": "T2", "url": "https://b.test", "content": "C2"},
                {"title": "T3", "url": "https://c.test", "content": "C3"},
            ]
        },
    )
    assert len(tavily) == 2
    assert tavily[0] == SearchResult(title="T1", url="https://a.test", snippet="C1")

    bocha = bridge._parse_results(
        "bocha",
        {
            "data": {
                "webPages": {
                    "value": [{"name": "B1", "url": "https://bocha.test", "summary": "S1"}]
                }
            }
        },
    )
    assert bocha == [SearchResult(title="B1", url="https://bocha.test", snippet="S1")]

    brave = bridge._parse_results(
        "brave",
        {"web": {"results": [{"title": "Br1", "url": "https://br.test", "description": "D1"}]}},
    )
    assert brave == [SearchResult(title="Br1", url="https://br.test", snippet="D1")]

    exa = bridge._parse_results(
        "exa",
        {"results": [{"title": "E1", "url": "https://ex.test", "highlights": ["H1"]}]},
    )
    assert exa == [SearchResult(title="E1", url="https://ex.test", snippet="H1")]

    firecrawl = bridge._parse_results(
        "firecrawl",
        {"data": {"web": [{"title": "F1", "url": "https://fc.test", "description": "FD"}]}},
    )
    assert firecrawl == [SearchResult(title="F1", url="https://fc.test", snippet="FD")]

    baidu = bridge._parse_results(
        "baidu_ai_search",
        {"references": [{"title": "Bd1", "url": "https://bd.test", "content": "BC"}]},
    )
    assert baidu == [SearchResult(title="Bd1", url="https://bd.test", snippet="BC")]

    serpapi = bridge._parse_results(
        "serpapi",
        {"organic_results": [{"title": "S1", "link": "https://sp.test", "snippet": "SS"}]},
    )
    assert serpapi == [SearchResult(title="S1", url="https://sp.test", snippet="SS")]

    searxng = bridge._parse_results(
        "searxng",
        {"results": [{"title": "X1", "url": "https://sx.test", "content": "XC"}]},
    )
    assert searxng == [SearchResult(title="X1", url="https://sx.test", snippet="XC")]


@pytest.mark.asyncio
async def test_trigger_modes_and_graceful_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def _fake_search(self: WebSearchBridge, query: str) -> list[SearchResult]:
        calls.append(query)
        if query == "boom":
            raise RuntimeError("upstream timeout")
        return [SearchResult(title="Doc", url="https://example.com", snippet="fresh info")]

    monkeypatch.setattr(WebSearchBridge, "search", _fake_search)

    manual = WebSearchBridge(
        None, enabled=True, provider="tavily", api_key="k", trigger_mode="manual"
    )
    assert await manual.resolve_search_prompt(message="hello") == (None, None, None)

    prompt_ov, block, outcome = await manual.resolve_search_prompt(
        message="/search latest ai news"
    )
    assert prompt_ov == "latest ai news"
    assert block is not None and "[Web Search Results]" in block
    assert outcome is not None and len(outcome.results) == 1

    prompt_ov, block, outcome = await manual.resolve_search_prompt(
        message="boom", explicit_flag=True
    )
    assert prompt_ov is None
    assert block is not None and "[Web Search Notice]" in block
    assert outcome is not None and outcome.error == "upstream timeout"

    always = WebSearchBridge(
        None, enabled=True, provider="tavily", api_key="k", trigger_mode="always"
    )
    assert await always.resolve_search_prompt(
        message="hello", explicit_flag=False
    ) == (None, None, None)
    _, block_always, _ = await always.resolve_search_prompt(message="today news")
    assert block_always is not None and "fresh info" in block_always
    assert calls == ["latest ai news", "boom", "today news"]


@pytest.mark.asyncio
async def test_llm_bridge_injects_search_without_tools_or_mutating_persona(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _RecordingProvider(reply="ok")
    ctx = _StubAstrBotContext(
        provider_settings={"websearch_provider": "tavily", "websearch_tavily_key": ["k1"]},
        provider=provider,
        persona_prompt="You are helpful.",
    )
    ws = WebSearchBridge(ctx, enabled=True, provider="astrbot", trigger_mode="manual")

    async def _fake_search(self: WebSearchBridge, query: str) -> list[SearchResult]:
        return [
            SearchResult(
                title="Nvidia Stock",
                url="https://finance.example/nvda",
                snippet="NVDA traded at $150 today.",
            )
        ]

    monkeypatch.setattr(WebSearchBridge, "search", _fake_search)

    bridge = LlmBridge(
        ctx,
        history_turns=4,
        persona_id="p1",
        web_search_bridge=ws,
    )

    reply = await bridge.generate_reply(
        token_name="alice",
        session_id="s1",
        username="Alice",
        message="/search NVDA price",
    )
    assert reply == "ok"
    assert len(provider.text_chat_calls) == 1
    call = provider.text_chat_calls[0]
    assert call["prompt"] == "NVDA price"
    assert "func_tool" not in call and "tools" not in call
    assert "You are helpful." in call["system_prompt"]
    assert "NVDA traded at $150 today." in call["system_prompt"]

    # Subsequent non-search call must NOT retain injected search context.
    chunks: list[str] = []
    async for chunk in bridge.generate_reply_stream(
        token_name="alice",
        session_id="s1",
        username="Alice",
        message="hi there",
        web_search=False,
    ):
        chunks.append(chunk)
    assert "".join(chunks) == "ok"
    stream_call = provider.text_chat_stream_calls[0]
    assert stream_call["system_prompt"] == "You are helpful."
    assert "func_tool" not in stream_call and "tools" not in stream_call


@pytest.mark.asyncio
async def test_llm_bridge_auto_mode_uses_no_tools_planner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _RecordingProvider(reply="answer")
    ctx = _StubAstrBotContext(
        provider_settings={"websearch_provider": "tavily", "websearch_tavily_key": ["k1"]},
        provider=provider,
        planner_reply="Python 3.13 release date",
    )
    ws = WebSearchBridge(ctx, enabled=True, provider="astrbot", trigger_mode="auto")

    seen_queries: list[str] = []

    async def _fake_search(self: WebSearchBridge, query: str) -> list[SearchResult]:
        seen_queries.append(query)
        return [SearchResult(title="Py", url="https://python.org", snippet="Released")]

    monkeypatch.setattr(WebSearchBridge, "search", _fake_search)

    bridge = LlmBridge(ctx, history_turns=2, persona_id="", web_search_bridge=ws)
    await bridge.generate_reply(
        token_name="bob",
        session_id="s1",
        username="Bob",
        message="Python 3.13 什么时候发布的？",
    )
    assert len(ctx.llm_generate_calls) == 1
    assert "tools" not in ctx.llm_generate_calls[0]
    assert seen_queries == ["Python 3.13 release date"]
    assert "https://python.org" in provider.text_chat_calls[0]["system_prompt"]


def test_config_schema_payload_and_site_endpoint() -> None:
    cfg = ConfigView.from_raw(
        {
            "web_search": {
                "enabled": True,
                "provider": "bocha",
                "api_key": "bk-1",
                "trigger_mode": "auto",
                "max_results": 99,
                "timeout_seconds": 1,
            }
        }
    )
    assert cfg.web_search.enabled is True
    assert cfg.web_search.provider == "bocha"
    assert cfg.web_search.trigger_mode == "auto"
    assert cfg.web_search.max_results == 10
    assert cfg.web_search.timeout_seconds == 3

    ws_fields = [f for f in FIELDS if f.key.startswith("web_search.")]
    assert len(ws_fields) == 7
    assert all(not f.restart_required for f in ws_fields)

    parsed = _parse_payload(
        {"message": "hi", "web_search": True}, max_attachments=4
    )
    assert parsed is not None and parsed.web_search is True
    parsed_camel = _parse_payload(
        {"message": "hi", "webSearch": False}, max_attachments=4
    )
    assert parsed_camel is not None and parsed_camel.web_search is False
    parsed_default = _parse_payload({"message": "hi"}, max_attachments=4)
    assert parsed_default is not None and parsed_default.web_search is None


@pytest.mark.asyncio
async def test_site_endpoint_exposes_live_web_search_state() -> None:
    state = {"enabled": True, "mode": "auto"}
    handlers = make_site_handlers(
        SiteDeps(
            site_name="Test",
            welcome_message="",
            show_github_link=False,
            privacy_url="",
            site_icon_url="",
            theme_family="classic",
            allowed_origins={"*"},
            trust_referer_as_origin=False,
            uploads_enabled=True,
            uploads_max_file_size_mb=20,
            uploads_max_attachments_per_message=4,
            uploads_allowed_mime=("image/png",),
            web_search_enabled_provider=lambda: state["enabled"],
            web_search_trigger_mode_provider=lambda: state["mode"],
        )
    )

    class _FakeReq:
        headers = {"Origin": "https://chat.example"}
        host = "chat.example"

    resp = await handlers["get_site"](_FakeReq())  # type: ignore[arg-type]
    body = json.loads(resp.text or "{}")
    assert body["web_search"] == {"enabled": True, "trigger_mode": "auto"}

    state["enabled"] = False
    resp2 = await handlers["get_site"](_FakeReq())  # type: ignore[arg-type]
    body2 = json.loads(resp2.text or "{}")
    assert body2["web_search"]["enabled"] is False
