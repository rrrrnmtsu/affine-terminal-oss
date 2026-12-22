"""AFFiNE MCP adapters. Contracts are selected from the live tool schemas.

The official AFFiNE MCP is workspace scoped and currently read-only here.
The community bridge supports native-block authoring with revision preconditions.
No mutation is retried and no whole-document Markdown replacement is performed.
"""
from __future__ import annotations

from copy import copy
from dataclasses import asdict
import json
import re
import weakref
from typing import Any
from urllib.parse import quote, urlsplit

from .body import native_links, plan_body, reflected
from .library import Catalog, Change, check_parent, editable_blocks
from .models import (
    AffineError, Capabilities, ConflictError, Document, DocumentSummary,
    Page, Workspace, WriteReceipt, WriteUncertainError,
)


def clean_text(value: Any) -> str:
    """Keep normal text while dropping terminal control characters."""
    text = str(value or "")
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)


def content_text(result: dict[str, Any]) -> str:
    return "\n".join(
        item["text"] for item in result.get("content", [])
        if isinstance(item, dict) and item.get("type") == "text"
        and isinstance(item.get("text"), str)
    )


def decode_result(result: dict[str, Any]) -> Any:
    """Decode structured tool results, never call this on official document text."""
    structured = result.get("structuredContent", result.get("structured_content"))
    if isinstance(structured, dict):
        return structured
    value = content_text(result)
    if not value:
        raise AffineError("MCPから読める応答がありません。接続診断を確認してください。")
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return {"text": value}


_ERRORS = {
    "auth_required": "AFFiNEのログインが必要です。認証を更新して再接続してください。",
    "access_denied": "このアカウントには操作権限がありません。",
    "workspace_required": "ワークスペースを選択してください。",
    "workspace_root_unavailable": "ワークスペースの内容を取得できませんでした。空とは判断できません。",
    "rate_limited": "サーバーの要求回数制限に達しました。時間を置いて再読込してください。",
    "upstream_unavailable": "AFFiNEに接続できませんでした。接続診断を確認してください。",
    "sync_version_unsupported": "このAFFiNE同期バージョンは接続層に対応していません。",
    "sync_version_rejected": "AFFiNEの同期バージョンが拒否されました。",
    "sync_protocol_mismatch": "AFFiNEの同期プロトコルが一致しません。",
    "WORKSPACE_SYNC_UNAVAILABLE": "ワークスペースと接続層の同期方式が一致しません。",
    "invalid_arguments": "接続先のツール仕様と入力が一致しません。接続診断を確認してください。",
}


def ensure_success(result: dict[str, Any], payload: Any, *, write: bool = False) -> None:
    data = payload if isinstance(payload, dict) else {}
    code = str(data.get("code", ""))
    cause = str(data.get("causeCode", ""))
    status = str(data.get("status", ""))
    if code == "STALE_DOCUMENT_REVISION":
        raise ConflictError("読み込み後に本文が変更されました。再読込し、変更内容を確認してください。")
    if write and (status in {"partial", "incomplete"} or data.get("requiresManualRepair") is True):
        doc_id = clean_text(data.get("docId", ""))[:128]
        suffix = f" 対象ID: {doc_id}" if doc_id else ""
        raise WriteUncertainError("一部だけ反映された可能性があります。再送せず対象を再読込してください。" + suffix)
    failed = result.get("isError") is True or result.get("is_error") is True
    failed = failed or data.get("ok") is False or data.get("success") is False
    failed = failed or status in {"failed", "not_applied"}
    if failed:
        if write and (code in {"upstream_unavailable", "rate_limited", "doc_create_incomplete"}
                      or cause in {"upstream_unavailable", "rate_limited"}):
            raise WriteUncertainError("書き込みの成否を確認できません。再送せず対象を再読込してください。")
        message = _ERRORS.get(code) or _ERRORS.get(cause)
        if message is None:
            # Do not reflect upstream error text: it can contain credential-bearing URLs.
            message = "AFFiNEが操作を完了できませんでした。接続・権限・サーバーの互換性を確認してください。"
        if write:
            message += " 再送前に反映状況を確認してください。"
        raise AffineError(message)


