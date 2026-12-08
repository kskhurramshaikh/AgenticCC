"""In-process Slack tools: post to acc-* channels (everyone), Slack Lists (PM), canvases (Documentor, PM),
share_image (Designer: post mockup screenshots into the current thread)."""
import json
from pathlib import Path

from claude_agent_sdk import create_sdk_mcp_server, tool

LISTS_METHODS = {"slackLists.create", "slackLists.update", "slackLists.items.create", "slackLists.items.update",
                 "slackLists.items.list", "slackLists.items.info", "slackLists.items.delete", "slackLists.access.set"}
CANVAS_METHODS = {"canvases.create", "canvases.edit", "canvases.sections.lookup", "canvases.access.set",
                  "conversations.canvases.create"}


IMAGE_AGENTS = {"designer"}
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}


def make_server(client, agent_key: str, channel: str | None = None, thread_ts: str | None = None,
                product_dir: Path | None = None):
    """Returns (mcp_server, tool_names) for this agent."""
    channels: dict[str, str] = {}

    async def resolve(name: str) -> str | None:
        if name not in channels:
            cursor = None
            while True:
                resp = await client.conversations_list(
                    types="public_channel,private_channel", limit=200, cursor=cursor, exclude_archived=True
                )
                for c in resp["channels"]:
                    channels[c["name"]] = c["id"]
                cursor = resp.get("response_metadata", {}).get("next_cursor")
                if not cursor:
                    break
        return channels.get(name)

    @tool(
        "post_to_channel",
        "Post a new top-level message to an AgenticCC Slack channel (acc-* only), e.g. acc-briefs for "
        "status or acc-docs for documentation updates. Use Slack mrkdwn. To reply in the current thread, "
        "just answer normally instead.",
        {"channel": str, "text": str},
    )
    async def post_to_channel(args):
        name = args["channel"].lstrip("#")
        if not name.startswith("acc-"):
            return {"content": [{"type": "text", "text": f"Refused: only acc-* channels, got #{name}"}],
                    "is_error": True}
        cid = await resolve(name)
        if not cid:
            return {"content": [{"type": "text", "text": f"Channel #{name} not found"}], "is_error": True}
        await client.chat_postMessage(channel=cid, text=args["text"])
        return {"content": [{"type": "text", "text": f"Posted to #{name}"}]}

    tools = [post_to_channel]

    if agent_key in IMAGE_AGENTS and channel and product_dir:
        @tool(
            "share_image",
            "Post an image file from the product repo (e.g. a Playwright screenshot in design/screenshots/) into "
            "the current Slack thread so humans can see and react to a design. Images only (png, jpg, gif, webp, svg).",
            {"type": "object", "properties": {
                "path": {"type": "string", "description": "file path inside the product repo"},
                "caption": {"type": "string", "description": "what this shows and what feedback you want"}},
             "required": ["path", "caption"]},
        )
        async def share_image(args):
            root = product_dir.resolve()
            p = Path(args["path"])
            p = (root / p).resolve() if not p.is_absolute() else p.resolve()
            if not p.is_relative_to(root) or p.suffix.lower() not in IMAGE_TYPES or not p.is_file():
                return {"content": [{"type": "text", "text": "Refused: only existing image files inside the product repo."}],
                        "is_error": True}
            if p.stat().st_size > 15_000_000:
                return {"content": [{"type": "text", "text": "Image too large (max 15 MB)."}], "is_error": True}
            await client.files_upload_v2(channel=channel, thread_ts=thread_ts, file=str(p), filename=p.name,
                                         title=p.stem, initial_comment=args["caption"])
            return {"content": [{"type": "text", "text": f"Shared {p.relative_to(root).as_posix()} in the thread."}]}

        tools.append(share_image)

    if agent_key == "pm":
        @tool(
            "slack_lists",
            "Call a Slack Lists API method to keep the AgenticCC board in Slack in sync with GitHub issues. "
            "Allowed: " + ", ".join(sorted(LISTS_METHODS)) + ". args_json is the method's JSON arguments. "
            "Lists need a paid Slack plan; if this returns an error, say so and keep GitHub as the tracker.",
            {"method": str, "args_json": str},
        )
        async def slack_lists(args):
            method = args["method"]
            if method not in LISTS_METHODS:
                return {"content": [{"type": "text", "text": f"Refused: {method} not allowed"}], "is_error": True}
            try:
                resp = await client.api_call(method, json=json.loads(args.get("args_json") or "{}"))
                data = resp.data
            except Exception as e:  # SlackApiError carries the response
                data = getattr(getattr(e, "response", None), "data", None) or {"error": str(e)}
            return {"content": [{"type": "text", "text": json.dumps(data)[:8000]}],
                    "is_error": not (isinstance(data, dict) and data.get("ok"))}

        tools.append(slack_lists)

    if agent_key in ("documentor", "pm"):
        @tool(
            "slack_canvas",
            "Create or edit Slack canvases (living docs inside Slack, e.g. a pinned 'AgenticCC Overview' or "
            "'Project Status' canvas). Allowed: " + ", ".join(sorted(CANVAS_METHODS)) + ". args_json is the "
            "method's JSON arguments; document_content uses {\"type\": \"markdown\", \"markdown\": \"...\"}. "
            "Keep the canvas IDs you create in your docs so you can update them later.",
            {"method": str, "args_json": str},
        )
        async def slack_canvas(args):
            method = args["method"]
            if method not in CANVAS_METHODS:
                return {"content": [{"type": "text", "text": f"Refused: {method} not allowed"}], "is_error": True}
            try:
                payload = json.loads(args.get("args_json") or "{}")
                if method == "conversations.canvases.create":
                    cid = payload.get("channel_id", "")
                    if not cid.startswith("C"):
                        payload["channel_id"] = await resolve(cid.lstrip("#")) or cid
                resp = await client.api_call(method, json=payload)
                data = resp.data
            except Exception as e:
                data = getattr(getattr(e, "response", None), "data", None) or {"error": str(e)}
            return {"content": [{"type": "text", "text": json.dumps(data)[:8000]}],
                    "is_error": not (isinstance(data, dict) and data.get("ok"))}

        tools.append(slack_canvas)

    return (create_sdk_mcp_server(name="slack", version="1.0.0", tools=tools),
            [f"mcp__slack__{t.name}" for t in tools])
