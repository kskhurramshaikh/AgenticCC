"""AgenticCC agent team: runs every configured agent (one Slack app each) in one process.

Talk to an agent by @mentioning it in a channel thread, or DM it. Agents talk to each other the
same way: an agent's reply that @mentions another agent hands the thread to that agent.
"""
import asyncio
import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler  # noqa: E402
from slack_bolt.async_app import AsyncApp  # noqa: E402

import extra_tools  # noqa: E402
import git_sync  # noqa: E402
import google_tools  # noqa: E402
import render_tools  # noqa: E402
import router  # noqa: E402
import github_tools  # noqa: E402
import slack_tools  # noqa: E402
from agent_runner import PRODUCT_DIR, run_turn  # noqa: E402
from approvals import ApprovalBroker  # noqa: E402
from config import SPECS, SPECS_BY_KEY, AgentSpec  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("acc")

STATE_DIR = Path(__file__).resolve().parent / "state"
STATE_DIR.mkdir(exist_ok=True)
APPROVERS = {u.strip() for u in os.getenv("APPROVER_IDS", "").split(",") if u.strip()}
APPROVAL_TIMEOUT = int(os.getenv("APPROVAL_TIMEOUT", "1800"))
MAX_BOT_HOPS = int(os.getenv("MAX_BOT_HOPS", "8"))
_MAX_TURNS_AT_ONCE = int(os.getenv("MAX_CONCURRENT_TURNS", "0"))  # 0 = unlimited (local); set on Render
TURN_SLOTS = asyncio.Semaphore(_MAX_TURNS_AT_ONCE) if _MAX_TURNS_AT_ONCE > 0 else None
TZ = ZoneInfo(os.getenv("SCHEDULE_TZ", "Asia/Karachi"))
REPO_ROOT = PRODUCT_DIR.parent
JOURNAL_DIR = PRODUCT_DIR / "docs" / "journal"

# Secrets stay in this Python process. They're removed from os.environ so the agents' shells
# (which inherit the environment) can never read Slack or GitHub tokens.
GITHUB_TOKENS = {k: os.environ.pop(f"{k.upper()}_GITHUB_TOKEN", "").strip() for k in ("developer", "pm", "pm_projects")}
GITHUB_TOKENS = {k: v for k, v in GITHUB_TOKENS.items() if v and not v.endswith("...")}
_G = {k: os.environ.pop(f"GOOGLE_{k}", "").strip() for k in ("CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN")}
GOOGLE_AUTH = google_tools.GoogleAuth(_G["CLIENT_ID"], _G["CLIENT_SECRET"], _G["REFRESH_TOKEN"]) if all(_G.values()) else None
_RK = os.environ.pop("RENDER_API_KEY", "").strip()
RENDER = (render_tools.Render(_RK, os.getenv("RENDER_WORKSPACE_ID", ""), os.getenv("RENDER_SERVICE_PREFIX", "acc-"))
          if _RK and os.getenv("RENDER_WORKSPACE_ID") else None)
SLACK_TOKENS = {s.key: (os.environ.pop(f"{s.key.upper()}_SLACK_BOT_TOKEN", ""),
                        os.environ.pop(f"{s.key.upper()}_SLACK_APP_TOKEN", "")) for s in SPECS}

SYNC: "git_sync.GitSync | None" = None   # set in main() when the Developer GitHub token is present

# Agent-to-agent turns per thread since a human last spoke. Shared by all agents (same process).
_thread_hops: dict[str, int] = {}


class ThreadState:
    """Per agent: {channel:thread -> {"session": id, "last_ts": ts}}."""

    def __init__(self, path: Path):
        self.path = path
        self.data = json.loads(path.read_text()) if path.exists() else {}

    def get(self, key: str) -> dict:
        return self.data.get(key, {})

    def set(self, key: str, **values) -> None:
        self.data.setdefault(key, {}).update({k: v for k, v in values.items() if v})
        self.path.write_text(json.dumps(self.data, indent=1))


def _chunks(text: str, size: int = 3800):
    while text:
        cut = text.rfind("\n", 0, size) if len(text) > size else len(text)
        cut = cut if cut > 0 else size
        yield text[:cut]
        text = text[cut:].lstrip("\n")


