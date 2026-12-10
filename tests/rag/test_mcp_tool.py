"""The search_knowledge MCP tool, with a fake KnowledgeService (no models, no database)."""
import pytest

from weave import mcp_server
from weave.rag.packer import PackedContext
from weave.rag.retriever import Hit


class FakeService:
    def __init__(self, hits):
        self.hits, self.calls = hits, []

    def search(self, query, ctx, **kw):
        self.calls.append((query, ctx, kw))
        if kw.get("source") not in (None, "code", "doc"):
            raise ValueError("source must be 'code', 'doc' or 'design'")
        return self.hits

    def context(self, hits):
        return PackedContext("PACKED " + ", ".join(h.citation for h in hits), tuple(hits), 0, 1)


HIT = Hit("auth-service", "main", "app/oidc.py", 1, 5, "discovery_document", "python", "code", "a" * 40, "def x", 0.9, 1)


@pytest.fixture
def svc(monkeypatch):
    s = FakeService([HIT])
    monkeypatch.setattr(mcp_server, "_knowledge", s)
    return s


def test_tool_returns_packed_cited_context(svc):
    out = mcp_server.search_knowledge("discovery document", repo="auth-service", branch="main", source="code", k=3)
    assert out == f"PACKED auth-service@main app/oidc.py:1-5 @ {'a' * 10} (discovery_document)"
    (query, ctx, kw) = svc.calls[0]
    assert query == "discovery document" and ctx.caller == "mcp" and not ctx.allow_restricted
    assert kw == {"repos": ["auth-service"], "branches": ["main"], "source": "code", "k": 3}


def test_tool_never_widens_access_or_k(svc):
    mcp_server.search_knowledge("x", k=500)
    mcp_server.search_knowledge("x", k=-3)
    assert [c[2]["k"] for c in svc.calls] == [10, 1]
    assert all(c[1].allow_restricted is False for c in svc.calls)


def test_tool_reports_invalid_input_instead_of_crashing(svc):
    assert mcp_server.search_knowledge("x", source="binary").startswith("Invalid search:")


def test_tool_says_when_nothing_matches(monkeypatch):
    monkeypatch.setattr(mcp_server, "_knowledge", FakeService([]))
    assert "Do not guess" in mcp_server.search_knowledge("nothing")


def test_tool_is_registered_on_the_server():
    import asyncio
    tools = asyncio.run(mcp_server.mcp.list_tools())
    assert "search_knowledge" in {t.name for t in tools}
