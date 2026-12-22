from dataclasses import replace

import pytest

from affine_terminal.body import native_links, plan_body
from affine_terminal.models import AffineError, Document, WriteUncertainError
from test_backend import COMMUNITY_TOOLS, REVISION, backend, response, tool


def sample():
    rows = [
        {"id": "note", "flavour": "affine:note", "childIds": ["heading", "task", "para", "end"]},
        {"id": "heading", "flavour": "affine:paragraph", "type": "h2", "text": "議題"},
        {"id": "task", "flavour": "affine:list", "type": "todo", "text": "確認", "checked": False},
        {"id": "para", "flavour": "affine:paragraph", "text": "金曜まで"},
        {"id": "end", "flavour": "affine:paragraph", "text": "詳細", "deltas": [
            {"insert": "詳細", "attributes": {"bold": True}}]},
    ]
    for row in rows[1:]:
        row.update(parentId="note", childIds=[])
    return Document("doc", "会議", "## 議題\n\n- [ ] 確認\n\n金曜まで\n\n**詳細**", REVISION, rows)


def test_batch_preserves_ids_and_todo_state():
    doc = sample()
    plan = plan_body(doc, doc.markdown.replace("金曜", "火曜").replace("[ ]", "[x]"))
    assert plan.tool == "update_blocks"
    assert plan.args["updates"] == [{"blockId": "task", "checked": True}, {"blockId": "para", "text": "火曜まで"}]


def test_local_workspace_link_deltas_only():
    source = "次は[計画](/workspace/team/doc)です"
    assert native_links(source, "team") == [
        {"insert": "次は"}, {"insert": " ", "attributes": {"reference": {"type": "LinkedPage", "pageId": "doc"}}},
        {"insert": "です"},
    ]
    assert native_links(source, "other") == source


def test_fenced_code_and_multiline_text_target_only_the_owned_block():
    text = "print(1)\nprint(2)"
    doc = Document("doc", "title", "```py\n" + text + "\n```", REVISION, [
        {"id": "code", "flavour": "affine:code", "text": text},
        {"id": "different", "flavour": "affine:paragraph", "text": "print(1)"},
    ])
    plan = plan_body(doc, doc.markdown.replace("print(1)", "print(3)"))
    assert plan.args["updates"] == [{"blockId": "code", "text": "print(3)\nprint(2)"}]
    doc.blocks[0]["linkedDocIds"] = ["linked"]
    with pytest.raises(AffineError):
        plan_body(doc, doc.markdown.replace("print(1)", "print(3)"))


def test_guarded_deletion_and_insertion():
    doc = sample()
    plan = plan_body(doc, doc.markdown.replace("金曜まで\n\n", ""))
    assert plan.review and plan.args == {"blockId": "para", "deleteChildren": False, "pruneConnectors": False}
    plan = plan_body(doc, doc.markdown.replace("金曜まで", "連絡\n\n金曜まで"))
    assert plan.args["placement"] == {"parentId": "note", "beforeBlockId": "para"}
    doc.blocks[3]["childIds"] = ["hidden"]
    with pytest.raises(AffineError):
        plan_body(doc, doc.markdown.replace("金曜まで\n\n", ""))


def test_unsafe_edits_never_compiled():
    doc = sample()
    doc.blocks[4]["deltas"][0]["attributes"]["color"] = "red"
    for value in [doc.markdown.replace("詳細", "改"), "", doc.markdown.replace("議題", "A").replace("金曜まで", ""),
                  doc.markdown.replace("金曜まで", "金曜まで\n\n新規").replace("確認", "提出")]:
        with pytest.raises(AffineError):
            plan_body(doc, value)
    with pytest.raises(AffineError):
        plan_body(replace(doc, truncated=True), doc.markdown.replace("金曜", "土曜"))
    doc.blocks[3]["linkedDocIds"] = ["else"]
    with pytest.raises(AffineError):
        plan_body(doc, doc.markdown.replace("金曜", "木曜"))


async def test_native_batch_one_call_and_verified_readback():
    doc = sample()
    updated = doc.markdown.replace("金", "火")
    tools = {**COMMUNITY_TOOLS, "update_blocks": tool("workspaceId", "docId", "expectedRevision", "updates", "return")}
    def read(markdown, revision, text):
        blocks = [dict(block, text=text) if block["id"] == "para" else block for block in doc.blocks]
        return response(dict(docId="doc", exists=True, markdown=markdown, revision=revision, blocks=blocks))
    before = read(doc.markdown, REVISION, "金曜まで")
    revision = "b" * 64
    saved = response({"ok": True, "revision": revision, "blockIds": ["para"]})
    for after in [before, read(updated, revision, "火曜まで")]:
        adapter, transport = await backend([before, saved, after], tools)
        current = await adapter.read_document("doc")
        if after is before:
            with pytest.raises(WriteUncertainError):
                await adapter.save_body(current, updated)
        else:
            assert (await adapter.save_body(current, updated)).doc_id == "doc"
        assert [name for name, args, write in transport.calls if write] == ["update_blocks"]
        assert transport.calls[1][1]["expectedRevision"] == REVISION