class AgentBot:
    def __init__(self, spec: AgentSpec, roster: dict[str, str]):
        bot_token, self.app_token = SLACK_TOKENS[spec.key]
        self.spec = spec
        self.roster = roster                          # agent key -> Slack user id (all agents)
        self.app = AsyncApp(token=bot_token)
        self.client = self.app.client
        self.broker = ApprovalBroker(self.client, APPROVERS, APPROVAL_TIMEOUT)
        self.names: dict[str, str] = {}               # Slack user id -> display name (journal)
        self.channel_names: dict[str, str] = {}
        self.state = ThreadState(STATE_DIR / f"{spec.key}.json")
        self.user_id: str | None = None
        self.bot_id: str | None = None
        self.locks: dict[str, asyncio.Lock] = {}
        self.tasks: set[asyncio.Task] = set()
        self._register()

    # ---------- Slack wiring ----------
    def _register(self) -> None:
        app = self.app

        @app.event("app_mention")
        async def on_mention(event):
            if event.get("bot_id"):
                return  # mentions by other agents are handled in on_message
            self._spawn(event)

        @app.event("message")
        async def on_message(event):
            if event.get("subtype") not in (None, "bot_message"):
                return
            if self.spec.key == "documentor" and event.get("channel_type") in ("channel", "group"):
                await self._journal(event)
            if event.get("user") == self.user_id or (self.bot_id and event.get("bot_id") == self.bot_id):
                return  # my own message
            if event.get("bot_id"):
                # Another ACC agent @mentioned me: that's a handoff.
                if event.get("user") in self.roster.values() and f"<@{self.user_id}>" in event.get("text", ""):
                    self._spawn(event)
                return
            if event.get("channel_type") == "im":
                self._spawn(event)

        @app.action("acc_approve")
        async def on_approve(ack, body):
            await ack()
            await self._click(body, True)

        @app.action("acc_deny")
        async def on_deny(ack, body):
            await ack()
            await self._click(body, False)

    async def _click(self, body: dict, approved: bool) -> None:
        err = self.broker.resolve(body["actions"][0]["value"], body["user"]["id"], approved)
        if err:
            await self.client.chat_postEphemeral(channel=body["channel"]["id"], user=body["user"]["id"],
                                                 text=f"Can't record that: {err}.")

    def _spawn(self, event: dict) -> None:
        t = asyncio.create_task(self._turn(event))
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)

    # ---------- Documentor: journal every channel message (no model call, no cost) ----------
    async def _name(self, uid: str | None) -> str:
        if not uid:
            return "unknown"
        if uid not in self.names:
            try:
                u = (await self.client.users_info(user=uid))["user"]
                self.names[uid] = u.get("real_name") or u.get("name") or uid
            except Exception:
                self.names[uid] = uid
        return self.names[uid]

    async def _channel_name(self, cid: str) -> str:
        if cid not in self.channel_names:
            try:
                self.channel_names[cid] = (await self.client.conversations_info(channel=cid))["channel"]["name"]
            except Exception:
                self.channel_names[cid] = cid
        return self.channel_names[cid]

    async def _journal(self, event: dict) -> None:
        try:
            when = datetime.fromtimestamp(float(event["ts"]), TZ)
            JOURNAL_DIR.mkdir(parents=True, exist_ok=True)
            path = JOURNAL_DIR / f"{when:%Y-%m-%d}.md"
            who = await self._name(event.get("user"))
            chan = await self._channel_name(event["channel"])
            where = f"#{chan}" + (f" (thread {event['thread_ts']})" if event.get("thread_ts") else "")
            text = (event.get("text") or "").replace("\n", "\n  ")
            if not path.exists():
                path.write_text(f"# Journal {when:%Y-%m-%d} (PST)\n\nRaw log of every message in the acc-* "
                                "channels. ACC Documentor turns this into real docs.\n\n", encoding="utf-8")
            with path.open("a", encoding="utf-8") as f:
                f.write(f"- {when:%H:%M} {where} *{who}*: {text}\n")
        except Exception:
            log.exception("journal write failed")

    # ---------- scheduled turns (Documentor daily run, PM standup) ----------
    async def scheduled_turn(self, channel_name: str, kickoff: str, instruction: str) -> None:
        cid = None
        try:
            for c in (await self.client.conversations_list(types="public_channel,private_channel", limit=200))["channels"]:
                if c["name"] == channel_name:
                    cid = c["id"]
        except Exception:
            log.exception("channel lookup failed")
        if not cid:
            log.warning("%s: channel #%s not found for scheduled turn", self.spec.key, channel_name)
            return
        msg = await self.client.chat_postMessage(channel=cid, text=kickoff)
        await self._turn({"channel": cid, "ts": msg["ts"], "user": "scheduler", "text": instruction})

    # ---------- one turn ----------
    def _team_header(self) -> str:
        lines = [f"• {SPECS_BY_KEY[k].name} <@{uid}>: {SPECS_BY_KEY[k].title}{'  ← you' if k == self.spec.key else ''}"
                 for k, uid in self.roster.items()]
        humans = ", ".join(f"<@{u}>" for u in APPROVERS) or "anyone in the channel"
        return "Your team on Slack:\n" + "\n".join(lines) + f"\nHuman approvers: {humans}\n\n"

    async def _history(self, channel: str, thread_ts: str, since: str | None, current_ts: str) -> str:
        if thread_ts == current_ts:
            return ""  # top-level message, nothing earlier in its thread
        try:
            resp = await self.client.conversations_replies(channel=channel, ts=thread_ts, limit=100)
        except Exception:
            return ""
        msgs = [m for m in resp["messages"]
                if m["ts"] != current_ts and m.get("user") != self.user_id
                and (since is None or float(m["ts"]) > float(since))]
        if not msgs:
            return ""
        head = "Earlier in this thread" if since is None else "New in this thread since your last turn"
        return head + ":\n" + "\n".join(f"<@{m.get('user', '?')}>: {m.get('text', '')}" for m in msgs[-40:]) + "\n\n"

    async def _post(self, channel: str, thread_ts: str, text: str) -> None:
        for part in _chunks(text):
            await self.client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=part)

    async def _turn(self, event: dict) -> None:
        channel = event["channel"]
        thread_ts = event.get("thread_ts") or event["ts"]
        key = f"{channel}:{thread_ts}"

        if event.get("bot_id"):
            _thread_hops[key] = _thread_hops.get(key, 0) + 1
            if _thread_hops[key] > MAX_BOT_HOPS:
                if _thread_hops[key] == MAX_BOT_HOPS + 1:
                    await self._post(channel, thread_ts,
                                     f":pause_button: The agents have handed this thread back and forth {MAX_BOT_HOPS} "
                                     "times without a human. Pausing here; a human @mention resumes.")
                return
        else:
            _thread_hops[key] = 0

        async with self.locks.setdefault(key, asyncio.Lock()):
            try:
                await self.client.reactions_add(channel=channel, timestamp=event["ts"], name="eyes")
            except Exception:
                pass

            st = self.state.get(key)
            history = await self._history(channel, thread_ts, st.get("last_ts"), event["ts"])
            prompt = (self._team_header() + history +
                      f"[New message to you from <@{event.get('user')}> in <#{channel}>]\n{event.get('text', '')}")

            ceiling = os.getenv(f"{self.spec.key.upper()}_MODEL", self.spec.default_model)
            model, tier, why = await router.choose_model(self.spec.key, self.spec.title, ceiling,
                                                         event.get("text", ""), scheduled=event.get("user") == "scheduler")
            log.info("%s routed to %s (%s: %s)", self.spec.key, model, tier, why)
            footer = f"\n_{router.short_name(model)} · {tier}_" if os.getenv("MODEL_FOOTER", "1") == "1" else ""

            async def post(text: str) -> None:
                await self._post(channel, thread_ts, text + footer)

            async def approve(tool_name: str, tool_input: dict):
                return await self.broker.request(channel, thread_ts, tool_name, tool_input)

            slack_srv, slack_names = slack_tools.make_server(self.client, self.spec.key, channel, thread_ts, PRODUCT_DIR)
            gh_srv, gh_names = github_tools.make_server(self.spec.key, approve, GITHUB_TOKENS, REPO_ROOT)
            dg_srv, dg_names = extra_tools.make_diagram_server(self.spec.key, PRODUCT_DIR)
            go_srv, go_names = google_tools.make_server(self.spec.key, approve, GOOGLE_AUTH, STATE_DIR)
            rd_srv, rd_names = render_tools.make_server(self.spec.key, approve, RENDER)
            ext_srvs, ext_allowed = extra_tools.external_servers(self.spec.key)
            servers = {"slack": slack_srv, **({"github": gh_srv} if gh_srv else {}),
                       **({"diagrams": dg_srv} if dg_srv else {}), **({"google": go_srv} if go_srv else {}),
                       **({"render": rd_srv} if rd_srv else {}),
                       **ext_srvs}

            ok = True
            try:
                if TURN_SLOTS:
                    async with TURN_SLOTS:  # waits here if MAX_CONCURRENT_TURNS agents are already working
                        sid = await run_turn(self.spec, prompt, st.get("session"), post, approve, servers,
                                             slack_names + gh_names + dg_names + go_names + rd_names + ext_allowed,
                                             model=model)
                else:
                    sid = await run_turn(self.spec, prompt, st.get("session"), post, approve,
                                         servers, slack_names + gh_names + dg_names + go_names + rd_names + ext_allowed,
                                         model=model)
                self.state.set(key, session=sid, last_ts=event["ts"])
            except Exception as e:  # surface failures instead of going silent
                ok = False
                log.exception("%s turn failed", self.spec.key)
                await post(f":x: I hit an error: `{type(e).__name__}: {e}`")

            if SYNC:
                SYNC.poke()  # push docs / pull remote changes right after every turn

            try:
                await self.client.reactions_remove(channel=channel, timestamp=event["ts"], name="eyes")
                await self.client.reactions_add(channel=channel, timestamp=event["ts"],
                                                name="white_check_mark" if ok else "x")
            except Exception:
                pass

    async def start(self) -> None:
        auth = await self.client.auth_test()
        self.user_id, self.bot_id = auth["user_id"], auth.get("bot_id")
        self.roster[self.spec.key] = self.user_id
        await AsyncSocketModeHandler(self.app, self.app_token).connect_async()
        log.info("%s online as %s", self.spec.name, self.user_id)


