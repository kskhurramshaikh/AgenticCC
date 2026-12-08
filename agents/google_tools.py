"""Google tools for ACC PM (and Documentor), acting as the Blockverse Google account with narrow scopes:
• drive.file: only files and folders these tools create (never the rest of your Drive)
• calendar.app.created: only the "AgenticCC" calendar these tools create (never your main calendar)

Credentials (GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET / GOOGLE_REFRESH_TOKEN) stay in this Python process.
Meeting invites go out from the Google account by email, so events with attendees need a human Approve.
Run `python google_auth.py` to (re)create the refresh token.
"""
import json
import os
import time
from pathlib import Path
from typing import Awaitable, Callable

import aiohttp
from claude_agent_sdk import create_sdk_mcp_server, tool

SCOPES = ["https://www.googleapis.com/auth/drive.file", "https://www.googleapis.com/auth/calendar.app.created"]
GOOGLE_AGENTS = {"pm": "full", "documentor": "drive"}  # documentor: Drive/Sheets only, no calendar
TZ = os.getenv("SCHEDULE_TZ", "Asia/Karachi")
Approve = Callable[[str, dict], Awaitable[tuple[bool, str]]]


def _ok(t):
    return {"content": [{"type": "text", "text": t}]}


def _err(t):
    return {"content": [{"type": "text", "text": t}], "is_error": True}


def _schema(props, required):
    return {"type": "object", "properties": props, "required": required}


class GoogleAuth:
    def __init__(self, client_id: str, client_secret: str, refresh_token: str):
        self.cid, self.secret, self.refresh = client_id, client_secret, refresh_token
        self._token, self._exp = None, 0.0

    async def token(self) -> str:
        if self._token and time.time() < self._exp - 60:
            return self._token
        async with aiohttp.ClientSession() as s:
            async with s.post("https://oauth2.googleapis.com/token", data={
                    "client_id": self.cid, "client_secret": self.secret,
                    "refresh_token": self.refresh, "grant_type": "refresh_token"}) as r:
                d = await r.json(content_type=None)
        if "access_token" not in d:
            raise RuntimeError(f"Google auth failed: {d.get('error_description') or d}")
        self._token, self._exp = d["access_token"], time.time() + d.get("expires_in", 3600)
        return self._token

    async def call(self, method: str, url: str, payload=None, params=None):
        async with aiohttp.ClientSession() as s:
            async with s.request(method, url, json=payload, params=params,
                                 headers={"Authorization": f"Bearer {await self.token()}"}) as r:
                body = await r.json(content_type=None) if r.status != 204 else {}
                if r.status >= 300:
                    msg = (body.get("error") or {}).get("message") if isinstance(body, dict) else body
                    raise RuntimeError(f"Google {r.status}: {msg}")
                return body


