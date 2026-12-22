from dataclasses import replace

import pytest

from affine_terminal.demo import DemoBackend
from affine_terminal.models import AffineError, DocumentSummary, WriteUncertainError
from affine_terminal.library import Catalog, Change, search_all, verify_write


def test_folders_override_keywords_and_do_not_double_count():
    catalog = Catalog([
        {"id": "root", "type": "folder", "data": "業務"},
        {"id": "sub", "type": "folder", "parentId": "root", "data": "企画"},
        {"id": "link", "type": "doc", "data": "one", "parentId": "sub"},
        {"id": "loop", "type": "folder", "data": "循環", "parentId": "loop"},
    ])
    assert catalog.category(DocumentSummary("one", "会議")) == "業務 / 企画"
    assert catalog.category(DocumentSummary("two", "CROSS日報")).startswith("自動")
    assert catalog.category(DocumentSummary("three", "xyz")) == "未分類"
    assert "loop" not in catalog.folders


async def test_cross_workspace_search_does_not_change_context():
    backend = DemoBackend()
    results = []
    async for item in search_all(backend, await backend.workspaces(), "ノート"):
        results.append(item)
    assert any(hit.workspace.id == "demo-personal" and hit.matched for hit in results)
    assert backend.workspace_id == "demo-work"


async def test_block_edit_preserves_siblings_and_requires_exact_readback():
    backend = DemoBackend()
    doc = await backend.read_document("demo-daily")
    change = Change("block", doc.blocks[0]["id"], doc.blocks[0]["text"], "## 新見出し")
    receipt = await backend.organize(doc, change)
    after = await verify_write(backend, doc, receipt, change, backend.workspace_id)
    assert after.blocks[0]["text"] == change.new
    assert after.blocks[1:] == doc.blocks[1:]
    with pytest.raises(WriteUncertainError):
        await verify_write(backend, doc, receipt, replace(change, new="不一致"), backend.workspace_id)
    with pytest.raises(AffineError):
        await backend.organize(doc, change)