async def _start_design_preview() -> None:
    """Serves ONLY product/design/ on localhost so ACC Designer's browser can open its mockups.
    (Playwright blocks file:// URLs, and unblocking them would expose every file on this PC.)"""
    from aiohttp import web
    design = PRODUCT_DIR / "design"
    design.mkdir(parents=True, exist_ok=True)
    port = int(os.getenv("DESIGN_PREVIEW_PORT", "8770"))
    web_app = web.Application()
    web_app.router.add_static("/", str(design), show_index=True, follow_symlinks=False)
    runner = web.AppRunner(web_app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    log.info("Design preview: http://127.0.0.1:%s/ (serves product/design only)", port)


async def main() -> None:
    roster: dict[str, str] = {}
    bots = [AgentBot(s, roster) for s in SPECS
            if SLACK_TOKENS[s.key][0].startswith("xoxb-") and SLACK_TOKENS[s.key][1].startswith("xapp-")]
    if not bots:
        raise SystemExit("No agent tokens found in .env")
    for b in bots:
        await b.start()
    log.info("Team online: %s", ", ".join(b.spec.name for b in bots))
    if any(b.spec.key == "designer" for b in bots):
        await _start_design_preview()
    log.info("GitHub tools: %s", ", ".join(GITHUB_TOKENS) or "none (no tokens set)")
    log.info("Google tools (PM: Sheets/Drive/Calendar, Documentor: Sheets/Drive): %s",
             "on" if GOOGLE_AUTH else "off (set GOOGLE_CLIENT_ID/SECRET, run google_auth.py)")
    log.info("Render tools (DevOps, services '%s*' only): %s", os.getenv("RENDER_SERVICE_PREFIX", "acc-"),
             "on" if RENDER else "off (set RENDER_API_KEY and RENDER_WORKSPACE_ID)")
    import shutil
    if os.getenv("PLAYWRIGHT_ENABLED", "1") == "1":
        if os.getenv("PLAYWRIGHT_MCP_CMD") or shutil.which("npx"):
            log.info("Browser for Tester and Designer (Playwright): on")
        else:
            log.warning("Browser for Tester and Designer (Playwright): OFF. Node.js/npx not found. Install Node.js LTS "
                        "(winget install OpenJS.NodeJS.LTS), then run: npx -y playwright install chromium")
    by_key = {b.spec.key: b for b in bots}
    jobs = []
    if "documentor" in by_key and os.getenv("DOC_RUN_TIME"):
        jobs.append(_daily(os.environ["DOC_RUN_TIME"], False, by_key["documentor"].scheduled_turn, "acc-docs",
                           ":memo: Daily documentation run",
                           "Scheduled daily documentation run. Read today's journal in docs/journal/, the git log and "
                           "diffs since your last run, and update the docs per your role. Then post a short summary "
                           "of what you documented in this thread."))
    if "pm" in by_key and os.getenv("PM_STANDUP_TIME"):
        jobs.append(_daily(os.environ["PM_STANDUP_TIME"], True, by_key["pm"].scheduled_turn, "acc-briefs",
                           ":calendar: Daily standup",
                           "Scheduled daily standup. Check GitHub issues and milestones, the project board, "
                           "yesterday's journal and the last 24 hours of #acc-briefs and #acc-dev (read_channel); "
                           "post the standup (done, in progress, blocked, decisions needed, risks) in this thread, "
                           "@mentioning only owners who must act. Also save the same standup to "
                           "docs/pm/standups/YYYY-MM-DD.md (today's date in PST) so it can be found and re-posted later."))
    global SYNC
    if GITHUB_TOKENS.get("developer") and (REPO_ROOT / ".git").exists():
        announcer = by_key.get("developer") or bots[0]

        async def dev_channel() -> str | None:
            for c in (await announcer.client.conversations_list(types="public_channel,private_channel", limit=200))["channels"]:
                if c["name"] == "acc-dev":
                    return c["id"]
            return None

        async def notify(text: str) -> None:
            cid = await dev_channel()
            if cid:
                await announcer.client.chat_postMessage(channel=cid, text=text)

        async def ask_push(summary: str, details: str) -> bool:
            cid = await dev_channel()
            if not cid:
                return False
            msg = await announcer.client.chat_postMessage(
                channel=cid, text=f":arrows_counterclockwise: *Git sync*: {summary}. Push them to GitHub?")
            ok, _ = await announcer.broker.request(cid, msg["ts"], "git push (sync)", {"command": details})
            return ok

        SYNC = git_sync.GitSync(REPO_ROOT, GITHUB_TOKENS["developer"], notify, ask_push)
        jobs.append(SYNC.run_forever(int(os.getenv("GIT_SYNC_INTERVAL", "300"))))
        log.info("Git sync on: every %ss and after each agent turn", os.getenv("GIT_SYNC_INTERVAL", "300"))
    else:
        log.warning("Git sync off: needs DEVELOPER_GITHUB_TOKEN and a git repo at %s", REPO_ROOT)
    await asyncio.gather(asyncio.Event().wait(), *jobs)


async def _daily(hhmm: str, weekdays_only: bool, fn, *args) -> None:
    """Run fn(*args) every day at hh:mm in SCHEDULE_TZ (Mon-Fri if weekdays_only)."""
    h, m = (int(x) for x in hhmm.split(":"))
    while True:
        now = datetime.now(TZ)
        nxt = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        while weekdays_only and nxt.weekday() >= 5:
            nxt += timedelta(days=1)
        await asyncio.sleep((nxt - now).total_seconds())
        try:
            await fn(*args)
        except Exception:
            log.exception("scheduled job failed")


if __name__ == "__main__":
    asyncio.run(main())
