"""Telegram access to the agent from your phone.

How it works: this program asks Telegram's servers for new messages ("long polling") and sends the
answers back. Nothing on your computer is opened to the internet. Only chats listed in
TELEGRAM_ALLOWED_CHAT_IDS (in .env) can use the bot; everyone else only gets a "private bot" answer.

Set up (once):
  1. In Telegram open @BotFather, send /newbot, choose a name, and copy the token it gives you.
  2. In .env add:   TELEGRAM_BOT_TOKEN="123456789:AAH..."
  3. Start the agent (python server.py), then send /start to your bot. It tells you your chat id.
  4. In .env add:   TELEGRAM_ALLOWED_CHAT_IDS=123456789      (more than one: separate with commas)
  5. Restart the agent.

Telegram bot chats are NOT end-to-end encrypted: what you send and what the agent answers (including
text it reads from your files) passes through Telegram's servers. Keep two-step verification on for your
Telegram account, and do not ask for anything you would not want to pass through them."""
import http.client
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import date, timedelta
from pathlib import Path

import agent
import apptester
import projectrunner

API_URL = "https://api.telegram.org/bot{token}/{method}"
MAX_MESSAGE_CHARS = 3900          # Telegram allows 4096; leave room
MAX_ASK_CHARS = 2000              # the longest question forwarded to the agent
HISTORY_TURNS = 6                 # how many question/answer pairs of the phone chat the agent is reminded of
HISTORY_ITEM_CHARS = 500
MAX_TASKS_LISTED = 25
LOG_LINES = 15
UNKNOWN_CHAT_COOLDOWN = 60        # seconds between answers to a chat that is not on the list
TOKEN_RE = re.compile(r"^\d{5,12}:[A-Za-z0-9_-]{30,}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _poll_seconds() -> int:
    try:
        value = int(os.getenv("TELEGRAM_POLL_SECONDS", "8"))
    except ValueError:
        value = 8
    return max(1, min(value, 50))  # short on purpose: some connections cut long waits


class TelegramError(Exception):
    """Telegram answered with an error."""

    def __init__(self, code: int, description: str, retry_after: int = 0):
        super().__init__(f"{code}: {description}")
        self.code = code
        self.description = description
        self.retry_after = retry_after


class NetworkProblem(Exception):
    """Could not reach Telegram (internet down, slow, cut off)."""


def plain_text(markdown: str) -> str:
    """The agent writes light Markdown; a phone chat shows plain text, so remove the marks."""
    text = (markdown or "").replace("\r\n", "\n")
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"`([^`\n]+)`", r"\1", text)
    text = re.sub(r"^\s*#{1,6}\s*", "", text, flags=re.M)
    text = re.sub(r"^\s*```\w*\s*$", "", text, flags=re.M)
    return text.strip()


