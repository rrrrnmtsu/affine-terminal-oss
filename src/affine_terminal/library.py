"""Workspace catalog, scoped full-text search, and write verification."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from difflib import unified_diff
import re
from typing import AsyncIterator

from .models import AffineError, Document, DocumentSummary, Workspace, WriteReceipt, WriteUncertainError


RULES = (
    ("会議・議事録", r"会議|議事|定例|mtg|ミーティング|打合"),
    ("数字・日報", r"日報|週報|月報|売上|売上高|集計|レビュー|損益|予実"),
    ("経理・契約", r"経理|請求|支払|freee|契約|法務"),
    ("人事・採用", r"人事|採用|面談|シフト"),
    ("企画・営業", r"企画|集客|SNS|営業|顧客|イベント"),
    ("CROSS・店舗", r"CROSS|店舗|VIP"),
    ("開発・AI", r"Hermes|\bAI\b|MCP|開発|設計|仕様|VPS|自動化"),
    ("タスク・手順", r"TODO|タスク|計画|手順|マニュアル"),
)


class Catalog:
    def __init__(self, nodes: list[dict], labels: dict[str, str] | None = None):
        self.labels = labels or {}
        folders = {node["id"]: node for node in nodes if node.get("type") == "folder"}
        self.folders: dict[str, str] = {}
        self.links: dict[str, list[dict]] = {}
        for key in folders:
            current = key
            path = []
            seen = set()
            while current in folders and current not in seen:
                seen.add(current)
                path.append(folders[current]["data"] or "無題")
                current = folders[current].get("parentId")
            if not current:
                self.folders[key] = " / ".join(reversed(path))
        for node in nodes:
            if node.get("type") == "doc":
                self.links.setdefault(node["data"], []).append(node)

    def category(self, page: DocumentSummary) -> str:
        if page.id in self.labels:
            return "手動 · " + self.labels[page.id]
        paths = {self.folders[link["parentId"]] for link in self.links.get(page.id, [])
                 if link.get("parentId") in self.folders}
        if paths:
            return min(paths, key=lambda path: (-path.count(" / "), path))
        for name, pattern in RULES:
            if re.search(pattern, page.title, re.IGNORECASE):
                return "自動 · " + name
        return "未分類"


async def enumerate_pages(backend) -> AsyncIterator[DocumentSummary]:
    cursor = None
    visited = set()
    emitted = set()
    while True:
        page = await backend.list_documents("", cursor)
        for item in page.items:
            if item.id not in emitted:
                emitted.add(item.id)
                yield item
        cursor = page.next_cursor
        if not cursor:
            return
        if cursor in visited:
            raise AffineError("一覧のカーソルが循環したため中止しました。")
        visited.add(cursor)


@dataclass(frozen=True)
class SearchHit:
    workspace: Workspace
    page: DocumentSummary
    matched: bool
    incomplete: bool = False


async def search_all(backend, spaces: list[Workspace], query: str) -> AsyncIterator[SearchHit]:
    if not query.strip() or len(query) > 1000:
        raise AffineError("検索語は1〜1000文字で入力してください。")
    for workspace in spaces:
        client = backend.scoped(workspace.id)
        async def match(page: DocumentSummary) -> SearchHit:
            try:
                matched, partial = await client.matches_body(page.id, query)
                return SearchHit(workspace, page, matched, partial)
            except AffineError:
                return SearchHit(workspace, page, False, True)

        batch = []
        try:
            async for page in enumerate_pages(client):
                batch.append(page)
                if len(batch) == 3:
                    for hit in await asyncio.gather(*(match(item) for item in batch)):
                        yield hit
                    batch.clear()
        except AffineError:
            yield SearchHit(workspace, DocumentSummary("", ""), False, True)
        for page in batch:
            yield await match(page)


@dataclass(frozen=True)
class Change:
    mode: str
    key: str = ""
    old: str = ""
    new: str = ""

    def preview(self) -> str:
        before = self.old.splitlines(keepends=True)
        after = self.new.splitlines(keepends=True)
        lines = unified_diff(before, after, fromfile="変更前", tofile="変更後", lineterm="")
        return "\n".join(line.rstrip("\n") for line in lines) or "変更なし"


def editable_blocks(document: Document) -> list[dict]:
    return [block for block in document.blocks
            if block.get("flavour") in {"affine:paragraph", "affine:list", "affine:code"}
            and block.get("id") and isinstance(block.get("text"), str) and block["text"]
            and not block.get("linkedDocIds")
            and not any(delta.get("attributes") for delta in block.get("deltas") or [] if isinstance(delta, dict))]


def parent_of(entries: list[DocumentSummary], doc_id: str) -> str:
    chain = []
    parents = []
    for item in entries:
        chain = chain[:item.depth]
        if item.id == doc_id:
            parents.append(chain[-1] if chain else "")
        chain.append(item.id)
    if len(parents) != 1:
        raise AffineError("現在の親ページを一意に特定できません。")
    return parents[0]


def check_parent(entries: list[DocumentSummary], doc_id: str, change: Change) -> None:
    if parent_of(entries, doc_id) != change.old or change.new == change.old:
        raise AffineError("移動元が変わったか、同じ親ページです。")
    current = change.new
    seen = {doc_id}
    while current:
        if current in seen:
            raise AffineError("自分自身・子孫には移動できません。")
        seen.add(current)
        current = parent_of(entries, current)


async def verify_write(backend, before: Document | None, receipt: WriteReceipt,
                       change: Change, workspace: str) -> Document:
    try:
        if workspace != backend.workspace_id or not receipt.doc_id or (before and before.id != receipt.doc_id):
            raise ValueError
        after = await backend.read_document(receipt.doc_id)
        if after.id != receipt.doc_id or after.truncated or workspace != backend.workspace_id:
            raise ValueError
        mode = change.mode
        if mode == "create":
            valid = after.title == change.key and after.markdown.strip() == change.new.strip()
        elif mode == "append":
            valid = after.markdown.strip() == (before.markdown.rstrip() + "\n\n" + change.new).strip()
            if before.blocks and not backend.is_demo:
                from .body import BodyPlan, reflected
                valid = reflected(after, before.markdown.rstrip() + "\n\n" + change.new,
                                  BodyPlan("append_markdown", {}, True), before)
        elif mode == "rename":
            valid = after.title == change.new
        elif mode == "edit":
            if change.old and before.markdown.count(change.old) == 1:
                valid = after.markdown == before.markdown.replace(change.old, change.new, 1)
            else:
                valid = False
        elif mode == "block":
            valid = any(block.get("id") == change.key and block.get("text") == change.new for block in after.blocks)
        elif mode in {"tag_add", "tag_remove"}:
            valid = (change.key in await backend.page_tags(after.id)) == (mode == "tag_add")
        elif mode == "parent":
            valid = parent_of(await backend.workspace_tree(), after.id) == change.new
        elif mode == "folder":
            links = Catalog(await backend.organize_nodes()).links.get(after.id, [])
            valid = any(node["id"] == change.key and (node.get("parentId") or "") == change.new for node in links)
        else:
            valid = False
        if valid and backend.workspace_id == workspace:
            return after
    except Exception:
        pass
    raise WriteUncertainError("保存応答あり・反映未確認。変換差や通信失敗の可能性があります。再送しないでください。")
