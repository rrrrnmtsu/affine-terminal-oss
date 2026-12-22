"""Small, transport-independent contracts shared by the UI and backend."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol


class AffineError(Exception):
    """A user-facing failure; messages must not contain credentials."""


class ConflictError(AffineError):
    """The document changed since the displayed version was loaded."""


class WriteUncertainError(AffineError):
    """A write may have reached the server. Never retry it automatically."""


@dataclass(frozen=True)
class Workspace:
    id: str
    name: str


@dataclass(frozen=True)
class DocumentSummary:
    id: str
    title: str
    updated_at: str = ""
    excerpt: str = ""
    depth: int = 0


@dataclass
class Document:
    id: str
    title: str
    markdown: str
    revision: str = ""
    blocks: list[dict[str, Any]] = field(default_factory=list)
    url: str = ""
    truncated: bool = False

    @property
    def has_revision(self) -> bool:
        return re.fullmatch(r"[a-f0-9]{64}", self.revision) is not None


@dataclass(frozen=True)
class Page:
    items: list[DocumentSummary]
    next_cursor: str | None = None
    total: int | None = None
    note: str = ""


@dataclass(frozen=True)
class Capabilities:
    list_documents: bool = False
    search: bool = False
    create: bool = False
    append: bool = False
    edit_text: bool = False
    rename: bool = False
    workspace_switch: bool = False
    search_description: str = "検索"
    detail: str = ""
    tree: bool = False
    folders: bool = False
    move_folder: bool = False
    move_parent: bool = False
    tags: bool = False
    full_text: bool = False
    batch: bool = False
    create_in_folder: bool = False


@dataclass(frozen=True)
class WriteReceipt:
    doc_id: str
    message: str
    warnings: tuple[str, ...] = ()
    verified: Document | None = field(default=None, repr=False, compare=False)


class Backend(Protocol):
    capabilities: Capabilities
    workspace_id: str
    label: str
    is_demo: bool

    async def workspaces(self) -> list[Workspace]: ...
    async def select_workspace(self, workspace_id: str) -> None: ...
    async def workspace_tree(self) -> list[DocumentSummary]: ...
    async def list_documents(self, query: str = "", cursor: str | None = None) -> Page: ...
    async def read_document(self, doc_id: str) -> Document: ...
    async def save_body(self, document: Document, markdown: str) -> WriteReceipt: ...
    async def create_document(self, title: str, markdown: str) -> WriteReceipt: ...
    async def append_document(self, document: Document, markdown: str) -> WriteReceipt: ...
    async def edit_text(self, document: Document, old: str, new: str) -> WriteReceipt: ...
    async def rename_document(self, document: Document, title: str) -> WriteReceipt: ...
    def document_url(self, doc_id: str) -> str: ...
    async def diagnostics(self) -> dict[str, Any]: ...
