"""In-process Slack tools: post to acc-* channels and READ their history (everyone), Slack Lists (PM),
canvases (Documentor, PM), share_image (Designer: post mockup screenshots into the current thread)."""
import json
import re
from datetime import datetime, timedelta, timezone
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

    # ---------- read-only history (acc-* channels only) ----------
    names: dict[str, str] = {}
    pkt = timezone(timedelta(hours=5))

    async def who(m: dict) -> str:
        uid = m.get("user")
        if not uid:
            return m.get("username") or (m.get("bot_profile") or {}).get("name") or "bot"
        if uid not in names:
            try:
                u = (await client.users_info(user=uid))["user"]
                names[uid] = (u.get("profile") or {}).get("real_name") or u.get("real_name") or u.get("name") or uid
            except Exception:
                names[uid] = uid
        return names[uid]

    async def cid_for(ch: str) -> tuple[str | None, str]:
        ch = ch.strip().lstrip("#")
        if re.fullmatch(r"[CG][A-Z0-9]{6,}", ch):
            info = (await client.conversations_info(channel=ch))["channel"]
            return (ch if info["name"].startswith("acc-") else None), info["name"]
        if not ch.startswith("acc-"):
            return None, ch
        return await resolve(ch), ch

    async def fmt(m: dict, with_replies: bool = True) -> str:
        t = datetime.fromtimestamp(float(m["ts"]), pkt).strftime("%d %b %H:%M")
        for uid in set(re.findall(r"<@(U[A-Z0-9]+)", m.get("text", ""))):
            await who({"user": uid})  # cache the name
        text = re.sub(r"<@(U[A-Z0-9]+)(\|[^>]*)?>", lambda x: "@" + names.get(x.group(1), x.group(1)), m.get("text", ""))
        extra = f"  [thread: {m['reply_count']} replies, thread_ts={m['ts']}]" if with_replies and m.get("reply_count") else ""
        return f"[{t} PST] {await who(m)} (ts={m['ts']}): {text}{extra}"

    def _cap(out: str, limit: int = 15000) -> str:
        return out if len(out) <= limit else out[:limit] + "\n… (truncated; narrow with since_hours/limit or read one thread)"

    @tool(
        "read_channel",
        "Read recent top-level messages in an AgenticCC channel (acc-* only), newest last, with who said it, time "
        "(PST) and thread markers. Use it to catch up on what happened outside your thread (earlier standups, "
        "decisions, other agents' posts). Then use read_thread with a thread_ts to open a conversation.",
        {"type": "object", "properties": {
            "channel": {"type": "string", "description": "channel name like acc-briefs (or its ID)"},
            "limit": {"type": "integer", "description": "max messages, default 30, max 100"},
            "since_hours": {"type": "number", "description": "only messages from the last N hours"}},
         "required": ["channel"]},
    )
    async def read_channel(args):
        try:
            cid, name = await cid_for(args["channel"])
            if not cid:
                return {"content": [{"type": "text", "text": f"Refused or not found: only acc-* channels (got {name})"}], "is_error": True}
            want = min(int(args.get("limit") or 30), 100)
            kw = {"channel": cid, "limit": 200}
            if args.get("since_hours"):
                kw["oldest"] = str(datetime.now(timezone.utc).timestamp() - float(args["since_hours"]) * 3600)
            msgs = [m for m in (await client.conversations_history(**kw))["messages"]
                    if m.get("subtype") not in ("channel_join", "channel_leave")]
            msgs = sorted(msgs, key=lambda m: float(m["ts"]))[-want:]  # newest N, oldest first
            lines = [await fmt(m) for m in msgs]
        except Exception as e:
            return {"content": [{"type": "text", "text": f"Slack read failed: {e}"}], "is_error": True}
        return {"content": [{"type": "text", "text": _cap(f"#{name}, {len(lines)} messages:\n" + "\n".join(lines))}]}

    @tool(
        "read_thread",
        "Read a whole Slack thread (parent message and all replies) in an acc-* channel. thread_ts comes from "
        "read_channel or search_messages.",
        {"type": "object", "properties": {
            "channel": {"type": "string"}, "thread_ts": {"type": "string"}},
         "required": ["channel", "thread_ts"]},
    )
    async def read_thread(args):
        try:
            cid, name = await cid_for(args["channel"])
            if not cid:
                return {"content": [{"type": "text", "text": f"Refused or not found: only acc-* channels (got {name})"}], "is_error": True}
            msgs = (await client.conversations_replies(channel=cid, ts=args["thread_ts"], limit=200))["messages"]
            lines = [await fmt(m, with_replies=False) for m in msgs]
        except Exception as e:
            return {"content": [{"type": "text", "text": f"Slack read failed: {e}"}], "is_error": True}
        return {"content": [{"type": "text", "text": _cap(f"Thread in #{name} ({len(lines)} messages):\n" + "\n".join(lines))}]}

    @tool(
        "search_messages",
        "Find messages containing a word or phrase across all acc-* channels (top-level messages and thread "
        "replies from the last N days, default 14). Case-insensitive. Returns matches with channel and thread_ts.",
        {"type": "object", "properties": {
            "query": {"type": "string"},
            "days": {"type": "number", "description": "how far back, default 14, max 60"}},
         "required": ["query"]},
    )
    async def search_messages(args):
        q = args["query"].lower().strip()
        oldest = str(datetime.now(timezone.utc).timestamp() - min(float(args.get("days") or 14), 60) * 86400)
        hits = []
        try:
            await resolve("acc-")  # fills the channel cache
            for name, cid in sorted(channels.items()):
                if not name.startswith("acc-"):
                    continue
                try:
                    hist = (await client.conversations_history(channel=cid, oldest=oldest, limit=200))["messages"]
                except Exception:
                    continue  # the bot isn't in that channel
                for m in hist:
                    pool = [m]
                    if m.get("reply_count"):
                        pool = (await client.conversations_replies(channel=cid, ts=m["ts"], limit=200))["messages"]
                    for r in pool:
                        if q in r.get("text", "").lower():
                            hits.append(f"#{name} thread_ts={m['ts']} " + await fmt(r, with_replies=False))
                if len(hits) >= 40:
                    break
        except Exception as e:
            return {"content": [{"type": "text", "text": f"Slack search failed: {e}"}], "is_error": True}
        return {"content": [{"type": "text", "text": _cap("\n".join(hits[:40]) or f"No messages containing '{args['query']}'.")}]}

    tools = [post_to_channel, read_channel, read_thread, search_messages]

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
