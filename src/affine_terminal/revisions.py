"""Native readback invariants and non-overlapping, local-only merge proposals."""
from __future__ import annotations

from difflib import SequenceMatcher
import re


def merge_candidate(base: str, local: str, remote: str) -> str | None:
    lines = base.split("\n")
    changes = []
    for text in (local, remote):
        target = text.split("\n")
        for operation, start, end, first, last in SequenceMatcher(None, lines, target, autojunk=False).get_opcodes():
            if operation == "equal":
                continue
            edit = (start, end, target[first:last])
            if edit in changes:
                continue
            for left, right, _ in changes:
                if max(start, left) < min(end, right) or (
                    (start == end or left == right) and max(start, left) <= min(end, right)
                ):
                    return None
            changes.append(edit)
    for start, end, replacement in sorted(changes, reverse=True):
        lines[start:end] = replacement
    return "\n".join(lines)


def normalized(markdown):
    return re.sub(r"\n{3,}", "\n\n", markdown.replace("\r\n", "\n").strip("\n"))


def keyed(document):
    blocks = {block.get("id"): block for block in document.blocks}
    if len(blocks) != len(document.blocks) or not all(isinstance(key, str) and key for key in blocks):
        return {}
    return blocks


def native_match(before, after, plan, value):
    if before.id != after.id or before.title != after.title or after.truncated or not after.has_revision:
        return False
    old, new = keyed(before), keyed(after)
    if not old or not new:
        return False
    patches = {item["blockId"]: item for item in plan.args.get("updates", [])}
    structural = plan.tool != "update_blocks"
    removed = {plan.args["blockId"]} if plan.tool == "delete_block" else set()
    added = new.keys() - old.keys()
    if old.keys() - new.keys() != removed or not patches.keys() <= new.keys():
        return False
    if bool(added) != (plan.tool in {"append_block", "append_markdown"}):
        return False
    if plan.tool == "append_block" and len(added) != 1:
        return False
    moving = plan.args.get("blockId") if plan.tool == "move_block" else None
    for key, original in old.items():
        if key in removed:
            continue
        current = new[key]
        patch = patches.get(key, {})
        ignore = set()
        if structural:
            left = [item for item in original.get("childIds") or [] if item not in removed and item != moving]
            right = [item for item in current.get("childIds") or [] if item not in added and item != moving]
            if left != right:
                return False
            ignore.add("childIds")
            if key == moving:
                ignore.add("parentId")
        if "text" in patch:
            text = patch["text"]
            if isinstance(text, list):
                if current.get("deltas") != text:
                    return False
                targets = {part["attributes"]["reference"]["pageId"] for part in text
                           if (part.get("attributes") or {}).get("reference")}
                if set(current.get("linkedDocIds") or []) != targets:
                    return False
            elif current.get("text") != text or any(part.get("attributes") for part in current.get("deltas") or []):
                return False
            if not isinstance(text, list) and current.get("linkedDocIds"):
                return False
            ignore.update(("text", "deltas", "linkedDocIds"))
        if "type" in patch:
            kind = patch["type"]
            flavour = "affine:list" if kind == "list" else "affine:paragraph"
            subtype = patch.get("style") or (f"h{patch['level']}" if kind == "heading" else
                                             "quote" if kind == "quote" else "text")
            if current.get("flavour") != flavour or current.get("type") != subtype:
                return False
            ignore.update(("flavour", "type"))
        if "checked" in patch:
            if current.get("checked") is not patch["checked"]:
                return False
            ignore.add("checked")
        if any(original.get(name) != current.get(name) for name in (original.keys() | current.keys()) - ignore):
            return False
    if structural:
        if normalized(value) != normalized(after.markdown):
            return False
        if plan.tool in {"append_block", "move_block"}:
            placement = plan.args["placement"]
            key = moving or next(iter(added))
            parent = placement["parentId"]
            if new[key].get("parentId") != parent or parent not in new:
                return False
            children = new[parent].get("childIds") or []
            if key not in children:
                return False
            for field, offset in (("beforeBlockId", 1), ("afterBlockId", -1)):
                if field in placement and (placement[field] not in children or
                        children.index(placement[field]) != children.index(key) + offset):
                    return False
    return True
