# AFFiNE Terminal Reader

AFFiNEのページを検索してMarkdownで読む、非公式の閲覧用CLIです。元のTUIからサーバー管理・社内連携を外した版です。

```sh
uv venv --python 3.12
uv pip install -e '.[dev]'
.venv/bin/affine-read demo --pick
.venv/bin/affine-read demo --query 会議
.venv/bin/python -m pytest -q
```

デモは架空のメモだけを使います。実接続は信頼できるHTTPSの `AFFINE_MCP_URL` と必要に応じて `AFFINE_WORKSPACE_ID` を設定し、読み取り専用の `AFFINE_MCP_TOKEN` を秘密管理ツールから環境変数に渡してください。指定先にトークンが送信されます。

`.venv/bin/affine-read remote --query 企画 --pick` で最初の検索結果ページから番号を選びます。外部への書き込みツールは許可していません。実サーバーは未検証です。出力やスクリーンショットの取り扱いに注意してください。詳細は[英語版](README.md)を参照してください。