def split_message(text: str, limit: int = MAX_MESSAGE_CHARS) -> list:
    text = (text or "").strip() or "(empty)"
    parts = []
    while len(text) > limit:
        cut = text.rfind("\n", limit // 2, limit)
        if cut <= 0:
            cut = text.rfind(" ", limit // 2, limit)
        if cut <= 0:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    parts.append(text)
    return parts


def parse_ids(raw: str) -> list:
    ids = []
    for piece in re.split(r"[,\s;]+", raw or ""):
        piece = piece.strip()
        if piece.lstrip("-").isdigit():
            ids.append(int(piece))
    return ids


def _log(message: str) -> None:
    print("  [telegram] " + message)


class Bot:
    def __init__(self, token: str, allowed: list, ask, info):
        self.token = token
        self.allowed = set(allowed)
        self.ask = ask          # ask(text, context) -> {"text": ...} or {"busy": True} or {"error": ...}
        self.info = info        # info() -> {"busy", "model", "mode", "last_model"}
        self.offset = 0
        self.username = ""
        self.running = False
        self.error = ""
        self.started = time.time()
        self.history: dict = {}
        self.unknown_seen: dict = {}
        self.thread = None

    # ----- talking to Telegram -----
    def _redact(self, text: str) -> str:
        return str(text).replace(self.token, "***")

    def _request(self, method: str, data: bytes, headers: dict, timeout: float):
        url = API_URL.format(token=self.token, method=method)
        request = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as e:
            body = b""
            try:
                body = e.read()
            except Exception:
                pass
            info = {}
            try:
                info = json.loads(body.decode("utf-8"))
            except ValueError:
                pass
            retry = (info.get("parameters") or {}).get("retry_after", 0) if isinstance(info, dict) else 0
            description = (info.get("description") if isinstance(info, dict) else None) or str(e.reason)
            raise TelegramError(int(e.code), self._redact(description), int(retry or 0))
        except (urllib.error.URLError, http.client.HTTPException, ssl.SSLError, OSError, TimeoutError) as e:
            raise NetworkProblem(self._redact(str(e)) or type(e).__name__)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise NetworkProblem("Telegram sent an answer that could not be read.")
        if not isinstance(payload, dict) or not payload.get("ok"):
            params = (payload.get("parameters") or {}) if isinstance(payload, dict) else {}
            raise TelegramError(int((payload or {}).get("error_code", 0) or 0),
                                self._redact(str((payload or {}).get("description", "unknown error"))),
                                int(params.get("retry_after", 0) or 0))
        return payload.get("result")

    def call(self, method: str, params: dict | None = None, timeout: float = 20):
        data = json.dumps(params or {}).encode("utf-8")
        return self._request(method, data, {"Content-Type": "application/json"}, timeout)

    def send_text(self, chat_id: int, text: str) -> None:
        for part in split_message(text):
            self.call("sendMessage", {"chat_id": chat_id, "text": part, "disable_web_page_preview": True})

    def safe_send(self, chat_id: int, text: str) -> bool:
        try:
            self.send_text(chat_id, text)
            return True
        except (TelegramError, NetworkProblem) as e:
            _log(f"could not send a message ({e})")
            return False

    def send_photo(self, chat_id: int, path: Path, caption: str) -> None:
        data = path.read_bytes()
        boundary = "----agent" + uuid.uuid4().hex

        def field(name: str, value: str) -> bytes:
            return (f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n').encode("utf-8")

        body = field("chat_id", str(chat_id)) + field("caption", caption[:1000])
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="{path.name}"\r\n'
                 "Content-Type: image/png\r\n\r\n").encode("utf-8") + data + f"\r\n--{boundary}--\r\n".encode("utf-8")
        self._request("sendPhoto", body, {"Content-Type": f"multipart/form-data; boundary={boundary}"}, 60)

    def _typing(self, chat_id: int, stop: threading.Event) -> None:
        while True:
            try:
                self.call("sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=10)
            except Exception:
                pass
            if stop.wait(4.0):
                return

    # ----- the polling loop -----
    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, daemon=True, name="telegram")
        self.thread.start()

    def _run(self) -> None:
        backoff = 2
        offline_logged = False
        ready = False
        poll = _poll_seconds()
        while True:
            try:
                if not ready:
                    me = self.call("getMe", timeout=15)
                    self.username = str((me or {}).get("username") or "")
                    latest = self.call("getUpdates", {"offset": -1, "timeout": 0}, timeout=15)
                    if latest:  # messages sent while the agent was off are not carried out later
                        self.offset = int(latest[-1]["update_id"]) + 1
                    ready = True
                    self.running = True
                    self.error = ""
                    _log(f"connected as @{self.username}. Allowed chats: {len(self.allowed) or 'none yet'}.")
                updates = self.call(
                    "getUpdates", {"offset": self.offset, "timeout": poll, "allowed_updates": ["message"]},
                    timeout=poll + 10)
                if offline_logged:
                    _log("the connection to Telegram is back.")
                    offline_logged = False
                backoff = 2
                for update in updates or []:
                    self.offset = int(update["update_id"]) + 1
                    try:
                        self._handle(update)
                    except Exception as e:  # one bad message must never stop the bot
                        _log(f"a message could not be handled ({type(e).__name__}: {self._redact(str(e))[:120]})")
            except TelegramError as e:
                if e.code == 401:
                    self.error = "Telegram refused the token. Check TELEGRAM_BOT_TOKEN in .env."
                    self.running = False
                    _log(self.error)
                    return
                if e.code == 409:
                    _log("another program is already reading this bot's messages (or a webhook is set). "
                         "Close the other one. Trying again in 30 seconds.")
                    time.sleep(30)
                elif e.code == 429:
                    time.sleep(max(e.retry_after, 5))
                else:
                    _log(f"Telegram answered with an error ({e}).")
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 60)
            except NetworkProblem as e:
                if not offline_logged:
                    _log(f"cannot reach Telegram ({e}). Trying again; this line is not repeated.")
                    offline_logged = True
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)
            except Exception as e:
                _log(f"unexpected problem ({type(e).__name__}: {self._redact(str(e))[:120]}).")
                time.sleep(5)

    # ----- one message -----
    def _handle(self, update: dict) -> None:
        msg = update.get("message")
        if not isinstance(msg, dict):
            return
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            return  # groups and channels are ignored
        chat_id = chat.get("id")
        if not isinstance(chat_id, int):
            return
        if int(msg.get("date") or 0) < self.started - 15:
            return  # sent before the agent started
        if chat_id not in self.allowed:
            self._unknown(chat_id)
            return
        text = msg.get("text")
        if not isinstance(text, str) or not text.strip():
            self.safe_send(chat_id, "I only understand text messages for now.")
            return
        text = text.strip()
        if text.startswith("/"):
            word, _, rest = text.partition(" ")
            self._command(chat_id, word[1:].split("@")[0].lower(), rest.strip())
        else:
            self._ask(chat_id, text)

    def _unknown(self, chat_id: int) -> None:
        now = time.time()
        if now - self.unknown_seen.get(chat_id, 0) < UNKNOWN_CHAT_COOLDOWN:
            return
        self.unknown_seen[chat_id] = now
        if len(self.unknown_seen) > 200:
            self.unknown_seen.clear()
        _log(f"a chat that is not on the allowed list wrote to the bot (chat id {chat_id}).")
        self.safe_send(chat_id, f"This bot is private. Your chat id is {chat_id}.\n"
                                "If this is your own bot, add that number to TELEGRAM_ALLOWED_CHAT_IDS in the "
                                ".env file on your computer and restart the agent.")

    def _ask(self, chat_id: int, text: str) -> None:
        text = text[:MAX_ASK_CHARS]
        history = self.history.get(chat_id, [])
        context = ""
        if history:
            context = "Earlier in this phone chat (context only):\n" + "\n".join(
                f"{who}: {said}" for who, said in history[-HISTORY_TURNS * 2:])
        stop = threading.Event()
        threading.Thread(target=self._typing, args=(chat_id, stop), daemon=True).start()
        try:
            result = self.ask(text, context or None)
        except Exception as e:
            result = {"error": f"The agent failed ({str(e)[:150]})."}
        finally:
            stop.set()
        if result.get("busy"):
            self.safe_send(chat_id, "The agent is busy with another request right now. Try again in a minute.")
        elif result.get("error"):
            self.safe_send(chat_id, str(result["error"]))
        else:
            answer = plain_text(result.get("text") or "") or "(The agent had nothing to say.)"
            self.safe_send(chat_id, answer)
            history.append(("You", text[:HISTORY_ITEM_CHARS]))
            history.append(("Agent", answer[:HISTORY_ITEM_CHARS]))
            self.history[chat_id] = history[-HISTORY_TURNS * 2:]

    # ----- commands -----
    def _command(self, chat_id: int, command: str, arg: str) -> None:
        table = {
            "start": self._cmd_help, "help": self._cmd_help, "tasks": self._cmd_tasks, "add": self._cmd_add,
            "done": self._cmd_done, "status": self._cmd_status, "projects": self._cmd_projects,
            "log": self._cmd_log, "test": self._cmd_test, "stop": self._cmd_stop, "new": self._cmd_new,
        }
        handler = table.get(command)
        if handler is None:
            self.safe_send(chat_id, "I do not know that command. Send /help to see the list.")
            return
        handler(chat_id, arg)

    def _cmd_help(self, chat_id: int, arg: str) -> None:
        self.safe_send(chat_id, (
            "Commands:\n"
            "/tasks - your open tasks\n"
            "/add <task> [today|tomorrow|YYYY-MM-DD] - add a task\n"
            "/done <number> - mark a task done\n"
            "/status - what the agent and your projects are doing\n"
            "/projects - your projects and which ones are running\n"
            "/log <project> - the last lines of a running project's log\n"
            "/test <project> - open it at phone size and send a screenshot\n"
            "/stop <project> - stop a running project\n"
            "/new - forget this phone conversation\n\n"
            "Anything else you type is a question for the agent. From the phone it can read your files, "
            "search your knowledge base, calculate, and manage tasks and notes. It cannot change files, run "
            "code or install anything: do that at the computer."))

    def _cmd_tasks(self, chat_id: int, arg: str) -> None:
        tasks = agent.list_tasks("open")["tasks"]
        if not tasks:
            self.safe_send(chat_id, "You have no open tasks.")
            return
        lines = [f"Open tasks ({len(tasks)}):"]
        for t in tasks[:MAX_TASKS_LISTED]:
            due = f" (due {t['due']})" if t["due"] else ""
            high = " [high]" if t["priority"] == "high" else ""
            late = " - OVERDUE" if t["overdue"] else ""
            lines.append(f"#{t['id']} {t['title']}{due}{high}{late}")
        if len(tasks) > MAX_TASKS_LISTED:
            lines.append(f"...and {len(tasks) - MAX_TASKS_LISTED} more")
        self.safe_send(chat_id, "\n".join(lines))

    def _cmd_add(self, chat_id: int, arg: str) -> None:
        words = arg.split()
        due = None
        if words:
            last = words[-1].lower()
            if last == "today":
                due = date.today().isoformat()
                words.pop()
            elif last == "tomorrow":
                due = (date.today() + timedelta(days=1)).isoformat()
                words.pop()
            elif DATE_RE.match(last):
                due = last
                words.pop()
        title = " ".join(words).strip()
        if not title:
            self.safe_send(chat_id, "Write the task after /add, for example:\n/add Call the surveyor tomorrow")
            return
        try:
            result = agent.create_task(title, due)
        except ValueError as e:
            self.safe_send(chat_id, str(e))
            return
        if result.get("error"):
            self.safe_send(chat_id, str(result["error"]))
        elif result.get("status") == "already exists":
            self.safe_send(chat_id, "That task is already on your list.")
        else:
            self.safe_send(chat_id, f"Added #{result['id']}: {result['title']}" +
                           (f" (due {result['due']})" if result.get("due") else ""))

    def _cmd_done(self, chat_id: int, arg: str) -> None:
        if not arg.strip().lstrip("#").isdigit():
            self.safe_send(chat_id, "Send the task number, for example /done 3 (see the numbers with /tasks).")
            return
        result = agent.finish_task(int(arg.strip().lstrip("#")))
        if result.get("error"):
            self.safe_send(chat_id, str(result["error"]))
        elif result.get("status") == "already done":
            self.safe_send(chat_id, f"#{result['id']} was already done.")
        else:
            again = f" The next one is due {result['next_due']}." if result.get("next_due") else ""
            self.safe_send(chat_id, f"Done: {result['title']}.{again}")

    def _cmd_status(self, chat_id: int, arg: str) -> None:
        try:
            info = self.info() or {}
        except Exception:
            info = {}
        lines = ["Agent: " + ("busy with a request" if info.get("busy") else "idle") +
                 f" (model {info.get('model', '?')}, mode {info.get('mode', '?')})"]
        listing = agent.list_tasks("open")
        due_today = sum(1 for t in listing["tasks"] if t["due"] == listing["today"])
        overdue = sum(1 for t in listing["tasks"] if t["overdue"])
        lines.append(f"Tasks: {listing['count']} open, {due_today} due today, {overdue} overdue")
        running = [(name, st) for name, st in projectrunner.all_status().items() if st["running"]]
        if running:
            lines.append("Running projects:")
            for name, st in running:
                lines.append(f"- {name}: {st.get('command') or ''} {st.get('url') or '(waiting for its address)'}".rstrip())
        else:
            lines.append("No project is running.")
        usage = agent.get_usage_today()
        lines.append(f"Today: {usage['requests']} model requests, {usage['tool_calls']} tool runs")
        self.safe_send(chat_id, "\n".join(lines))

    def _cmd_projects(self, chat_id: int, arg: str) -> None:
        folders = agent._project_folders()
        if not folders:
            self.safe_send(chat_id, "There are no project folders yet.")
            return
        status = projectrunner.all_status()
        lines = ["Projects:"]
        for name in folders:
            st = status.get(name)
            mark = " (running" + (f", {st['url']}" if st.get("url") else "") + ")" if st and st["running"] else ""
            lines.append(f"- {name}{mark}")
        self.safe_send(chat_id, "\n".join(lines))

    def _resolve_project(self, arg: str):
        """(project folder name, None) or (None, a message to show)."""
        folders = agent._project_folders()
        wanted = arg.strip().lower()
        if not wanted:
            running = [n for n, st in projectrunner.all_status().items() if st["running"]]
            if len(running) == 1:
                return running[0], None
            return None, "Which project? " + (", ".join(folders) if folders else "There are no project folders yet.")
        exact = [f for f in folders if f.lower() == wanted]
        if exact:
            return exact[0], None
        starts = [f for f in folders if f.lower().startswith(wanted)]
        if len(starts) == 1:
            return starts[0], None
        return None, f"I could not find a project called '{arg.strip()}'. Projects: " + (", ".join(folders) or "none")

    def _cmd_log(self, chat_id: int, arg: str) -> None:
        name, problem = self._resolve_project(arg)
        if problem:
            self.safe_send(chat_id, problem)
            return
        st = projectrunner.status(name, 0)
        if not st.get("known"):
            self.safe_send(chat_id, f"{name} was not started from the Run tab since the agent started, so there is no log.")
            return
        lines = [item["text"] for item in st.get("lines", [])][-LOG_LINES:]
        head = f"{name}: " + ("running" if st.get("running") else f"stopped (exit code {st.get('exit_code')})")
        if st.get("url"):
            head += f" at {st['url']}"
        self.safe_send(chat_id, head + "\n\n" + ("\n".join(lines) if lines else "(the log is empty)"))

    def _cmd_stop(self, chat_id: int, arg: str) -> None:
        name, problem = self._resolve_project(arg)
        if problem:
            self.safe_send(chat_id, problem)
            return
        result = projectrunner.stop(name)
        self.safe_send(chat_id, f"{name} was stopped." if result.get("status") == "stopped"
                       else f"{name} is not running.")

    def _cmd_test(self, chat_id: int, arg: str) -> None:
        name, problem = self._resolve_project(arg)
        if problem:
            self.safe_send(chat_id, problem)
            return
        st = projectrunner.status(name)
        url = st.get("url")
        if not st.get("running") or not url:
            self.safe_send(chat_id, f"{name} is not running. Start it at the computer first (Run tab).")
            return
        if not apptester.is_local_url(url):
            self.safe_send(chat_id, "Only addresses on the computer itself can be tested.")
            return
        self.safe_send(chat_id, f"Testing {name} at {url}. This takes a few seconds...")
        result = apptester.check_page(url, agent.IMAGES_DIR, agent.WORKSPACE, width=390)
        if "error" in result:
            self.safe_send(chat_id, "The test could not run: " + str(result["error"])[:300])
            return
        head = "Page looks fine" if result["ok"] else ("The page is blank" if result["blank_page"] else "Problems found")
        lines = [f"{name}: {head}", f"{result['url']} (status {result.get('status')})"]
        for title, items in (("Crashes", result["page_errors"]), ("Console", result["console_messages"]),
                             ("Failed requests", result["failed_requests"])):
            if items:
                lines.append(title + ":")
                lines += ["- " + str(i)[:200] for i in items[:4]]
        if result.get("layout_note"):
            lines.append(result["layout_note"])
        self.safe_send(chat_id, "\n".join(lines))
        try:
            self.send_photo(chat_id, agent.WORKSPACE / result["screenshot"], f"{name} at phone size")
        except (TelegramError, NetworkProblem, OSError) as e:
            self.safe_send(chat_id, f"The screenshot could not be sent ({e}). It is saved in workspace/{result['screenshot']}.")

    def _cmd_new(self, chat_id: int, arg: str) -> None:
        self.history.pop(chat_id, None)
        self.safe_send(chat_id, "Okay, I forgot this phone conversation. Your saved notes and tasks are untouched.")


BOT = None


def start(ask, info) -> dict:
    """Start the bot when TELEGRAM_BOT_TOKEN is set in .env. Returns what happened (for the console)."""
    global BOT
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return {"configured": False}
    if not TOKEN_RE.match(token):
        message = ("TELEGRAM_BOT_TOKEN does not look like a bot token (it should look like "
                   "123456789:AAH...). The bot was not started.")
        _log(message)
        return {"configured": True, "running": False, "error": message}
    allowed = parse_ids(os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", ""))
    BOT = Bot(token, allowed, ask, info)
    BOT.start()
    return {"configured": True, "allowed": len(allowed)}


def status() -> dict:
    if BOT is None:
        return {"configured": bool(os.getenv("TELEGRAM_BOT_TOKEN", "").strip()), "running": False,
                "username": "", "allowed_chats": 0, "error": ""}
    return {"configured": True, "running": BOT.running, "username": BOT.username,
            "allowed_chats": len(BOT.allowed), "error": BOT.error}