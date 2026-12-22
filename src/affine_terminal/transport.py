"""MCP SDK lifecycle and schema validation, with no mutation retries."""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from datetime import timedelta
import socket
from typing import Any
from urllib.parse import urlsplit

import httpx
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamablehttp_client
from mcp.types import Implementation

from . import __version__
from .config import Profile, resolve_token
from .models import AffineError, WriteUncertainError


def _external_refs(value: Any) -> bool:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"$ref", "$dynamicRef"} and (not isinstance(item, str) or not item.startswith("#")):
                return True
            if _external_refs(item):
                return True
    elif isinstance(value, list):
        return any(_external_refs(item) for item in value)
    return False


def _safe_http_client(headers=None, timeout=None, auth=None) -> httpx.AsyncClient:
    # Never forward a Bearer credential through redirects or an inherited proxy.
    return httpx.AsyncClient(headers=headers, timeout=timeout, auth=auth, follow_redirects=False, trust_env=False)


def connection_error(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup):
        return " / ".join(dict.fromkeys(connection_error(e) for e in exc.exceptions))
    if isinstance(exc, AffineError):
        return str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code in (401, 403):
            return f"認証またはアクセス権限が拒否されました（HTTP {code}）。MCP用トークン・プロキシ認証を確認してください。"
        if code == 404:
            return "MCP接続先が見つかりません（HTTP 404）。AFFiNEのWebトップとMCP endpointは異なります。"
        if code in (301, 302, 303, 307, 308):
            return f"接続先がリダイレクトを返しました（HTTP {code}）。認証情報を転送せず停止しました。正規のMCP endpointを指定してください。"
        if code == 405:
            return "接続方式が一致しません（HTTP 405）。Streamable HTTPか旧SSEか、MCPの設定を確認してください。"
        return f"MCPサーバーからHTTP {code}が返りました。"
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "MCP通信がタイムアウトしました。URL・SSHトンネル・VPSの状態を確認してください。"
    if isinstance(exc, httpx.ConnectError):
        return "MCPに接続できません。URL・TLS証明書・SSHトンネルを確認してください。"
    # Exception strings from HTTP/MCP libraries can include URLs, headers or bodies.
    return f"MCP接続を完了できませんでした（{type(exc).__name__}）。endpoint・認証・接続方式を確認してください。"


class MCPTransport:
    def __init__(self, session: ClientSession, profile: Profile, token: str = ""):
        self.session = session
        self.profile = profile
        self.tools: dict[str, dict[str, Any]] = {}
        self.info: dict[str, Any] = {}
        self._token = token

    async def initialize(self) -> None:
        initialized = await self.session.initialize()
        self.info = self._scrub({"server": initialized.serverInfo.name, "version": initialized.serverInfo.version,
                     "protocol": initialized.protocolVersion, "transport": self.profile.transport,
                     "authenticated": bool(self._token)})
        cursor = None
        seen: set[str] = set()
        for _ in range(100):
            page = await self.session.list_tools(cursor=cursor)
            for tool in page.tools:
                self.tools[tool.name] = tool.model_dump(by_alias=True, exclude_none=True)
            if not page.nextCursor:
                return
            if page.nextCursor in seen:
                raise AffineError("MCPツール一覧のカーソルが循環しています。サーバー設定を確認してください。")
            cursor = page.nextCursor
            seen.add(cursor)
        raise AffineError("MCPツール一覧のページ上限に達しました。")

    async def call(self, name: str, args: dict[str, Any], *, write: bool = False) -> dict[str, Any]:
        if write or name not in {"list_docs", "read_doc", "search_docs", "doc_search", "read_document", "get_doc_revision", "find_blocks", "list_workspaces"}:
            raise AffineError("Tool blocked by the read-only transport")
        if name not in self.tools:
            raise AffineError(f"この接続先は {name} に対応していません。")
        schema = self.tools[name].get("inputSchema", {})
        if _external_refs(schema):
            raise AffineError("外部参照を含むツールスキーマには対応していません。外部URLへの自動アクセスは行いません。")
        try:
            Draft202012Validator.check_schema(schema)
            Draft202012Validator(schema).validate(args)
        except (SchemaError, ValidationError) as exc:
            field = ".".join(str(x) for x in exc.path) or "引数"
            raise AffineError(f"{name} の {field} がサーバーのスキーマと一致しません。更新された仕様を確認してください。") from exc
        try:
            result = await self.session.call_tool(name, args, read_timeout_seconds=timedelta(seconds=self.profile.timeout))
        except asyncio.CancelledError:
            # Cancellation can also happen after a write has been delivered. Caller
            # must not retry; the UI prevents quitting while a write is in flight.
            raise
        except Exception as exc:
            if write:
                raise WriteUncertainError("保存結果を確認できません。サーバー側で反映済みの可能性があります。再送せず、ページを再読込して確認してください。") from exc
            raise AffineError(connection_error(exc)) from exc
        raw = result.model_dump(by_alias=True, exclude_none=True)
        # Credentials must never appear even if a broken proxy/server echoes them.
        return self._scrub(raw)

    def _scrub(self, value: Any) -> Any:
        if isinstance(value, str) and self._token:
            return value.replace(self._token, "[REDACTED]")
        if isinstance(value, dict):
            return {k: self._scrub(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._scrub(v) for v in value]
        return value


@asynccontextmanager
async def connect(profile: Profile):
    profile.validate()
    async with _session(profile, resolve_token(profile)) as client:
        yield client


@asynccontextmanager
async def _session(profile: Profile, token: str):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    # A quiet notification stream is not a timed-out user operation. Individual
    # MCP requests retain profile.timeout; SSE can remain idle for five minutes.
    stream_idle_timeout = max(300.0, profile.timeout)
    # All SDK context managers are entered/exited in this same task. The UI may
    # issue concurrent requests, but must not independently close these scopes.
    async with AsyncExitStack() as stack:
        try:
            if profile.transport == "http":
                streams = await stack.enter_async_context(streamablehttp_client(
                    profile.endpoint, headers=headers, timeout=profile.timeout,
                    sse_read_timeout=stream_idle_timeout, terminate_on_close=True,
                    httpx_client_factory=_safe_http_client,
                ))
            else:
                streams = await stack.enter_async_context(sse_client(
                    profile.endpoint, headers=headers, timeout=profile.timeout,
                    sse_read_timeout=stream_idle_timeout, httpx_client_factory=_safe_http_client,
                ))
            session = await stack.enter_async_context(ClientSession(
                streams[0], streams[1], read_timeout_seconds=timedelta(seconds=profile.timeout),
                client_info=Implementation(name="affine-terminal", version=__version__),
            ))
            client = MCPTransport(session, profile, token)
            await client.initialize()
        except Exception as exc:
            raise AffineError(connection_error(exc)) from exc
        yield client
