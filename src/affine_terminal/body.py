"""Map a Markdown editing surface back to one revision-guarded native operation."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher
import re
from urllib.parse import quote, unquote

from .models import AffineError, Document
from .structure import structural_plan, styled_source, formatted


TODO = re.compile(r"^(\s*[-+*] \[)([ xX])(\] )(.+)$")
MARKER = re.compile(r"^(\s*)(#{1,6}|[-*+]|[0-9]+[.)]|>) (.+)$")


@dataclass(frozen=True)
class BodyPlan:
    tool: str
    args: dict
    review: bool
    following: BodyPlan | None = None
    intermediate: str = ""


def native_links(text: str, workspace: str) -> str | list[dict]:
    prefix = "/workspace/" + quote(workspace, safe="") + "/"
    pattern = r"\[[^\[\]\n]+\]\(" + re.escape(prefix) + r"([^()/\s]+)\)"
    parts = []
    offset = 0
    for match in re.finditer(pattern, text):
        page_id = unquote(match[1])
        if not page_id.isprintable() or "/" in page_id or not page_id.strip():
            raise AffineError("参照先のページIDを確認してください。")
        if match.start() > offset:
            parts.append({"insert": text[offset:match.start()]})
        parts.append({"insert": " ", "attributes": {"reference": {"type": "LinkedPage", "pageId": page_id}}})
        offset = match.end()
    if not parts:
        return text
    if offset < len(text):
        parts.append({"insert": text[offset:]})
    return parts


def parse_row(line: str) -> tuple[str, str, dict]:
    task = TODO.fullmatch(line)
    if task:
        return "todo", task[4], dict(type="list", style="todo", checked=task[2] != " ")
    marker = MARKER.fullmatch(line)
    if not marker:
        return "text", line, dict(type="paragraph")
    prefix = marker[2]
    if prefix.startswith("#"):
        return f"h{len(prefix)}", marker[3], dict(type="heading", level=len(prefix))
    if prefix == ">":
        return "quote", marker[3], dict(type="quote")
    style = "numbered" if prefix[0].isdigit() else "bulleted"
    return style, marker[3], dict(type="list", style=style)


def rows_for(document: Document) -> dict[int, dict]:
    lines = document.markdown.split("\n")
    sources = defaultdict(list)
    candidates = defaultdict(list)
    ids = Counter(block.get("id") for block in document.blocks if isinstance(block.get("id"), str))
    fence = ""
    for index, line in enumerate(lines):
        marker = re.match(r"^\s*(`{3,}|~{3,})", line)
        if marker:
            if not fence:
                fence = marker[1]
            elif line.strip() == fence:
                fence = ""
            continue
        if line.strip() and not fence and not line.startswith(("\t", "|", "![")) and (
                not line.startswith("    ") or re.match(r"^ +(?:[-*+] |\d+\. )", line)):
            kind, text, _ = parse_row(line)
            sources[kind, text].append(index)
    for block in document.blocks:
        key = block.get("id")
        text = block.get("text")
        kind = block.get("type") or "text"
        if not isinstance(key, str) or not key or ids[key] != 1 or not isinstance(text, str) or not text.strip():
            continue
        if block.get("flavour") not in {"affine:list", "affine:paragraph"} or not isinstance(kind, str):
            continue
        rendered = styled_source(block)
        candidates[kind, rendered or text].append(block)
    mapped = {}
    for pair, matches in candidates.items():
        if len(matches) != 1 or len(sources[pair]) != 1:
            continue
        block = matches[0]
        index = sources[pair][0]
        if pair[0] == "todo" and block.get("checked") is not parse_row(lines[index])[2]["checked"]:
            continue
        deltas = block.get("deltas") or []
        if (not isinstance(deltas, list) or block.get("linkedDocIds")
                or (deltas and styled_source(block) != pair[1])):
            continue
        mapped[index] = block
    return mapped


def needs_review(before: str, after: str) -> bool:
    return (len(after) > len(before) + 800 or len(before) > len(after) + 60
            or len(after) < len(before) * 0.65 or before.count("\n") > after.count("\n"))


def _multiline(document: Document, value: str) -> BodyPlan | None:
    candidates = []
    for block in document.blocks:
        text = block.get("text")
        if not isinstance(text, str) or not text or not block.get("id") or block.get("linkedDocIds"):
            continue
        if block.get("flavour") != "affine:code" and not (
                block.get("flavour") == "affine:paragraph" and block.get("type") == "text" and "\n" in text):
            continue
        deltas = block.get("deltas") or []
        if any(not isinstance(item, dict) or item.get("attributes") for item in deltas):
            continue
        if deltas and "".join(str(item.get("insert")) for item in deltas) != text:
            continue
        if document.markdown.count(text) != 1:
            continue
        start, _, end = document.markdown.partition(text)
        if (start and not start.endswith("\n")) or (end and not end.startswith("\n")):
            continue
        if not value.startswith(start) or not value.endswith(end):
            continue
        new = value[len(start):len(value) - len(end)]
        if (not new.strip() or "\n\n" in new and block.get("flavour") != "affine:code"
                or re.search(r"(?m)^\s*(`{3,}|~{3,})", new)):
            continue
        candidates.append(BodyPlan("update_blocks", {"updates": [{"blockId": block["id"], "text": new}]},
                                   needs_review(text, new)))
    return candidates[0] if len(candidates) == 1 else None


def _note(document: Document, block: dict) -> str:
    parents = [item for item in document.blocks if item.get("id") == block.get("parentId")]
    if (len(parents) != 1 or parents[0].get("flavour") != "affine:note"
            or not isinstance(parents[0].get("childIds"), list)
            or parents[0]["childIds"].count(block["id"]) != 1):
        raise AffineError("通常のノート直下の段落だけ挿入・削除できます。")
    return parents[0]["id"]


def plan_body(document: Document, value: str) -> BodyPlan:
    if document.truncated or not document.has_revision or not value.strip():
        raise AffineError("全体を取得したページと空でない本文が必要です。")
    if re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", value):
        raise AffineError("制御文字を含む本文は保存できません。")
    original = document.markdown
    if original == value:
        raise AffineError("変更がありません。")
    multiline = _multiline(document, value)
    if multiline:
        return multiline
    old = original.split("\n")
    new = value.split("\n")
    mapped = rows_for(document)
    before = [(index, row) for index, row in enumerate(old) if row.strip()]
    after = [row for row in new if row.strip()]
    source = [row for index, row in before]
    if source == after:
        raise AffineError("変更がないか、空行のみの変更です。空行はAFFiNEが管理します。")
    edits = [item for item in SequenceMatcher(None, source, after, autojunk=False).get_opcodes()
             if item[0] != "equal"]
    def target(position: int) -> dict:
        line = before[position][0]
        if line not in mapped:
            raise AffineError(f"{line + 1}行目は装飾・参照・重複などの保護対象です。変更を戻すか B で個別編集してください。")
        return mapped[line]

    structural = structural_plan(document, before, after, edits, target)
    if structural:
        return structural
    if len(edits) == 1:
        operation, start, end, first, last = edits[0]
        if operation == "delete" and end == start + 1:
            block = target(start)
            _note(document, block)
            if block.get("childIds") != [] or any(item.get("parentId") == block["id"] for item in document.blocks):
                raise AffineError("子要素のあるブロックは削除できません。")
            return BodyPlan("delete_block", dict(blockId=block["id"], deleteChildren=False, pruneConnectors=False), True)
        if operation == "insert":
            if start == len(source) and value.startswith(original.rstrip("\n") + "\n"):
                tail = value[len(original.rstrip("\n")):].strip("\n")
                return BodyPlan("append_markdown", dict(markdown=tail, strict=True), True)
            if first + 1 == last and start < len(before):
                anchor = target(start)
                parent = _note(document, anchor)
                _, text, fields = parse_row(after[first])
                if not text.strip() or after[first].startswith((" ", "\t", "|", "~~~", "\x60\x60\x60", "![")):
                    raise AffineError("通常の段落・リスト・見出しを挿入してください。")
                return BodyPlan("append_block", dict(text=text, **fields, strict=True,
                                placement=dict(parentId=parent, beforeBlockId=anchor["id"])), True)
    if len(before) != len(after) or any(kind != "replace" or end - start != last - first
                                      for kind, start, end, first, last in edits):
        raise AffineError("段落の追加・削除・並べ替えは本文の修正と分けて保存してください。")
    if [index for index, row in before] != [index for index, row in enumerate(new) if row.strip()]:
        raise AffineError("空行の変更は本文の修正と分けてください。")
    updates = []
    review = False
    for _, start, end, first, last in edits:
        for position in range(start, end):
            block = target(position)
            previous, current = source[position], after[position]
            kind, text, fields = parse_row(current)
            if not text.strip() or len(previous) - len(previous.lstrip()) != len(current) - len(current.lstrip()):
                raise AffineError("空の段落や階層の変更はWebで編集してください。")
            patch = {"blockId": block["id"]}
            if text != parse_row(previous)[1]:
                patch["text"] = formatted(text, block)
                if isinstance(patch["text"], list) or styled_source(block) not in (None, block["text"]):
                    review = True
            if kind != (block.get("type") or "text"):
                patch.update(fields)
                review = True
            elif kind == "todo" and fields["checked"] != block.get("checked"):
                patch["checked"] = fields["checked"]
            if len(patch) == 1:
                raise AffineError("リストの番号・記号だけは変更できません。")
            review |= needs_review(previous, current)
            updates.append(patch)
    if not 1 <= len(updates) <= 200:
        raise AffineError("一度に変更できるのは1〜200ブロックです。")
    return BodyPlan("update_blocks", dict(updates=updates), review or len(updates) >= 5 or needs_review(original, value))


def reflected(document: Document, value: str, plan: BodyPlan, before: Document) -> bool:
    from .revisions import native_match
    return native_match(before, document, plan, value)
