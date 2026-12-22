from copy import deepcopy

import pytest

from affine_terminal.backend import MCPBackend
from affine_terminal.demo import DemoBackend
from affine_terminal.models import AffineError, ConflictError, Document, WriteUncertainError


REVISION = "a" * 64


def tool(*properties, required=()):
    return {"inputSchema": {"type": "object", "properties": {name: {} for name in properties},
                             "required": list(required), "additionalProperties": False}}


COMMUNITY_TOOLS = {
    "list_workspaces": tool("includeProfile"),
    "list_docs": tool("workspaceId", "first", "after"),
    "search_docs": tool("workspaceId", "query", "limit", "offset", "view", required=("query",)),
    "read_doc": tool("workspaceId", "docId", "view", "includeMarkdown", required=("docId",)),
    "create_doc_from_markdown": tool("workspaceId", "title", "markdown", "strict", required=("markdown",)),
    "append_markdown": tool("workspaceId", "docId", "markdown", "strict", "expectedRevision", "return", required=("docId", "markdown")),
    "edit_block_text": tool("workspaceId", "docId", "blockId", "edits", "expectedRevision", required=("docId", "blockId", "edits")),
    "update_doc_title": tool("workspaceId", "docId", "title", "expectedRevision", required=("docId", "title")),
}


class FakeTransport:
    def __init__(self, responses, tools=None):
        self.tools = deepcopy(COMMUNITY_TOOLS if tools is None else tools)
        self.responses = list(responses)
        self.calls = []
        self.info = {"name": "fixture", "version": "3.18.0"}

    async def call(self, name, args, *, write=False):
        self.calls.append((name, args, write))
        return self.responses.pop(0)


def response(payload, *, error=False):
    return {"structuredContent": payload, "content": [], "isError": error}


async def backend(responses, tools=None):
    transport = FakeTransport(responses, tools)
    adapter = MCPBackend(transport, "ws-1", "https://affine.example")
    await adapter.initialize()
    return adapter, transport


@pytest.mark.asyncio
async def test_empty_filtered_page_keeps_followup_cursor():
    adapter, transport = await backend([
        response({"edges": [], "pageInfo": {"hasNextPage": True, "endCursor": "next-1"}, "totalCount": 2}),
        response({"edges": [{"node": {"id": "doc-1", "title": "議事録"}}], "pageInfo": {"hasNextPage": False}}),
    ])
    first = await adapter.list_documents()
    assert first.items == [] and first.next_cursor == "next-1"
    second = await adapter.list_documents(cursor=first.next_cursor)
    assert second.items[0].id == "doc-1"
    assert transport.calls[1][1]["after"] == "next-1"


@pytest.mark.asyncio
async def test_trash_entries_are_not_shown_as_active_documents():
    adapter, _ = await backend([response({"edges": [
        {"node": {"id": "deleted", "title": "旧版", "inTrash": True}},
        {"node": {"id": "active", "title": "現行", "inTrash": False}},
    ], "pageInfo": {"hasNextPage": False}})])
    assert [row.id for row in (await adapter.list_documents()).items] == ["active"]


async def test_workspace_tree_hierarchy_and_workspace_boundary():
    tools = {**COMMUNITY_TOOLS, "list_workspace_tree": tool("workspaceId", "depth")}
    node = {"docId": "parent", "title": "親", "children": [
        {"docId": "child", "title": "子", "children": []},
        {"docId": "trash", "inTrash": True, "children": []},
    ]}
    adapter, transport = await backend([
        response({"workspaceId": "ws-1", "tree": [node]}),
        response({"workspaceId": "another", "tree": [node]}),
    ], tools)
    entries = await adapter.workspace_tree()
    assert [(entry.id, entry.depth) for entry in entries] == [("parent", 0), ("child", 1)]
    assert transport.calls == [("list_workspace_tree", {"workspaceId": "ws-1"}, False)]
    with pytest.raises(AffineError):
        await adapter.workspace_tree()
    adapter, transport = await backend([])
    assert not adapter.capabilities.tree
    with pytest.raises(AffineError):
        await adapter.workspace_tree()
    assert not transport.calls


