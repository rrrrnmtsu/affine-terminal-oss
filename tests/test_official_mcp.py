"""Compatibility cases from AFFiNE v0.27.4's official MCP provider.

These are contract tests with local fixtures, not tests against a live VPS.
In particular official read_document returns plain Markdown in text content;
the text must not be mistaken for a community tool's JSON result envelope.
"""
from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from affine_terminal.backend import MCPBackend
from affine_terminal.models import AffineError, Document


OFFICIAL_TOOLS: dict[str, dict[str, Any]] = {
    "doc_search": {
        "name": "doc_search",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "doc_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 50,
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 20},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    "read_document": {
        "name": "read_document",
        "inputSchema": {
            "type": "object",
            "properties": {"docId": {"type": "string"}},
            "required": ["docId"],
            "additionalProperties": False,
        },
    },
}


class OfficialFixtureTransport:
    """Returns the raw tool result after the MCP protocol envelope."""

    def __init__(self) -> None:
        self.tools = copy.deepcopy(OFFICIAL_TOOLS)
        self.calls: list[tuple[str, dict[str, Any], bool]] = []
        self.responses: dict[str, dict[str, Any]] = {}
        self.server_info = {"name": "AFFiNE MCP Server", "version": "1.0.1"}

    async def call(
        self, name: str, arguments: dict[str, Any], *, write: bool = False
    ) -> dict[str, Any]:
        self.calls.append((name, copy.deepcopy(arguments), write))
        assert name in self.responses, f"unexpected network operation: {name}"
        return copy.deepcopy(self.responses[name])


async def official_backend() -> tuple[MCPBackend, OfficialFixtureTransport]:
    transport = OfficialFixtureTransport()
    backend = MCPBackend(
        transport,
        workspace_id="workspace-1",
        server_url="https://affine.example",
        label="Official test",
    )
    await backend.initialize()
    return backend, transport


@pytest.mark.asyncio
async def test_official_capabilities_do_not_promise_list_or_write() -> None:
    backend, transport = await official_backend()
    assert backend.capabilities.search
    assert not backend.capabilities.list_documents
    assert not backend.capabilities.workspace_switch
    assert not backend.capabilities.create
    assert not backend.capabilities.append
    assert not backend.capabilities.edit_text
    assert not backend.capabilities.rename
    assert transport.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", " ", "\n\t"])
async def test_official_empty_search_does_not_issue_invalid_request(query: str) -> None:
    backend, transport = await official_backend()
    page = await backend.list_documents(query)
    assert page.items == []
    assert page.note
    assert transport.calls == []


@pytest.mark.asyncio
async def test_official_search_parses_text_content_and_deduplicates_documents() -> None:
    backend, transport = await official_backend()
    transport.responses["doc_search"] = {
        "content": [
            {
                "type": "text",
                "text": json.dumps(
                    {
                        "retrieval_mode": "keyword",
                        "degraded_reason": None,
                        "hits": [
                            {
                                "doc_id": "doc-a",
                                "title": "週次議事録",
                                "excerpt": "最初の一致",
                                "block_id": "block-1",
                            },
                            {
                                "doc_id": "doc-a",
                                "title": "週次議事録",
                                "excerpt": "同じ文書内の別の一致",
                                "block_id": "block-2",
                            },
                            {
                                "doc_id": "doc-b",
                                "title": "改善案",
                                "excerpt": "比較対象",
                                "block_id": "block-3",
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
            }
        ]
    }
    page = await backend.list_documents("議事録")
    assert [item.id for item in page.items] == ["doc-a", "doc-b"]
    assert page.items[0].title == "週次議事録"
    assert page.items[0].excerpt == "最初の一致"
    assert len(transport.calls) == 1
    name, arguments, write = transport.calls[0]
    assert name == "doc_search"
    assert arguments["query"] == "議事録"
    assert 1 <= arguments.get("limit", 10) <= 20
    assert "workspaceId" not in arguments
    assert write is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "markdown",
    [
        "# 日本語のメモ\n\n本文です。\n\n- 一つ目\n- 二つ目\n",
        '{"content": "これはページの本文で、ツールの応答ではありません"}',
        '{"markdown": "Keep the surrounding JSON", "blocks": []}',
        "[1, 2, 3]",
    ],
)
async def test_official_read_preserves_markdown_even_when_it_looks_like_json(
    markdown: str,
) -> None:
    backend, transport = await official_backend()
    transport.responses["read_document"] = {
        "content": [{"type": "text", "text": markdown}]
    }
    document = await backend.read_document("doc-a")
    assert document.id == "doc-a"
    assert document.markdown == markdown
    assert document.revision == ""
    assert transport.calls == [("read_document", {"docId": "doc-a"}, False)]


@pytest.mark.asyncio
async def test_official_workspaces_are_fixed_without_server_enumeration() -> None:
    backend, transport = await official_backend()
    workspaces = await backend.workspaces()
    assert [workspace.id for workspace in workspaces] == ["workspace-1"]
    assert transport.calls == []


@pytest.mark.asyncio
async def test_official_writes_are_rejected_before_network() -> None:
    backend, transport = await official_backend()
    document = Document("doc-a", "メモ", "本文")
    for action in (
        lambda: backend.create_document("新規", "本文"),
        lambda: backend.append_document(document, "追記"),
        lambda: backend.edit_text(document, "本文", "変更後"),
        lambda: backend.rename_document(document, "変更後タイトル"),
    ):
        with pytest.raises(AffineError):
            await action()
    assert transport.calls == []
