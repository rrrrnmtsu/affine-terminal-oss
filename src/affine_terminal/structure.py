"""Only plan unambiguous edits to native blocks; never rebuild the page."""
import re

from .models import AffineError


WRAPS = {"bold": "**", "italic": "*", "strike": "~~", "code": chr(96), "background": "=="}


def styled_source(block):
    parts = block.get("deltas") or []
    if not isinstance(parts, list) or not parts or not all(isinstance(part, dict)
            and isinstance(part.get("insert"), str) for part in parts):
        return None
    if "".join(part["insert"] for part in parts) != block.get("text"):
        return None
    result = []
    for part in parts:
        text = part["insert"]
        attrs = part.get("attributes") or {}
        if not isinstance(attrs, dict) or set(part) - {"insert", "attributes"}:
            return None
        if not attrs:
            result.append(text)
        elif attrs == {"bold": True, "italic": True} and "*" not in text:
            result.append("***" + text + "***")
        elif len(attrs) == 1 and isinstance(attrs.get("link"), str) and attrs["link"].startswith("https://"):
            result.append(f"[{text}]({attrs['link']})")
        elif len(attrs) == 1 and next(iter(attrs)) in WRAPS:
            name = next(iter(attrs))
            if name == "background" and (not isinstance(attrs[name], str) or not attrs[name]):
                return None
            if name != "background" and attrs[name] is not True:
                return None
            wrap = WRAPS[name]
            result.append(wrap + text + wrap)
        else:
            return None
    return "".join(result)


def formatted(text, original):
    if not isinstance(text, str):
        return text
    pattern = r"(\*\*\*|\*\*|~~|==|\x60|\*)(.+?)\1|\[([^\[\]]+)\]\((https://[^\s()]+)\)"
    result = []
    cursor = 0
    for match in re.finditer(pattern, text):
        if match.start() > cursor:
            result.append({"insert": text[cursor:match.start()]})
        if match[1] == "***":
            result.append({"insert": match[2], "attributes": {"bold": True, "italic": True}})
        elif match[1]:
            name = next(key for key, wrap in WRAPS.items() if wrap == match[1])
            value = True
            if name == "background":
                colors = {part["attributes"][name] for part in original.get("deltas") or []
                          if name in (part.get("attributes") or {})}
                if len(colors) != 1:
                    raise AffineError("新規・複数色のハイライトはWebで指定してください。")
                value = colors.pop()
            result.append({"insert": match[2], "attributes": {name: value}})
        else:
            result.append({"insert": match[3], "attributes": {"link": match[4]}})
        cursor = match.end()
    if not result:
        return text
    if cursor < len(text):
        result.append({"insert": text[cursor:]})
    return result


def structural_plan(document, before, after, changes, target):
    from .body import BodyPlan, _note
    source = [line for index, line in before]
    def leaf(position):
        block = target(position)
        if block.get("childIds") != [] or any(row.get("parentId") == block["id"] for row in document.blocks):
            raise AffineError("子要素があるためWebで操作してください。")
        return block

    if len(source) == len(after):
        changed = [index for index, line in enumerate(source) if line != after[index]]
        if len(changed) == 2:
            first, last = changed
            if last == first + 1 and source[first] == after[last] and source[last] == after[first]:
                block, sibling = leaf(first), leaf(last)
                parent = block.get("parentId")
                if not parent or sibling.get("parentId") != parent:
                    raise AffineError("同じ親の隣接段落だけ移動できます。")
                children = next((item.get("childIds") for item in document.blocks if item.get("id") == parent), [])
                if not children or block["id"] not in children or children[children.index(block["id"])+1:][:1] != [sibling["id"]]:
                    raise AffineError("隣接するブロックを確認できません。")
                return BodyPlan("move_block", dict(blockId=block["id"],
                                placement=dict(parentId=parent, afterBlockId=sibling["id"])), True)
        if len(changed) == 1:
            position = changed[0]
            previous, current = source[position], after[position]
            if position and previous.lstrip() == current.lstrip() and previous != current:
                block, above = leaf(position), target(position - 1)
                if block.get("flavour") != "affine:list" or above.get("flavour") != "affine:list":
                    raise AffineError("階層変更はリストで使用できます。")
                if current == "  " + previous and block.get("parentId") == above.get("parentId"):
                    placement = dict(parentId=above["id"])
                elif previous == "  " + current and block.get("parentId") == above["id"] and above.get("parentId"):
                    placement = dict(parentId=above["parentId"], afterBlockId=above["id"])
                else:
                    raise AffineError("親子関係を確認できません。")
                return BodyPlan("move_block", dict(blockId=block["id"], placement=placement), True)
        return None
    if len(changes) != 1 or changes[0][0] != "replace":
        return None
    _, start, end, first, last = changes[0]
    if (end-start, last-first) not in {(1, 2), (2, 1)}:
        return None
    original = leaf(start)
    parent = _note(document, original)
    if original.get("type", "text") != "text" or original["text"] != source[start]:
        return None
    lines = document.markdown.split("\n")
    lines[before[start][0]] = after[first]
    if end-start == 1:
        if source[start] != after[first] + after[first+1]:
            return None
        second = BodyPlan("append_block", dict(type="paragraph", text=after[first+1], strict=True,
                          placement=dict(parentId=parent, afterBlockId=original["id"])), True)
    else:
        other = leaf(start+1)
        siblings = next(block["childIds"] for block in document.blocks if block["id"] == parent)
        if (_note(document, other) != parent or siblings.index(other["id"]) != siblings.index(original["id"])+1
                or other.get("type", "text") != "text" or other["text"] != source[start+1]
                or after[first] != source[start] + source[start+1]):
            return None
        second = BodyPlan("delete_block", dict(blockId=other["id"], deleteChildren=False, pruneConnectors=False), True)
    return BodyPlan("update_blocks", dict(updates=[dict(blockId=original["id"], text=after[first])]),
                    True, second, "\n".join(lines))