async def test_block_mutation_bound_to_selected_id_and_revision():
    from affine_terminal.library import Change
    adapter, transport = await backend([response({"ok": True})])
    doc = Document("doc", "title", "same", REVISION, blocks=[
        {"id": name, "text": "same", "flavour": "affine:paragraph"} for name in ["first", "second"]])
    await adapter.organize(doc, Change("block", "second", "same", "new"))
    assert transport.calls == [("edit_block_text", {"workspaceId": "ws-1", "docId": "doc",
        "blockId": "second", "edits": [{"old_str": "same", "new_str": "new"}],
        "expectedRevision": REVISION}, True)]
    doc.blocks[1]["linkedDocIds"] = ["reference"]
    with pytest.raises(AffineError):
        await adapter.organize(doc, Change("block", "second", "same", "changed"))
    assert len(transport.calls) == 1


async def test_ambiguous_folder_source_never_moves():
    from affine_terminal.library import Change
    tools = {**COMMUNITY_TOOLS, "list_organize_nodes": tool("workspaceId"),
             "move_organize_node": tool("workspaceId", "nodeId", "parentId")}
    adapter, transport = await backend([response({"workspaceId": "ws-1", "nodes": [
        {"id": "to", "type": "folder", "data": "dest"},
        {"id": "first", "type": "doc", "data": "doc"},
        {"id": "other", "type": "doc", "data": "doc"}]})], tools)
    with pytest.raises(ConflictError):
        await adapter.organize(Document("doc", "title", "text", REVISION), Change("folder", "first", "", "to"))
    assert not any(write for _, _, write in transport.calls)


async def test_tag_mutation_reads_before_and_after_and_never_retries():
    from affine_terminal.library import Change, verify_write
    tools = {**COMMUNITY_TOOLS, "add_tag_to_doc": tool("workspaceId", "docId", "tag"),
             "remove_tag_from_doc": tool("workspaceId", "docId", "tag")}
    page = {"docId": "doc", "exists": True, "revision": REVISION, "tags": []}
    adapter, transport = await backend([response(page), response(page), response({"success": True}),
                                        response(page), response(page)], tools)
    document = Document("doc", "title", "text", REVISION)
    change = Change("tag_add", "作業中")
    receipt = await adapter.organize(document, change)
    with pytest.raises(WriteUncertainError):
        await verify_write(adapter, document, receipt, change, adapter.workspace_id)
    assert [name for name, _, write in transport.calls if write] == ["add_tag_to_doc"]


@pytest.mark.asyncio
async def test_revision_unsupported_mutation_is_disabled():
    tools = deepcopy(COMMUNITY_TOOLS)
    del tools["append_markdown"]["inputSchema"]["properties"]["expectedRevision"]
    adapter, transport = await backend([], tools)
    assert adapter.capabilities.append is False
    with pytest.raises(AffineError):
        await adapter.append_document(Document("d", "t", "m", REVISION), "追加")
    assert transport.calls == []


@pytest.mark.asyncio
async def test_new_required_schema_argument_disables_unknown_write_contract():
    tools = deepcopy(COMMUNITY_TOOLS)
    tools["create_doc_from_markdown"]["inputSchema"]["required"].append("unrecognized")
    adapter, _ = await backend([], tools)
    assert not adapter.capabilities.create


@pytest.mark.asyncio
async def test_append_passes_revision_without_retrying_conflict():
    adapter, transport = await backend([response({"ok": False, "code": "STALE_DOCUMENT_REVISION"}, error=True)])
    with pytest.raises(ConflictError):
        await adapter.append_document(Document("doc", "title", "text", REVISION), "追記")
    assert len(transport.calls) == 1
    assert transport.calls[0] == ("append_markdown", {
        "workspaceId": "ws-1", "docId": "doc", "markdown": "追記", "strict": True,
        "expectedRevision": REVISION, "return": "full",
    }, True)


@pytest.mark.asyncio
async def test_partial_create_never_claims_success_or_retries():
    adapter, transport = await backend([response({"ok": True, "status": "partial", "docId": "already-created"})])
    with pytest.raises(WriteUncertainError, match="already-created"):
        await adapter.create_document("題名", "本文")
    assert len(transport.calls) == 1


@pytest.mark.asyncio
async def test_transport_error_does_not_expose_upstream_credential():
    adapter, _ = await backend([response({"ok": False, "error": "failed token=secret-123"}, error=True)])
    with pytest.raises(AffineError) as captured:
        await adapter.list_documents()
    assert "secret-123" not in str(captured.value)


