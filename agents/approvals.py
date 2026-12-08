"""Human-in-the-loop approvals: risky tool calls pause until a human clicks Approve/Deny in Slack."""
import asyncio
import json
import uuid


def _summarize(tool_name: str, tool_input: dict) -> str:
    if tool_name == "Bash":
        body = tool_input.get("command", "")
    elif tool_name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        body = tool_input.get("file_path") or tool_input.get("notebook_path", "")
    else:
        body = json.dumps(tool_input, indent=1, default=str)
    if len(body) > 2400:
        body = body[:2400] + "\n…(truncated)"
    return body


class ApprovalBroker:
    def __init__(self, client, approvers: set[str], timeout: int = 1800):
        self.client = client
        self.approvers = approvers
        self.timeout = timeout
        self.pending: dict[str, asyncio.Future] = {}

    async def request(self, channel: str, thread_ts: str, tool_name: str, tool_input: dict) -> tuple[bool, str]:
        rid = uuid.uuid4().hex[:10]
        fut = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        detail = _summarize(tool_name, tool_input)
        who = " ".join(f"<@{u}>" for u in self.approvers) if self.approvers else "anyone"
        blocks = [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f":raised_hand: *Approval needed*: `{tool_name}` (approvers: {who})\n```{detail}```",
                },
            },
            {
                "type": "actions",
                "elements": [
                    {"type": "button", "text": {"type": "plain_text", "text": "Approve"},
                     "style": "primary", "action_id": "acc_approve", "value": rid},
                    {"type": "button", "text": {"type": "plain_text", "text": "Deny"},
                     "style": "danger", "action_id": "acc_deny", "value": rid},
                ],
            },
        ]
        msg = await self.client.chat_postMessage(
            channel=channel, thread_ts=thread_ts, text=f"Approval needed: {tool_name}", blocks=blocks
        )
        try:
            approved, user = await asyncio.wait_for(fut, timeout=self.timeout)
            note = f"{'approved' if approved else 'denied'} by <@{user}>"
        except asyncio.TimeoutError:
            approved, note = False, f"no response in {self.timeout // 60} min, auto-denied"
        finally:
            self.pending.pop(rid, None)

        icon = ":white_check_mark:" if approved else ":no_entry:"
        await self.client.chat_update(
            channel=channel,
            ts=msg["ts"],
            text=f"{tool_name}: {note}",
            blocks=[{"type": "section", "text": {"type": "mrkdwn",
                     "text": f"{icon} `{tool_name}` {note}\n```{detail}```"}}],
        )
        return approved, note

    def resolve(self, rid: str, user: str, approved: bool) -> str | None:
        """Returns an error string if the click can't be honoured, else None."""
        if self.approvers and user not in self.approvers:
            return "you're not on the approver list"
        fut = self.pending.get(rid)
        if not fut or fut.done():
            return "this request already closed"
        fut.set_result((approved, user))
        return None