class MCPBackend:
    is_demo = False

    def __init__(self, transport: Any, workspace_id: str = "", server_url: str = "", label: str = "AFFiNE"):
        self.transport = transport
        self.workspace_id = workspace_id
        self.server_url = server_url.rstrip("/")
        self.label = label
        self.capabilities = Capabilities()
        self.family = "unknown"
        self._workspace_names: dict[str, str] = {}
        self._document_origins: dict[int, tuple[weakref.ReferenceType[Document], str]] = {}

    def _properties(self, name: str) -> dict[str, Any]:
        tool = self.transport.tools.get(name, {})
        schema = tool.get("inputSchema", tool.get("input_schema", {}))
        return schema.get("properties", {}) if isinstance(schema, dict) else {}

    def _supports(self, name: str, essential: set[str], allowed: set[str] | None = None) -> bool:
        tool = self.transport.tools.get(name)
        if not isinstance(tool, dict):
            return False
        schema = tool.get("inputSchema", tool.get("input_schema", {}))
        if not isinstance(schema, dict):
            return False
        props = schema.get("properties", {})
        if not isinstance(props, dict) or not essential.issubset(props):
            return False
        required = schema.get("required", [])
        if not isinstance(required, list):
            return False
        return set(required).issubset(allowed if allowed is not None else essential)

    def _arguments(self, name: str, values: dict[str, Any]) -> dict[str, Any]:
        props = self._properties(name)
        return {key: value for key, value in values.items() if key in props and value is not None}

    async def initialize(self) -> None:
        if self._supports("read_doc", {"docId"}, {"workspaceId", "docId", "view", "includeMarkdown"}):
            self.family = "community"
            revision_ops = {
                "append_markdown": {"workspaceId", "docId", "markdown", "strict", "expectedRevision", "return"},
                "edit_block_text": {"workspaceId", "docId", "blockId", "edits", "expectedRevision"},
                "update_doc_title": {"workspaceId", "docId", "title", "expectedRevision"},
            }
            self.capabilities = Capabilities(
                list_documents=self._supports("list_docs", {"first"}, {"workspaceId", "first", "after"}),
                tree=self._supports("list_workspace_tree", {"workspaceId"}),
                folders=self._supports("list_organize_nodes", {"workspaceId"}),
                move_folder=self._supports("move_organize_node", {"workspaceId", "nodeId", "parentId"}),
                move_parent=self._supports("move_doc", {"workspaceId", "docId", "toParentDocId", "fromParentDocId"}),
                tags="workspaceId" in self._properties("read_doc") and all(self._supports(name, {"workspaceId", "docId", "tag"})
                         for name in ("add_tag_to_doc", "remove_tag_from_doc")),
                full_text="workspaceId" in self._properties("list_docs") and "workspaceId" in self._properties("read_doc"),
                batch=self._supports("update_blocks", {"workspaceId", "docId", "updates", "expectedRevision"}),
                create_in_folder=self._supports("create_doc_from_markdown", {"workspaceId", "title", "markdown", "strict", "folderId"}),
                search=self._supports("search_docs", {"query"}, {"workspaceId", "query", "limit", "offset", "view"}),
                create=self._supports("create_doc_from_markdown", {"title", "markdown"}, {"workspaceId", "title", "markdown", "strict"}),
                append=self._supports("append_markdown", {"docId", "markdown", "expectedRevision"}, revision_ops["append_markdown"]),
                edit_text=self._supports("edit_block_text", {"docId", "blockId", "edits", "expectedRevision"}, revision_ops["edit_block_text"]),
                rename=self._supports("update_doc_title", {"docId", "title", "expectedRevision"}, revision_ops["update_doc_title"]),
                workspace_switch=self._supports("list_workspaces", set(), {"includeProfile"})
                and "workspaceId" in self._properties("read_doc"),
                search_description="タイトル検索",
                detail="コミュニティMCP。既存本文の変更はrevision対応ツールだけ有効です。ブラウザとの完全な排他制御はありません。",
            )
        elif self._supports("read_document", {"docId"}):
            self.family = "official"
            self.capabilities = Capabilities(
                search=self._supports("doc_search", {"query"}, {"query", "limit"}),
                search_description="本文検索（最大20件の抜粋）",
                detail="AFFiNE公式MCP。ワークスペース固定の検索・閲覧に対応します。",
            )
        else:
            raise AffineError("対応するAFFiNE読取ツールが見つかりません。公式MCPまたはaffine-mcp-serverの接続先を指定してください。")

    async def _call(self, name: str, args: dict[str, Any], *, write: bool = False) -> Any:
        result = await self.transport.call(name, self._arguments(name, args), write=write)
        try:
            payload = decode_result(result)
        except AffineError as exc:
            if write:
                raise WriteUncertainError("書き込み応答を読み取れません。再送せず対象を確認してください。") from exc
            raise
        ensure_success(result, payload, write=write)
        return payload

    def _require_workspace(self) -> str:
        if not self.workspace_id:
            raise AffineError("最初にワークスペースを選択してください。")
        return self.workspace_id

    async def workspaces(self) -> list[Workspace]:
        if self.family == "official":
            return [Workspace(self.workspace_id or "fixed", "接続先ワークスペース（固定）")]
        if not self._supports("list_workspaces", set(), {"includeProfile"}):
            if self.workspace_id:
                return [Workspace(self.workspace_id, self.workspace_id)]
            raise AffineError("この接続では一覧を取得できません。Workspace IDを設定してください。")
        payload = await self._call("list_workspaces", {"includeProfile": True})
        rows = payload.get("items", payload.get("workspaces", [])) if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            raise AffineError("ワークスペース一覧の応答形式に対応していません。")
        result = [Workspace(str(row["id"]), clean_text(row.get("name") or row["id"]))
                  for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)]
        self._workspace_names = {workspace.id: workspace.name for workspace in result}
        if not self.workspace_id and len(result) == 1:
            self.workspace_id = result[0].id
        return result

    async def select_workspace(self, workspace_id: str) -> None:
        if self.family == "official":
            if workspace_id not in {self.workspace_id, "fixed"}:
                raise AffineError("公式MCPのワークスペースは接続URLに固定されています。")
            return
        if not self.capabilities.workspace_switch:
            if workspace_id != self.workspace_id:
                raise AffineError("この接続ではワークスペースを切り替えられません。")
            return
        if workspace_id not in self._workspace_names:
            await self.workspaces()
        if workspace_id not in self._workspace_names:
            raise AffineError("選択したワークスペースへのアクセスを確認できません。")
        self.workspace_id = workspace_id

    @staticmethod
    def _summary(row: dict[str, Any]) -> DocumentSummary | None:
        doc_id = row.get("id", row.get("docId", row.get("doc_id")))
        if not isinstance(doc_id, str) or not doc_id or row.get("inTrash") is True:
            return None
        return DocumentSummary(doc_id, clean_text(row.get("title") or "無題"),
                               clean_text(row.get("updatedAt", "")),
                               clean_text(row.get("summary", row.get("excerpt", ""))))

    def scoped(self, workspace: str) -> MCPBackend:
        if not self.capabilities.full_text or (workspace != self.workspace_id and workspace not in self._workspace_names):
            raise AffineError("未確認のワークスペースです。")
        client = copy(self)
        client.workspace_id = workspace
        client._document_origins = {}
        return client

    async def revision_matches(self, doc_id: str, revision: str) -> bool:
        if not revision or not self._supports("get_doc_revision", {"workspaceId", "docId"}):
            return False
        workspace = self._require_workspace()
        data = await self._call("get_doc_revision", {"workspaceId": workspace, "docId": doc_id})
        return (isinstance(data, dict) and data.get("docId") == doc_id and data.get("revision") == revision
                and data.get("workspaceId", workspace) == workspace and self.workspace_id == workspace)

    async def matches_body(self, doc_id: str, query: str) -> tuple[bool, bool]:
        if self._supports("find_blocks", {"workspaceId", "docId", "query", "limit"}):
            data = await self._call("find_blocks", {"workspaceId": self._require_workspace(), "docId": doc_id,
                                                   "query": query, "limit": 1})
            if not isinstance(data, dict) or not isinstance(data.get("blocks"), list):
                raise AffineError("本文検索の応答が不正です。")
            return bool(data["blocks"]), False
        document = await self.read_document(doc_id)
        return query.casefold() in document.markdown.casefold(), document.truncated

    async def organize_nodes(self) -> list[dict]:
        workspace = self._require_workspace()
        if not self.capabilities.folders:
            return []
        data = await self._call("list_organize_nodes", {"workspaceId": workspace})
        if not isinstance(data, dict) or data.get("workspaceId") != workspace or not isinstance(data.get("nodes"), list):
            raise AffineError("フォルダ情報の取得に失敗しました。")
        return [node for node in data["nodes"] if isinstance(node, dict) and isinstance(node.get("id"), str)
                and isinstance(node.get("data"), str) and isinstance(node.get("parentId") or "", str)]

    async def page_tags(self, doc_id: str) -> list[str]:
        data = await self._call("read_doc", {"workspaceId": self._require_workspace(), "docId": doc_id,
                                             "view": "full", "includeMarkdown": False})
        if not isinstance(data, dict) or data.get("docId") != doc_id or not isinstance(data.get("tags"), list):
            raise AffineError("タグを確認できません。")
        tags = [item.get("name") if isinstance(item, dict) else item for item in data["tags"]]
        if not all(isinstance(tag, str) and tag for tag in tags):
            raise AffineError("タグの形式を確認できません。")
        return tags

    async def organize(self, document: Document, change: Change) -> WriteReceipt:
        mode = change.mode
        capability = {"tag_add": "tags", "tag_remove": "tags", "folder": "move_folder",
                      "parent": "move_parent", "block": "edit_text"}.get(mode)
        if not capability:
            raise AffineError("対象の操作に対応していません。")
        self._check_write(capability, document)
        workspace = self._require_workspace()
        args = {"workspaceId": workspace, "docId": document.id}
        if mode == "block":
            if not any(block["id"] == change.key and block["text"] == change.old for block in editable_blocks(document)):
                raise AffineError("編集可能なブロックを選択してください。")
            if not change.new.strip() or change.new == change.old:
                raise AffineError("本文を変更してください。空のブロックにはできません。")
            tool = "edit_block_text"
            args.update(blockId=change.key, edits=[{"old_str": change.old, "new_str": change.new}],
                        expectedRevision=document.revision)
        elif mode in {"tag_add", "tag_remove"}:
            if not change.key.strip() or len(change.key) > 100 or clean_text(change.key) != change.key:
                raise AffineError("タグ名を確認してください。")
            if (change.key in await self.page_tags(document.id)) != (mode == "tag_remove"):
                raise ConflictError("タグの状態が変わっています。")
            tool = "add_tag_to_doc" if mode == "tag_add" else "remove_tag_from_doc"
            args.update(tag=change.key)
        elif mode == "parent":
            check_parent(await self.workspace_tree(), document.id, change)
            tool = "move_doc"
            args.update(toParentDocId=change.new)
            if change.old:
                args.update(fromParentDocId=change.old)
        else:
            catalog = Catalog(await self.organize_nodes())
            links = catalog.links.get(document.id, [])
            if (change.new not in catalog.folders or len(links) != 1 or links[0]["id"] != change.key
                    or (links[0].get("parentId") or "") != change.old or change.old == change.new):
                raise ConflictError("フォルダの移動元と移動先を一意に確認できません。")
            tool = "move_organize_node"
            args = {"workspaceId": workspace, "nodeId": change.key, "parentId": change.new}
        if mode != "block":
            latest = await self.read_document(document.id)
            if latest.revision != document.revision or latest.truncated:
                raise ConflictError("対象ページが変わりました。再読込してください。")
        if not set(args).issubset(self._properties(tool)):
            raise AffineError("対象ワークスペースと引数を指定できないため操作を中止しました。")
        if self.workspace_id != workspace:
            raise ConflictError("ワークスペースが変わりました。")
        data = await self._call(tool, args, write=True)
        if not isinstance(data, dict) or data.get("docId", document.id) != document.id:
            raise WriteUncertainError("処理結果が不明です。再送せず確認してください。")
        return WriteReceipt(document.id, "操作への応答を受信しました。")

    async def workspace_tree(self) -> list[DocumentSummary]:
        if not self.capabilities.tree:
            raise AffineError("この接続ではページ階層を取得できません。")
        workspace = self._require_workspace()
        data = await self._call("list_workspace_tree", {"workspaceId": workspace})
        if not isinstance(data, dict) or data.get("workspaceId") != workspace or workspace != self.workspace_id:
            raise AffineError("階層のワークスペースを確認できません。")
        if not isinstance(data.get("tree"), list):
            raise AffineError("ページ階層を読み取れません。")
        entries = []
        pending = [(node, 0) for node in reversed(data["tree"])]
        while pending:
            node, depth = pending.pop()
            if not isinstance(node, dict) or node.get("inTrash") is True:
                continue
            doc_id = node.get("docId")
            if not isinstance(doc_id, str) or not doc_id:
                continue
            entries.append(DocumentSummary(doc_id, clean_text(node.get("title") or "無題"), depth=depth))
            children = node.get("children")
            if isinstance(children, list):
                pending.extend((child, depth + 1) for child in reversed(children))
        return entries

    async def list_documents(self, query: str = "", cursor: str | None = None) -> Page:
        query = query.strip()
        if self.family == "official":
            if not query:
                return Page([], note="検索語を入力するか、ページIDで開いてください。公式MCPには全件一覧がありません。")
            if not self.capabilities.search:
                raise AffineError("この接続では検索が利用できません。")
            if cursor:
                raise AffineError("公式MCPの検索には次ページ取得がありません。検索語を絞ってください。")
            if len(query) > 2000:
                raise AffineError("検索語は2000文字以内にしてください。")
            data = await self._call("doc_search", {"query": query, "limit": 20})
            if not isinstance(data, dict) or not isinstance(data.get("hits"), list):
                raise AffineError("公式MCPの検索応答形式に対応していません。")
            items: list[DocumentSummary] = []
            seen: set[str] = set()
            for row in data["hits"]:
                item = self._summary(row) if isinstance(row, dict) else None
                if item and item.id not in seen:
                    items.append(item)
                    seen.add(item.id)
            note = "最大20件の抜粋からページを表示しています。検索結果は全件一覧ではありません。"
            if data.get("degraded_reason"):
                note += " サーバーが縮退検索を報告しています。"
            return Page(items, note=note)

        workspace_id = self._require_workspace()
        if query:
            if not self.capabilities.search:
                raise AffineError("この接続ではタイトル検索が利用できません。")
            try:
                offset = int(cursor.removeprefix("search:")) if cursor else 0
                if offset < 0 or offset > 1_000_000 or (cursor and not cursor.startswith("search:")):
                    raise ValueError
            except ValueError as exc:
                raise AffineError("検索ページの位置が無効です。検索し直してください。") from exc
            data = await self._call("search_docs", {"workspaceId": workspace_id, "query": query,
                                                    "limit": 100, "offset": offset, "view": "full"})
            if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                raise AffineError("タイトル検索の応答形式に対応していません。")
            items = [item for row in data["results"] if isinstance(row, dict)
                     if (item := self._summary(row)) is not None]
            next_offset = data.get("nextOffset")
            next_cursor = None
            if data.get("hasMore") is True:
                if not isinstance(next_offset, int) or next_offset <= offset:
                    raise AffineError("検索結果の続きの位置が不正です。検索し直してください。")
                next_cursor = f"search:{next_offset}"
            total = data.get("totalCount")
            return Page(items, next_cursor, total if isinstance(total, int) else None, "タイトルを検索しています。")

        if not self.capabilities.list_documents:
            return Page([], note="この接続では全件一覧がありません。タイトル検索またはページIDで開いてください。")
        if cursor and cursor.startswith("search:"):
            raise AffineError("一覧と検索のページ位置を混在できません。再読込してください。")
        data = await self._call("list_docs", {"workspaceId": workspace_id, "first": 100, "after": cursor})
        if not isinstance(data, dict) or not isinstance(data.get("edges"), list):
            raise AffineError("ページ一覧の応答形式に対応していません。")
        items = [item for edge in data["edges"] if isinstance(edge, dict)
                 and isinstance(edge.get("node"), dict)
                 if (item := self._summary(edge["node"])) is not None]
        info = data.get("pageInfo")
        if not isinstance(info, dict) or not isinstance(info.get("hasNextPage"), bool):
            raise AffineError("ページ一覧の続きがあるか確認できません。接続先の仕様を確認してください。")
        next_cursor = None
        if isinstance(info, dict) and info.get("hasNextPage") is True:
            next_cursor = info.get("endCursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor:
                raise AffineError("一覧の続きの位置が不正です。先頭から再読込してください。")
        total = data.get("totalCount")
        note = "ゴミ箱のページは表示していません。"
        if not items and next_cursor:
            note += " この取得範囲には表示対象がありませんが、続きがあります。"
        return Page(items, next_cursor, total if isinstance(total, int) else None, note)

    async def read_document(self, doc_id: str) -> Document:
        if not doc_id.strip():
            raise AffineError("ページIDを入力してください。")
        if self.family == "official":
            raw = await self.transport.call("read_document", {"docId": doc_id})
            ensure_success(raw, {}, write=False)
            # An ordinary document can legitimately contain JSON: preserve it verbatim.
            markdown = content_text(raw)
            title_match = re.search(r"^#\s+(.+?)\s*#*\s*$", markdown, re.MULTILINE)
            title = title_match.group(1) if title_match else doc_id
            return Document(doc_id, clean_text(title), clean_text(markdown), url=self.document_url(doc_id))
        workspace_id = self._require_workspace()
        data = await self._call("read_doc", {"workspaceId": workspace_id, "docId": doc_id,
                                              "view": "full", "includeMarkdown": True})
        if not isinstance(data, dict):
            raise AffineError("ページ本文の応答形式に対応していません。")
        if data.get("docId", doc_id) != doc_id or data.get("workspaceId", workspace_id) != workspace_id:
            raise AffineError("対象と異なるページの応答を受け取ったため、表示を中止しました。")
        if data.get("exists") is False:
            raise AffineError("ページが見つからないか、読む権限がありません。")
        if data.get("exists") is not True:
            raise AffineError("ページの存在を確認できる応答ではありません。接続先の仕様を確認してください。")
        blocks = data.get("blocks", [])
        if not isinstance(blocks, list):
            raise AffineError("ページのブロック形式に対応していません。")
        markdown = data.get("markdown", data.get("plainText", ""))
        if not isinstance(markdown, str):
            raise AffineError("ページ本文がテキストではありません。")
        block_count = data.get("blockCount", len(blocks))
        total_count = data.get("totalBlockCount", block_count)
        truncated = bool(data.get("truncated")) or (
            isinstance(total_count, int) and isinstance(block_count, int) and total_count > block_count
        )
        revision = data.get("revision")
        document = Document(doc_id, clean_text(data.get("title") or "無題"), clean_text(markdown),
                        revision if isinstance(revision, str) else "",
                        [block for block in blocks if isinstance(block, dict)],
                        self._document_url_for(doc_id, workspace_id), truncated)
        key = id(document)
        reference = weakref.ref(document, lambda _, key=key: self._document_origins.pop(key, None))
        self._document_origins[key] = (reference, workspace_id)
        return document

    def _check_write(self, capability: str, document: Document | None = None) -> None:
        if not getattr(self.capabilities, capability, False):
            raise AffineError("この接続のツール仕様では、この書き込みを利用できません。")
        self._require_workspace()
        origin = self._document_origins.get(id(document)) if document is not None else None
        if origin is not None and origin[0]() is document and origin[1] != self.workspace_id:
            raise AffineError("別ワークスペースで読み込んだページです。現在のワークスペースで開き直してください。")
        if document is not None and not document.has_revision:
            raise AffineError("変更前のrevisionを確認できません。ページを再読込してください。")
        if document is not None and document.truncated:
            raise AffineError("本文の一部しか取得できていないため編集できません。")

    @staticmethod
    def _receipt(data: Any, doc_id: str, message: str) -> WriteReceipt:
        if not isinstance(data, dict):
            raise WriteUncertainError("書き込み結果を解釈できません。再送せず対象を確認してください。")
        known_status = data.get("status") in {"created", "created_with_warnings", "updated", "success"}
        if data.get("ok") is not True and data.get("success") is not True and data.get("updated") is not True and not known_status:
            raise WriteUncertainError("サーバーから書き込み完了を確認できません。再送せず対象を確認してください。")
        result_id = data.get("docId") or doc_id
        if not isinstance(result_id, str) or not result_id:
            raise WriteUncertainError("作成したページIDを確認できません。再作成せず一覧を確認してください。")
        warnings = data.get("warnings") or []
        notices = tuple(clean_text(item) for item in warnings if isinstance(item, str)) if isinstance(warnings, list) else ()
        if data.get("lossy") is True:
            notices += ("Markdown変換では一部の装飾や添付情報を完全には再現できません。",)
        return WriteReceipt(result_id, message, notices)

    def check_body_plan(self, plan):
        if not self._supports(plan.tool, {"workspaceId", "docId", "expectedRevision", *plan.args}):
            raise AffineError("接続先はこの変更を版指定で保存できません。")
        if plan.following:
            self.check_body_plan(plan.following)

    async def save_body(self, document: Document, markdown: str) -> WriteReceipt:
        self._check_write("batch", document)
        workspace = self._require_workspace()
        plan = plan_body(document, markdown)
        self.check_body_plan(plan)
        first = await self._apply_body_plan(document, plan, plan.intermediate or markdown, workspace)
        if not plan.following:
            return first
        try:
            return await self._apply_body_plan(first.verified, plan.following, markdown, workspace)
        except Exception as exc:
            raise WriteUncertainError("1段階目のみ反映確認済み。再送せず最新版と比較してください。") from exc

    async def _apply_body_plan(self, document, plan, markdown, workspace):
        self._check_write("batch", document)
        if self.workspace_id != workspace:
            raise ConflictError("接続先が切り替わりました。")
        for patch in plan.args.get("updates", []):
            if isinstance(patch.get("text"), str) and any(block.get("id") == patch["blockId"] and block.get("flavour") != "affine:code"
                                       for block in document.blocks):
                patch["text"] = native_links(patch["text"], workspace)
        args = dict(workspaceId=workspace, docId=document.id, expectedRevision=document.revision, **plan.args)
        if not self._supports(plan.tool, set(args)):
            raise AffineError("接続先はこの変更を版指定で保存できません。")
        if plan.tool != "append_markdown" and "return" in self._properties(plan.tool):
            args["return"] = "minimal"
        data = await self._call(plan.tool, args, write=True)
        try:
            self._receipt(data, document.id, "保存")
            if (self.workspace_id != workspace or data.get("docId", document.id) != document.id
                    or data.get("workspaceId", workspace) != workspace):
                raise ValueError
            after = await self.read_document(document.id)
            if (self.workspace_id != workspace or after.revision == document.revision
                    or data.get("revision", after.revision) != after.revision or not reflected(after, markdown, plan, document)):
                raise ValueError
        except Exception as error:
            raise WriteUncertainError("保存応答あり・変更の一致を確認できません。再送せず最新版と比較してください。") from error
        return WriteReceipt(document.id, "本文の反映を確認しました。", verified=after)

    async def create_document(self, title: str, markdown: str, *, folder: str = "") -> WriteReceipt:
        self._check_write("create")
        if not title.strip() or not markdown.strip():
            raise AffineError("タイトルと本文を入力してください。")
        workspace = self._require_workspace()
        if folder and (not self.capabilities.create_in_folder
                       or folder not in Catalog(await self.organize_nodes()).folders or self.workspace_id != workspace):
            raise AffineError("作成先フォルダを確認できません。")
        data = await self._call("create_doc_from_markdown", {"workspaceId": workspace, "folderId": folder or None,
                                "title": title.strip(), "markdown": markdown, "strict": True}, write=True)
        return self._receipt(data, "", "ページを作成しました。")

    async def append_document(self, document: Document, markdown: str) -> WriteReceipt:
        self._check_write("append", document)
        if not markdown.strip():
            raise AffineError("追記する本文を入力してください。")
        data = await self._call("append_markdown", {"workspaceId": self.workspace_id, "docId": document.id,
                                "markdown": markdown, "strict": True, "expectedRevision": document.revision,
                                "return": "full"}, write=True)
        receipt = self._receipt(data, document.id, "本文を追記しました。")
        if data.get("appended") is False or data.get("appendedCount") == 0:
            return WriteReceipt(receipt.doc_id, "追加されたブロックはありません。", receipt.warnings)
        return receipt

    async def edit_text(self, document: Document, old: str, new: str) -> WriteReceipt:
        self._check_write("edit_text", document)
        if not old:
            raise AffineError("置換前の文字列を入力してください。")
        if old == new:
            raise AffineError("置換前と置換後が同じです。")
        editable_flavours = {"affine:paragraph", "affine:list", "affine:code"}
        def occurrences(value: str) -> int:
            first = value.find(old)
            if first < 0:
                return 0
            return 2 if value.find(old, first + 1) >= 0 else 1

        matches = [(block, occurrences(str(block.get("text") or ""))) for block in document.blocks
                   if block.get("flavour") in editable_flavours]
        matching = [(block, count) for block, count in matches if count]
        if sum(count for _, count in matching) != 1:
            raise AffineError("置換前の文字列は編集可能な本文内で1か所だけに一致させてください。")
        block = matching[0][0]
        block_id = block.get("id")
        if not isinstance(block_id, str) or not block_id:
            raise AffineError("編集対象のブロックIDを取得できません。")
        data = await self._call("edit_block_text", {"workspaceId": self.workspace_id, "docId": document.id,
                                "blockId": block_id, "edits": [{"old_str": old, "new_str": new}],
                                "expectedRevision": document.revision}, write=True)
        return self._receipt(data, document.id, "一致した文字列を置換しました。")

    async def rename_document(self, document: Document, title: str) -> WriteReceipt:
        self._check_write("rename", document)
        if not title.strip():
            raise AffineError("タイトルを入力してください。")
        data = await self._call("update_doc_title", {"workspaceId": self.workspace_id, "docId": document.id,
                                "title": title.strip(), "expectedRevision": document.revision}, write=True)
        return self._receipt(data, document.id, "タイトルを変更しました。")

    def document_url(self, doc_id: str) -> str:
        return self._document_url_for(doc_id, self.workspace_id)

    def _document_url_for(self, doc_id: str, workspace_id: str) -> str:
        if not self.server_url or not workspace_id or not doc_id:
            return ""
        parsed = urlsplit(self.server_url)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            return ""
        return f"{self.server_url}/workspace/{quote(workspace_id, safe='')}/{quote(doc_id, safe='')}"

    async def diagnostics(self) -> dict[str, Any]:
        info = getattr(self.transport, "info", {})
        return {"label": self.label, "adapter": self.family,
                "workspace_id": self.workspace_id, "tool_count": len(self.transport.tools),
                "server": info, "capabilities": asdict(self.capabilities),
                "note": "接続ツールの検出結果です。VPSのバックアップ・再起動や本番書き込み試験は実施しません。"}
