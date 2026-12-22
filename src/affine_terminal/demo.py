"""An explicitly labelled, deterministic in-memory demo. No external calls."""
from __future__ import annotations

from copy import copy, deepcopy
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import uuid
from typing import Any

from .library import Change, check_parent
from .models import AffineError, Capabilities, ConflictError, Document, DocumentSummary, Page, Workspace, WriteReceipt


class DemoBackend:
    is_demo = True
    label = "DEMO · AFFiNE Terminal"
    capabilities = Capabilities(
        list_documents=True, search=True, create=True, append=True,
        edit_text=True, rename=True, workspace_switch=True, tree=True,
        full_text=True, folders=True, tags=True, move_folder=True, move_parent=True, batch=True, create_in_folder=True,
        search_description="タイトル検索（デモ）",
        detail="デモ用の架空データです。変更はメモリ内だけに保存し、終了すると破棄します。",
    )

    def __init__(self) -> None:
        self.workspace_id = "demo-work"
        self.boards = {}
        self.parents = {"demo-meeting": "demo-daily"}
        self.folders = {"demo-daily": "ops", "demo-meeting": "ops", "demo-project": "dev"}
        self.tags: dict[str, list[str]] = {}
        self._workspaces = [Workspace("demo-work", "チーム業務 · DEMO"), Workspace("demo-personal", "個人ノート · DEMO"),
                            Workspace("demo-hermes", "Hermes 成果物")]
        self._documents: dict[str, dict[str, dict[str, Any]]] = {workspace.id: {} for workspace in self._workspaces}
        self._seed("demo-hermes", "demo-report", "週報サンプル", "## 今週のまとめ\n\nデモ用の架空の成果物です。")
        self._seed("demo-work", "demo-daily", "日次レビュー", "## 今日の確認\n\n- [ ] 予定と担当を確認する\n- [ ] 数値の差分を確認する\n- [ ] 明日の申し送りをまとめる\n\n## メモ\n\n未解決の課題は、担当者と期限を1行ずつ記録する。")
        self._seed("demo-work", "demo-meeting", "会議メモ", "## 議題\n\n問い合わせ対応の標準化。\n\n## 決定事項\n\n回答テンプレートの初版を金曜までに作成する。\n\n## 次のアクション\n\n- [ ] よくある質問を5件集める\n- [ ] 回答内容をレビューする")
        self._seed("demo-work", "demo-project", "プロジェクト計画", "## 目的\n\n週次の集計作業を短縮する。\n\n## 成功条件\n\n集計に必要な時間を30分以内にする。\n\n## 進行\n\n| 工程 | 状態 |\n| --- | --- |\n| 現状確認 | 完了 |\n| 試作 | 実施中 |\n| 検証 | 未着手 |")
        self._seed("demo-personal", "demo-ideas", "アイデアノート", "## 試したいこと\n\nキーボードだけでノートを検索し、必要な箇所に追記する。\n\n## 習慣\n\n毎日の終わりに、翌日の最初の作業を1つ決める。")

    async def initialize(self) -> None:
        return None

    def _seed(self, workspace: str, doc_id: str, title: str, markdown: str) -> None:
        self._documents[workspace][doc_id] = {"title": title, "markdown": markdown, "version": 1,
                                               "updated": datetime.now(timezone.utc).isoformat()}

    @staticmethod
    def _revision(record: dict[str, Any]) -> str:
        return hashlib.sha256(json.dumps(record, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    def _record(self, doc_id: str) -> dict[str, Any]:
        try:
            return self._documents[self.workspace_id][doc_id]
        except KeyError as exc:
            raise AffineError("デモのページが見つかりません。") from exc

    def _check(self, document: Document) -> dict[str, Any]:
        record = self._record(document.id)
        if self._revision(record) != document.revision:
            raise ConflictError("読み込み後に本文が変更されました。再読込してから編集してください。")
        return record

    @staticmethod
    def _touch(record: dict[str, Any]) -> None:
        record["version"] += 1
        record["updated"] = datetime.now(timezone.utc).isoformat()

    async def workspaces(self) -> list[Workspace]:
        return list(self._workspaces)

    async def select_workspace(self, workspace_id: str) -> None:
        if workspace_id not in self._documents:
            raise AffineError("デモのワークスペースが見つかりません。")
        self.workspace_id = workspace_id

    def scoped(self, workspace: str) -> DemoBackend:
        client = copy(self)
        client.workspace_id = workspace
        return client

    async def matches_body(self, doc_id: str, query: str) -> tuple[bool, bool]:
        return query.casefold() in self._record(doc_id)["markdown"].casefold(), False

    async def organize_nodes(self) -> list[dict]:
        return [{"id": "ops", "data": "運営", "type": "folder"}, {"id": "dev", "data": "開発", "type": "folder"}] + [
            {"id": key, "data": key, "type": "doc", "parentId": self.folders.get(key)}
            for key in self._documents[self.workspace_id]]

    async def page_tags(self, doc_id: str) -> list[str]:
        return self.tags.get(doc_id, []).copy()

    async def organize(self, document: Document, change: Change) -> WriteReceipt:
        row = self._check(document)
        if change.mode == "block":
            parts = row["markdown"].split("\n\n")
            index = int(change.key.rsplit("-", 1)[1])
            if parts[index] != change.old or not change.new.strip():
                raise AffineError("ブロックを確認してください。")
            parts[index] = change.new
            row["markdown"] = "\n\n".join(parts)
        elif change.mode == "folder":
            self.folders[document.id] = change.new
        elif change.mode == "parent":
            check_parent(await self.workspace_tree(), document.id, change)
            self.parents[document.id] = change.new
        elif change.mode == "tag_add":
            self.tags.setdefault(document.id, []).append(change.key)
        elif change.mode == "tag_remove":
            self.tags[document.id].remove(change.key)
        else:
            raise AffineError("未対応の操作です。")
        self._touch(row)
        return WriteReceipt(document.id, "デモを更新しました。")

    async def workspace_tree(self) -> list[DocumentSummary]:
        entries = []
        def visit(parent: str | None, depth: int) -> None:
            for key, row in self._documents[self.workspace_id].items():
                if self.parents.get(key) == parent:
                    entries.append(DocumentSummary(key, row["title"], depth=depth))
                    visit(key, depth + 1)
        visit(None, 0)
        return entries

    async def list_documents(self, query: str = "", cursor: str | None = None) -> Page:
        query = query.strip().casefold()
        matches = [DocumentSummary(doc_id, row["title"], row["updated"], row["markdown"][:100])
                   for doc_id, row in self._documents[self.workspace_id].items()
                   if not query or query in row["title"].casefold()]
        try:
            offset = int(cursor or 0)
        except ValueError as exc:
            raise AffineError("デモのページ位置が無効です。") from exc
        if offset < 0:
            raise AffineError("デモのページ位置が無効です。")
        items = matches[offset:offset + 100]
        next_cursor = str(offset + 100) if len(matches) > offset + 100 else None
        return Page(items, next_cursor, len(matches), "架空のデモデータ。変更は終了時に破棄されます。")

    async def read_document(self, doc_id: str) -> Document:
        row = self._record(doc_id)
        blocks = [{"id": f"{doc_id}-block-{index}", "flavour": "affine:paragraph",
                   "type": "text", "text": part, "deltas": [{"insert": part}]}
                  for index, part in enumerate(row["markdown"].split("\n\n")) if part]
        return Document(doc_id, row["title"], row["markdown"], self._revision(row), deepcopy(blocks))

    async def save_body(self, document: Document, markdown: str) -> WriteReceipt:
        row = self._check(document)
        if not markdown.strip():
            raise AffineError("本文を入力してください。")
        row["markdown"] = markdown
        self._touch(row)
        return WriteReceipt(document.id, "デモの本文を更新しました。", verified=await self.read_document(document.id))

    async def create_document(self, title: str, markdown: str, *, folder: str = "") -> WriteReceipt:
        if not title.strip() or not markdown.strip():
            raise AffineError("タイトルと本文を入力してください。")
        doc_id = "demo-" + uuid.uuid4().hex[:12]
        self._seed(self.workspace_id, doc_id, title.strip(), markdown)
        if folder:
            self.folders[doc_id] = folder
        return WriteReceipt(doc_id, "デモ内にページを作成しました。", ("デモの変更は終了すると破棄されます。",))

    async def append_document(self, document: Document, markdown: str) -> WriteReceipt:
        row = self._check(document)
        if not markdown.strip():
            raise AffineError("追記する本文を入力してください。")
        row["markdown"] = row["markdown"].rstrip() + "\n\n" + markdown
        self._touch(row)
        return WriteReceipt(document.id, "デモ内で本文を追記しました。")

    async def edit_text(self, document: Document, old: str, new: str) -> WriteReceipt:
        row = self._check(document)
        if not old or row["markdown"].count(old) != 1:
            raise AffineError("置換前の文字列は本文内で1か所だけに一致させてください。")
        if old == new:
            raise AffineError("置換前と置換後が同じです。")
        row["markdown"] = row["markdown"].replace(old, new, 1)
        self._touch(row)
        return WriteReceipt(document.id, "デモ内で文字列を置換しました。")

    async def rename_document(self, document: Document, title: str) -> WriteReceipt:
        row = self._check(document)
        if not title.strip():
            raise AffineError("タイトルを入力してください。")
        row["title"] = title.strip()
        self._touch(row)
        return WriteReceipt(document.id, "デモ内でタイトルを変更しました。")

    def document_url(self, doc_id: str) -> str:
        return ""

    async def diagnostics(self) -> dict[str, Any]:
        return {"mode": "DEMO", "network": "使用しません", "workspace_id": self.workspace_id,
                "persistence": "メモリ内のみ。終了すると破棄", "capabilities": asdict(self.capabilities)}