def make_server(agent_key: str, approve: Approve, auth: "GoogleAuth | None", state_dir: Path):
    mode = GOOGLE_AGENTS.get(agent_key)
    if not auth or not mode:
        return None, []
    state_file = state_dir / "google.json"

    def load():
        try:
            return json.loads(state_file.read_text())
        except Exception:
            return {}

    def save(d):
        state_dir.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(d, indent=1))

    async def folder_id() -> str:
        st = load()
        if st.get("folder_id"):
            return st["folder_id"]
        f = await auth.call("POST", "https://www.googleapis.com/drive/v3/files",
                            {"name": "AgenticCC", "mimeType": "application/vnd.google-apps.folder"})
        st["folder_id"] = f["id"]
        save(st)
        return f["id"]

    tools = []

    @tool("sheets_create", "Create a Google Sheet in the 'AgenticCC' Drive folder (e.g. RAID log, status tracker, "
          "budget). Optionally give tab names and a header row per tab. Returns its ID and link.",
          _schema({"title": {"type": "string"},
                   "tabs": {"type": "array", "items": {"type": "string"}},
                   "headers": {"type": "object", "description": "tab name -> list of column headers"}}, ["title"]))
    async def sheets_create(args):
        try:
            tabs = args.get("tabs") or ["Sheet1"]
            sh = await auth.call("POST", "https://sheets.googleapis.com/v4/spreadsheets", {
                "properties": {"title": args["title"], "timeZone": TZ},
                "sheets": [{"properties": {"title": t}} for t in tabs]})
            sid = sh["spreadsheetId"]
            fid = await folder_id()
            await auth.call("PATCH", f"https://www.googleapis.com/drive/v3/files/{sid}",
                            params={"addParents": fid, "removeParents": "root"})
            for tab, cols in (args.get("headers") or {}).items():
                await auth.call("PUT", f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values/'{tab}'!A1",
                                {"values": [cols]}, params={"valueInputOption": "USER_ENTERED"})
        except Exception as e:
            return _err(str(e))
        return _ok(f"Created '{args['title']}' id={sid} {sh['spreadsheetUrl']}")

    @tool("sheets_read", "Read a range from a Sheet these tools created, e.g. range \"'RAID'!A1:F50\".",
          _schema({"spreadsheet_id": {"type": "string"}, "range": {"type": "string"}}, ["spreadsheet_id", "range"]))
    async def sheets_read(args):
        try:
            d = await auth.call("GET", f"https://sheets.googleapis.com/v4/spreadsheets/{args['spreadsheet_id']}/values/{args['range']}")
        except Exception as e:
            return _err(str(e))
        return _ok("\n".join(" | ".join(map(str, r)) for r in d.get("values", [])) or "(empty)")

    @tool("sheets_append", "Append rows to a Sheet tab, e.g. range \"'RAID'!A1\". rows is a list of rows (lists of cells).",
          _schema({"spreadsheet_id": {"type": "string"}, "range": {"type": "string"},
                   "rows": {"type": "array", "items": {"type": "array", "items": {}}}}, ["spreadsheet_id", "range", "rows"]))
    async def sheets_append(args):
        try:
            d = await auth.call("POST", f"https://sheets.googleapis.com/v4/spreadsheets/{args['spreadsheet_id']}/values/{args['range']}:append",
                                {"values": args["rows"]}, params={"valueInputOption": "USER_ENTERED", "insertDataOption": "INSERT_ROWS"})
        except Exception as e:
            return _err(str(e))
        return _ok(f"Appended {len(args['rows'])} row(s) at {d.get('updates', {}).get('updatedRange')}")

    @tool("sheets_update", "Overwrite a range in a Sheet (e.g. update a status cell or a whole table).",
          _schema({"spreadsheet_id": {"type": "string"}, "range": {"type": "string"},
                   "rows": {"type": "array", "items": {"type": "array", "items": {}}}}, ["spreadsheet_id", "range", "rows"]))
    async def sheets_update(args):
        try:
            d = await auth.call("PUT", f"https://sheets.googleapis.com/v4/spreadsheets/{args['spreadsheet_id']}/values/{args['range']}",
                                {"values": args["rows"]}, params={"valueInputOption": "USER_ENTERED"})
        except Exception as e:
            return _err(str(e))
        return _ok(f"Updated {d.get('updatedRange')}")

    @tool("drive_list", "List the files in the 'AgenticCC' Drive folder (only files these tools created).", _schema({}, []))
    async def drive_list(args):
        try:
            fid = await folder_id()
            d = await auth.call("GET", "https://www.googleapis.com/drive/v3/files",
                                params={"q": f"'{fid}' in parents and trashed=false",
                                        "fields": "files(id,name,mimeType,webViewLink,modifiedTime)"})
        except Exception as e:
            return _err(str(e))
        return _ok("\n".join(f"{f['name']} | {f['id']} | {f.get('webViewLink', '')}" for f in d.get("files", [])) or "Folder is empty.")

    @tool("drive_share", "Share a file from the 'AgenticCC' folder with people (role: reader/commenter/writer). "
          "A human approves first, because Google emails them.",
          _schema({"file_id": {"type": "string"}, "emails": {"type": "array", "items": {"type": "string"}},
                   "role": {"type": "string", "enum": ["reader", "commenter", "writer"]}}, ["file_id", "emails"]))
    async def drive_share(args):
        ok, note = await approve("Google Drive share", {"file": args["file_id"], "with": args["emails"],
                                                        "role": args.get("role") or "reader"})
        if not ok:
            return _err(f"Not approved ({note}).")
        try:
            for e in args["emails"]:
                await auth.call("POST", f"https://www.googleapis.com/drive/v3/files/{args['file_id']}/permissions",
                                {"type": "user", "role": args.get("role") or "reader", "emailAddress": e})
        except Exception as e:
            return _err(str(e))
        return _ok(f"Shared with {', '.join(args['emails'])}")

    tools += [sheets_create, sheets_read, sheets_append, sheets_update, drive_list, drive_share]

    if mode == "full":
        async def calendar_id() -> str:
            st = load()
            if st.get("calendar_id"):
                return st["calendar_id"]
            c = await auth.call("POST", "https://www.googleapis.com/calendar/v3/calendars",
                                {"summary": "AgenticCC", "description": "AgenticCC project calendar (managed by ACC PM)",
                                 "timeZone": TZ})
            st["calendar_id"] = c["id"]
            save(st)
            return c["id"]

        @tool("calendar_list_events", "List upcoming events on the AgenticCC calendar.",
              _schema({"days": {"type": "integer", "description": "how many days ahead (default 14)"}}, []))
        async def calendar_list_events(args):
            try:
                cid = await calendar_id()
                now = time.time()
                d = await auth.call("GET", f"https://www.googleapis.com/calendar/v3/calendars/{cid}/events", params={
                    "timeMin": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                    "timeMax": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 86400 * (args.get("days") or 14))),
                    "singleEvents": "true", "orderBy": "startTime", "timeZone": TZ})
            except Exception as e:
                return _err(str(e))
            return _ok("\n".join(
                f"{ev['start'].get('dateTime', ev['start'].get('date'))} → {ev['end'].get('dateTime', ev['end'].get('date'))} | "
                f"{ev.get('summary', '')} | id={ev['id']} | {', '.join(a['email'] for a in ev.get('attendees', []))}"
                for ev in d.get("items", [])) or "No upcoming events.")

        @tool("calendar_create_event", "Create a meeting on the AgenticCC calendar (times are PST, Asia/Karachi, as "
              "'YYYY-MM-DDTHH:MM'). With attendees, Google emails invites, so a human approves first. meet=true adds a Google Meet link.",
              _schema({"summary": {"type": "string"}, "start": {"type": "string"}, "end": {"type": "string"},
                       "description": {"type": "string"}, "attendees": {"type": "array", "items": {"type": "string"}},
                       "meet": {"type": "boolean"}}, ["summary", "start", "end"]))
        async def calendar_create_event(args):
            attendees = args.get("attendees") or []
            if attendees:
                ok, note = await approve("Calendar invite", {"summary": args["summary"], "start": args["start"],
                                                             "end": args["end"], "attendees": attendees})
                if not ok:
                    return _err(f"Not approved ({note}).")
            body = {"summary": args["summary"], "description": args.get("description", ""),
                    "start": {"dateTime": args["start"][:16] + ":00", "timeZone": TZ},
                    "end": {"dateTime": args["end"][:16] + ":00", "timeZone": TZ},
                    "attendees": [{"email": a} for a in attendees]}
            params = {"sendUpdates": "all" if attendees else "none"}
            if args.get("meet"):
                body["conferenceData"] = {"createRequest": {"requestId": f"acc-{int(time.time())}",
                                                            "conferenceSolutionKey": {"type": "hangoutsMeet"}}}
                params["conferenceDataVersion"] = 1
            try:
                ev = await auth.call("POST", f"https://www.googleapis.com/calendar/v3/calendars/{await calendar_id()}/events",
                                     body, params=params)
            except Exception as e:
                return _err(str(e))
            return _ok(f"Created '{ev.get('summary')}' id={ev['id']} {ev.get('htmlLink', '')} {ev.get('hangoutLink', '')}")

        @tool("calendar_cancel_event", "Cancel an event on the AgenticCC calendar (attendees are notified; a human approves).",
              _schema({"event_id": {"type": "string"}}, ["event_id"]))
        async def calendar_cancel_event(args):
            ok, note = await approve("Calendar cancel", {"event_id": args["event_id"]})
            if not ok:
                return _err(f"Not approved ({note}).")
            try:
                await auth.call("DELETE", f"https://www.googleapis.com/calendar/v3/calendars/{await calendar_id()}/events/{args['event_id']}",
                                params={"sendUpdates": "all"})
            except Exception as e:
                return _err(str(e))
            return _ok("Cancelled.")

        tools += [calendar_list_events, calendar_create_event, calendar_cancel_event]

    return (create_sdk_mcp_server(name="google", version="1.0.0", tools=tools),
            [f"mcp__google__{t.name}" for t in tools])
