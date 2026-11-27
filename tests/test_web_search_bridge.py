"""Unit & integration tests for plugin-side Pre-Search (`WebSearchBridge`)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from astrbot_plugin_webchat_gateway.core.config import ConfigView
from astrbot_plugin_webchat_gateway.core.llm_bridge import LlmBridge
from astrbot_plugin_webchat_gateway.core.settings_schema import FIELDS, validate
from astrbot_plugin_webchat_gateway.core.web_search_bridge import (
    SearchResult,
    WebSearchBridge,
    detect_native_search_kind,
    gemini_native_search_override,
    is_search_command,
    native_search_override,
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
    assert len(ws_fields) == 8
    assert all(not f.restart_required for f in ws_fields)

    _, validated_provider = validate("web_search.provider", "native")
    assert validated_provider == "native"
    _, validated_provider_search = validate("web_search.provider", "gemini_search")
    assert validated_provider_search == "gemini_search"
    _, validated_mode = validate("web_search.trigger_mode", "manual")
    assert validated_mode == "manual"

    cfg_alias = ConfigView.from_raw({"web_search": {"provider": "gemini_native"}})
    assert cfg_alias.web_search.provider == "native"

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


class _StubGeminiProvider:
    def __init__(
        self,
        *,
        api_base: str = "https://api.example.com",
        keys: list[str] | None = None,
        model: str = "gemini-4-neon",
        gm_native_search: bool = False,
    ) -> None:
        self.provider_config: dict[str, Any] = {
            "provider": "google",
            "type": "googlegenai_chat_completion",
            "api_base": api_base,
            "key": list(keys) if keys is not None else ["gk-test"],
            "model": model,
            "gm_native_search": gm_native_search,
        }
        self.seen_native_flags: list[bool] = []
        self.seen_prompts: list[str] = []

    def get_model(self) -> str:
        return str(self.provider_config.get("model") or "")

    async def text_chat(self, **kwargs: Any) -> Any:
        await asyncio.sleep(0.01)
        self.seen_native_flags.append(
            bool(self.provider_config.get("gm_native_search", False))
        )
        self.seen_prompts.append(str(kwargs.get("prompt") or ""))
        return type("_Resp", (), {"completion_text": "ok"})()

    async def text_chat_stream(self, **kwargs: Any):
        await asyncio.sleep(0.01)
        self.seen_native_flags.append(
            bool(self.provider_config.get("gm_native_search", False))
        )
        self.seen_prompts.append(str(kwargs.get("prompt") or ""))
        yield type("_Chunk", (), {"is_chunk": True, "completion_text": "stream-ok"})()


class _StubGeminiContext(_StubAstrBotContext):
    def __init__(
        self,
        *,
        providers_by_id: dict[str, Any] | None = None,
        raw_config: dict[str, Any] | None = None,
        default_provider_id: str = "google_gemini/gemini-4-neon",
    ) -> None:
        self._providers_by_id = providers_by_id or {}
        self._raw_config = raw_config or {}
        self._default_provider_id = default_provider_id
        first = self._providers_by_id.get(default_provider_id)
        super().__init__(provider=first)

    def get_config(self) -> dict[str, Any]:
        return dict(self._raw_config)

    def get_provider_by_id(self, pid: str) -> Any:
        return self._providers_by_id.get(pid)

    def get_all_providers(self) -> list[Any]:
        return list(self._providers_by_id.values())

    async def get_current_chat_provider_id(self, umo: str) -> str:
        return self._default_provider_id


def test_gemini_search_auto_discovers_credentials_and_builds_url() -> None:
    gemini_prov = _StubGeminiProvider(
        api_base="https://api.frieslink.com",
        keys=["gk-auto-1"],
        model="gemini-4-neon",
    )
    ctx = _StubGeminiContext(
        providers_by_id={"google_gemini/gemini-4-neon": gemini_prov}
    )
    bridge = WebSearchBridge(
        ctx,
        enabled=True,
        provider="gemini_search",
        chat_provider_id="google_gemini/gemini-4-neon",
    )
    assert bridge.enabled is True
    keys, endpoint, model, found = bridge._resolve_gemini_backend()
    assert keys == ["gk-auto-1"]
    assert endpoint == "https://api.frieslink.com"
    assert model == "gemini-4-neon"
    assert found is True
    assert (
        WebSearchBridge._build_gemini_generate_url(endpoint, model)
        == "https://api.frieslink.com/v1beta/models/gemini-4-neon:generateContent"
    )
    assert (
        WebSearchBridge._build_gemini_generate_url(
            "https://api.frieslink.com/v1beta", "gemini-4-argon"
        )
        == "https://api.frieslink.com/v1beta/models/gemini-4-argon:generateContent"
    )
    direct = "https://proxy.example/v1beta/models/custom:generateContent"
    assert WebSearchBridge._build_gemini_generate_url(direct, "ignored") == direct


def test_gemini_search_parses_summary_chunks_and_skips_thoughts() -> None:
    bridge = WebSearchBridge(
        None,
        enabled=True,
        provider="gemini_search",
        api_key="gk-1",
        max_results=3,
    )
    payload = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"text": "internal thought", "thought": True},
                        {"text": "Latest Go is Go 1.27.4 released Nov 10, 2026."},
                    ]
                },
                "groundingMetadata": {
                    "groundingChunks": [
                        {"web": {"title": "Go Downloads", "uri": "https://go.dev/dl/"}},
                        {"web": {"title": "Go Downloads Dup", "uri": "https://go.dev/dl/"}},
                        {"web": {"title": "Go Releases", "uri": "https://go.dev/doc/devel/release"}},
                        {"web": {"title": "Extra", "uri": "https://example.com/extra"}},
                    ],
                    "groundingSupports": [
                        {
                            "segment": {"text": "Go 1.27.4 is the latest stable release."},
                            "groundingChunkIndices": [0, 2],
                        }
                    ],
                },
            }
        ]
    }
    results = bridge._parse_gemini_search_results(payload)
    assert len(results) == 3
    assert results[0].title == "Google Search Grounded Summary"
    assert "Go 1.27.4" in results[0].snippet
    assert "internal thought" not in results[0].snippet
    assert results[1].url == "https://go.dev/dl/"
    assert "Go 1.27.4" in results[1].snippet
    assert results[2].url == "https://go.dev/doc/devel/release"


@pytest.mark.asyncio
async def test_gemini_native_mode_toggles_per_task_without_race() -> None:
    gemini_prov = _StubGeminiProvider(gm_native_search=False)
    ctx = _StubGeminiContext(
        providers_by_id={"google_gemini/gemini-4-neon": gemini_prov}
    )
    ws = WebSearchBridge(
        ctx,
        enabled=True,
        provider="gemini_native",
        chat_provider_id="google_gemini/gemini-4-neon",
        trigger_mode="manual",
    )
    assert ws.enabled is True
    bridge = LlmBridge(
        ctx,
        history_turns=2,
        persona_id="",
        chat_provider_id="google_gemini/gemini-4-neon",
        web_search_bridge=ws,
    )

    async def _run_on() -> str:
        return await bridge.generate_reply(
            token_name="t1",
            session_id="s1",
            username="u",
            message="/search latest go version",
            web_search=True,
        )

    async def _run_off() -> str:
        return await bridge.generate_reply(
            token_name="t1",
            session_id="s2",
            username="u",
            message="hello",
            web_search=False,
        )

    r1, r2 = await asyncio.gather(_run_on(), _run_off())
    assert r1 == "ok" and r2 == "ok"
    # One task saw True, the other saw False, and the underlying default stays False.
    assert sorted(gemini_prov.seen_native_flags) == [False, True]
    assert "latest go version" in gemini_prov.seen_prompts
    assert gemini_prov.provider_config.get("gm_native_search") is False

    # Also verify streaming path scopes ContextVar across yields.
    gemini_prov.seen_native_flags.clear()
    chunks = [
        c
        async for c in bridge.generate_reply_stream(
            token_name="t1",
            session_id="s3",
            username="u",
            message="latest rust version",
            web_search=True,
        )
    ]
    assert chunks == ["stream-ok"]
    assert gemini_prov.seen_native_flags == [True]
    assert gemini_prov.provider_config.get("gm_native_search") is False

    # Explicitly overriding to False masks even a globally enabled gm_native_search.
    gemini_prov.provider_config["gm_native_search"] = True
    with gemini_native_search_override(gemini_prov, False):
        assert gemini_prov.provider_config.get("gm_native_search") is False
    assert gemini_prov.provider_config.get("gm_native_search") is True


@pytest.mark.asyncio
async def test_gemini_native_falls_back_to_gemini_search_on_non_gemini_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _StubOpenAIProvider:
        provider_config = {"provider": "openai", "type": "openai_chat_completion"}

        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def text_chat(self, **kwargs: Any) -> Any:
            self.calls.append(kwargs)
            return type("_Resp", (), {"completion_text": "gpt-ok"})()

    gpt_prov = _StubOpenAIProvider()
    gemini_prov = _StubGeminiProvider(keys=["gk-fallback"], model="gemini-4-neon")
    ctx = _StubGeminiContext(
        providers_by_id={
            "kml/gpt-6.2-sol": gpt_prov,
            "google_gemini/gemini-4-neon": gemini_prov,
        },
        default_provider_id="kml/gpt-6.2-sol",
    )
    ws = WebSearchBridge(
        ctx,
        enabled=True,
        provider="gemini_native",
        chat_provider_id="kml/gpt-6.2-sol",
        trigger_mode="manual",
    )
    assert ws.enabled is True

    async def _fake_search_gemini(
        self, *, query: str, keys: list[str], endpoint: str, model: str
    ) -> list[SearchResult]:
        assert keys == ["gk-fallback"]
        assert model == "gemini-4-neon"
        return [SearchResult(title="Go", url="https://go.dev/dl/", snippet="Go 1.27.4")]

    monkeypatch.setattr(WebSearchBridge, "_search_gemini", _fake_search_gemini)
    bridge = LlmBridge(
        ctx,
        history_turns=2,
        persona_id="",
        chat_provider_id="kml/gpt-6.2-sol",
        web_search_bridge=ws,
    )
    reply = await bridge.generate_reply(
        token_name="t1",
        session_id="s1",
        username="u",
        message="latest go version",
        web_search=True,
    )
    assert reply == "gpt-ok"
    assert len(gpt_prov.calls) == 1
    assert "https://go.dev/dl/" in str(gpt_prov.calls[0].get("system_prompt") or "")


@pytest.mark.asyncio
async def test_native_mode_auto_adapts_gpt_responses_claude_xai_and_openrouter() -> None:
    class _ConfigurableProvider:
        def __init__(self, provider_config: dict[str, Any]) -> None:
            self.provider_config = dict(provider_config)
            self.observed: list[dict[str, Any]] = []

        async def text_chat(self, **kwargs: Any) -> Any:
            await asyncio.sleep(0.005)
            self.observed.append(
                {
                    "custom_extra_body": self.provider_config.get("custom_extra_body"),
                    "xai_native_search": self.provider_config.get("xai_native_search"),
                    "gm_native_search": self.provider_config.get("gm_native_search"),
                }
            )
            return type("_Resp", (), {"completion_text": "native-ok"})()

    # 1) OpenAI Responses (e.g. kml/gpt-6.2-sol): preserves existing extra_body keys,
    # injects {"type": "web_search"} when ON, strips it when explicitly OFF.
    gpt_resp = _ConfigurableProvider(
        {
            "provider": "openai",
            "type": "openai_responses",
            "custom_extra_body": {
                "reasoning": {"effort": "high"},
                "tools": [{"type": "web_search"}],
            },
        }
    )
    assert detect_native_search_kind(gpt_resp) == "openai_responses"
    ctx_gpt = _StubGeminiContext(
        providers_by_id={"kml/gpt-6.2-sol": gpt_resp},
        default_provider_id="kml/gpt-6.2-sol",
    )
    ws_gpt = WebSearchBridge(
        ctx_gpt,
        enabled=True,
        provider="native",
        chat_provider_id="kml/gpt-6.2-sol",
        trigger_mode="manual",
    )
    assert ws_gpt.enabled is True
    bridge_gpt = LlmBridge(
        ctx_gpt,
        history_turns=2,
        persona_id="",
        chat_provider_id="kml/gpt-6.2-sol",
        web_search_bridge=ws_gpt,
    )
    await asyncio.gather(
        bridge_gpt.generate_reply(
            token_name="t1", session_id="s1", username="u", message="news", web_search=True
        ),
        bridge_gpt.generate_reply(
            token_name="t1", session_id="s2", username="u", message="hi", web_search=False
        ),
    )
    bodies = [obs["custom_extra_body"] for obs in gpt_resp.observed]
    assert {"reasoning": {"effort": "high"}, "tools": [{"type": "web_search"}]} in bodies
    assert {"reasoning": {"effort": "high"}} in bodies
    # Underlying config remains untouched after both tasks finish.
    assert gpt_resp.provider_config["custom_extra_body"] == {
        "reasoning": {"effort": "high"},
        "tools": [{"type": "web_search"}],
    }

    # 2) Anthropic Claude: injects web_search_20250305 when ON, strips when OFF.
    claude = _ConfigurableProvider(
        {
            "provider": "anthropic",
            "type": "anthropic_chat_completion",
            "custom_extra_body": {},
        }
    )
    assert detect_native_search_kind(claude) == "anthropic"
    with native_search_override(claude, True):
        eb_on = claude.provider_config.get("custom_extra_body")
        assert eb_on == {
            "tools": [
                {
                    "type": "web_search_20250305",
                    "name": "web_search",
                    "max_uses": 5,
                }
            ]
        }
    assert claude.provider_config.get("custom_extra_body") == {}

    # 3) xAI Grok native vs xAI via OpenAI Responses.
    xai_chat = _ConfigurableProvider(
        {"provider": "xai", "type": "xai_chat_completion", "xai_native_search": False}
    )
    assert detect_native_search_kind(xai_chat) == "xai"
    with native_search_override(xai_chat, True):
        assert xai_chat.provider_config.get("xai_native_search") is True
    assert xai_chat.provider_config.get("xai_native_search") is False

    xai_resp = _ConfigurableProvider(
        {"provider": "xai", "type": "openai_responses", "custom_extra_body": {}}
    )
    assert detect_native_search_kind(xai_resp) == "openai_responses"
    with native_search_override(xai_resp, True):
        assert xai_resp.provider_config.get("custom_extra_body") == {
            "tools": [{"type": "web_search"}]
        }

    # 4) OpenRouter: injects/strips {"id": "web"} in plugins.
    openrouter = _ConfigurableProvider(
        {
            "provider": "openrouter",
            "type": "openrouter_chat_completion",
            "api_base": "https://openrouter.ai/api/v1",
            "custom_extra_body": {},
        }
    )
    assert detect_native_search_kind(openrouter) == "openrouter"
    with native_search_override(openrouter, True):
        assert openrouter.provider_config.get("custom_extra_body") == {
            "plugins": [{"id": "web"}]
        }
    assert openrouter.provider_config.get("custom_extra_body") == {}
