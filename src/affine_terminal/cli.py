import argparse
import asyncio
import os
import sys
from .demo import DemoBackend
from .models import AffineError


def clean(text):
    return "".join(c for c in text if c.isprintable() or c in "\n\t")


async def browse(backend, args):
    await backend.initialize()
    if args.doc:
        print(clean((await backend.read_document(args.doc)).markdown))
        return
    page = await backend.list_documents(args.query)
    for index, item in enumerate(page.items, 1):
        print(index, clean(item.id), clean(item.title))
    if page.note:
        print(clean(page.note), file=sys.stderr)
    if args.pick and page.items:
        choice = input("Read number (Enter to quit): ").strip()
        if not choice:
            return
        if not choice.isdecimal() or not 1 <= int(choice) <= len(page.items):
            raise ValueError("Invalid selection")
        doc = await backend.read_document(page.items[int(choice)-1].id)
        print(clean(doc.markdown))


async def run(args):
    if args.mode == "demo":
        return await browse(DemoBackend(), args)
    from .backend import MCPBackend
    from .config import Profile
    from .transport import connect
    profile = Profile(os.environ.get("AFFINE_MCP_URL", ""), args.transport)
    async with connect(profile) as transport:
        await browse(MCPBackend(transport, os.environ.get("AFFINE_WORKSPACE_ID", "")), args)


def main():
    parser = argparse.ArgumentParser(description="List or read AFFiNE notes. No writes.")
    parser.add_argument("mode", choices=["demo", "remote"])
    parser.add_argument("--transport", choices=["http", "sse"], default="http")
    parser.add_argument("--query", default="")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--doc")
    group.add_argument("--pick", action="store_true")
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except (Exception, KeyboardInterrupt):
        parser.exit(1, "Could not read notes. Check selection, endpoint, workspace and MCP access.\n")


if __name__ == "__main__":
    main()
