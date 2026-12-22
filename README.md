# AFFiNE Terminal Reader

[日本語](README.ja.md) · An unofficial read-only command-line edition of AFFiNE Terminal. Search for a note and print its Markdown without opening a browser. This is not the full desktop TUI.

## Local demo

Use Python 3.11+ and uv in a fresh checkout. Do not install alongside other packages using the `affine_terminal` module.

```sh
uv venv --python 3.12
uv pip install -e '.[dev]'
.venv/bin/affine-read demo --pick
.venv/bin/affine-read demo --query 会議
.venv/bin/affine-read demo --doc demo-daily
.venv/bin/python -m pytest -q
```

Demo notes are synthetic and held in memory. No server or credentials needed after installation.

## Connect to a trusted MCP endpoint

Set `AFFINE_MCP_URL` to the exact HTTPS endpoint. Inject `AFFINE_MCP_TOKEN` through your secret manager for bearer authentication and supply `AFFINE_WORKSPACE_ID` for community servers. Never put a token in the URL. Use a dedicated read-only token. The token goes to the configured server; verify the host before running.

```sh
.venv/bin/affine-read remote --query roadmap --pick
.venv/bin/affine-read remote --doc DOCUMENT_ID
```

Streamable HTTP is the default; pass `--transport sse` for SSE. Only the first page is shown. Some providers require a search term. The CLI accepts no edit commands. The live transport rejects writes and unknown tools even when the backend exposes an editing method. In-memory and mock tests also cover the inherited editing logic. Tests use local provider fixtures, not a production deployment. Terminal history and captured output can contain confidential text.

MIT. Not affiliated with AFFiNE. Dependencies are installed separately under their respective licenses.