@pytest.mark.asyncio
async def test_unknown_create_receipt_is_uncertain():
    adapter, _ = await backend([response({"docId": "d"})])
    with pytest.raises(WriteUncertainError):
        await adapter.create_document("title", "body")


@pytest.mark.asyncio
async def test_edit_uses_unique_block_and_keeps_native_edit_contract():
    adapter, transport = await backend([response({"updated": True, "blockId": "b1", "revision": "b" * 64})])
    document = Document("doc", "title", "before", REVISION, [
        {"id": "b1", "flavour": "affine:paragraph", "text": "期日は金曜です", "deltas": [{"insert": "期日は", "attributes": {"bold": True}}, {"insert": "金曜です"}]},
        {"id": "b2", "flavour": "affine:paragraph", "text": "別の段落"},
    ])
    receipt = await adapter.edit_text(document, "金曜", "月曜")
    assert receipt.doc_id == "doc"
    name, args, write = transport.calls[0]
    assert name == "edit_block_text" and write
    assert args["blockId"] == "b1"
    assert args["edits"] == [{"old_str": "金曜", "new_str": "月曜"}]
    assert "text" not in args


@pytest.mark.asyncio
async def test_nonunique_edit_is_rejected_before_mutation():
    adapter, transport = await backend([])
    document = Document("doc", "title", "", REVISION, [
        {"id": "b1", "flavour": "affine:paragraph", "text": "同じ文字"},
        {"id": "b2", "flavour": "affine:paragraph", "text": "同じ文字"},
    ])
    with pytest.raises(AffineError):
        await adapter.edit_text(document, "同じ", "違う")
    assert transport.calls == []


@pytest.mark.asyncio
async def test_overlapping_matches_are_not_a_unique_edit():
    adapter, transport = await backend([])
    document = Document("doc", "title", "", REVISION, [
        {"id": "b1", "flavour": "affine:paragraph", "text": "aaa"},
    ])
    with pytest.raises(AffineError):
        await adapter.edit_text(document, "aa", "b")
    assert transport.calls == []


@pytest.mark.asyncio
async def test_empty_write_response_has_uncertain_outcome():
    adapter, _ = await backend([{"content": []}])
    with pytest.raises(WriteUncertainError):
        await adapter.create_document("title", "body")


@pytest.mark.asyncio
async def test_partial_read_cannot_be_edited():
    adapter, transport = await backend([response({"exists": True, "title": "部分", "markdown": "一部",
        "revision": REVISION, "blocks": [], "blockCount": 0, "totalBlockCount": 20})])
    document = await adapter.read_document("d")
    assert document.truncated
    with pytest.raises(AffineError):
        await adapter.append_document(document, "追記")
    assert len(transport.calls) == 1


@pytest.mark.asyncio
async def test_empty_document_content_is_valid_if_exists():
    adapter, _ = await backend([response({"docId": "d", "title": "空白", "exists": True,
                                           "revision": REVISION, "blocks": [], "markdown": ""})])
    document = await adapter.read_document("d")
    assert document.markdown == "" and document.revision == REVISION


@pytest.mark.asyncio
async def test_document_cannot_be_mutated_after_workspace_switch():
    adapter, transport = await backend([
        response({"exists": True, "title": "A", "markdown": "m", "revision": REVISION, "blocks": []}),
        response({"items": [{"id": "ws-1", "name": "One"}, {"id": "ws-2", "name": "Two"}]}),
    ])
    document = await adapter.read_document("same-doc-id")
    await adapter.select_workspace("ws-2")
    with pytest.raises(AffineError, match="別ワークスペース"):
        await adapter.append_document(document, "追記")
    assert len(transport.calls) == 2


@pytest.mark.asyncio
async def test_demo_conflict_and_independent_instances():
    demo = DemoBackend()
    baseline = await demo.read_document("demo-daily")
    await demo.append_document(baseline, "追加メモ")
    with pytest.raises(ConflictError):
        await demo.rename_document(baseline, "古い読み取り結果")
    assert "追加メモ" in (await demo.read_document("demo-daily")).markdown
    assert "追加メモ" not in (await DemoBackend().read_document("demo-daily")).markdown
    assert demo.is_demo and "DEMO" in demo.label
