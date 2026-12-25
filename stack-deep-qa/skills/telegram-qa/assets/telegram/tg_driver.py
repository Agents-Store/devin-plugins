"""The Telethon driver of the `~~tg-user` contract. It runs inside the pinned `python-slim` image as `qa-<run>-tguser`, mounted read-only with the `telethon` site, and reaches the Telegram TEST data
centres through the relay's SOCKS5 port, never any other way. The host never imports it: `tg_user.py` and `tg_accounts.py` start it and read what it wrote.

    python3 /driver/tg_driver.py OP ROLE

The arguments of the operation are the JSON object in `/io/args.json` (never on the command line), the answer is the JSON object `/io/result.json`, and the session is the file
`/session/<ROLE>.session` (a Telethon `StringSession`, written by `signup`, read-only afterwards). The credentials reach the process by NAME only: `TG_TEST_API_ID` and `TG_TEST_API_HASH`. The one
chat the driver may talk to is named by `QA_TG_CHATS` (a comma-separated list of usernames: the bot under test; `BotFather` while an account makes its bot); any other chat is `not_in_scope`.

Operations are the contract in `references/tg-user-contract.md`: `describe`, `open_dialog`, `send_text`, `press_button`, `read_last`, `wait_reply`, `upload_file`, `read_entities`, `inline_query`;
and the two that only `tg_accounts.py` uses: `signup` and `whoami`. Every answer is one JSON object; an error is `{"error": "flood_wait" | "unsupported" | "timeout" | "not_in_scope" |
"forbidden_tool", "wait_seconds"?, "detail"?}`. Pacing: one message a second to a chat; a `FloodWaitError` of at most `FLOOD_SLEEP_MAX` seconds is slept once and the call is made again, a longer
one is returned (`flood_wait`, with `wait_seconds`) and never retried; the client itself sleeps through the shorter ones (`flood_sleep_threshold`).

Everything Telegram says (a reply, a button, a name) is hostile text: this file only bounds it (`MAX_TEXT`, `MAX_ITEMS`); the host cleans and masks it before it is kept. The Telethon objects are
reached through a seam (`Driver(client, tl)`), so the logic here is tested with no Telegram and no network.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import json
import os
import re
import time
from datetime import timezone
from typing import Any, Callable, Dict, List, Optional, Sequence

DRIVER = "telethon"
ENVIRONMENTS = ["test"]                       # the public driver reaches the Telegram test environment only
CONTRACT_OPS = ("describe", "open_dialog", "send_text", "press_button", "read_last", "wait_reply", "upload_file", "read_entities", "inline_query")
ACCOUNT_OPS = ("signup", "whoami")            # used by `tg_accounts.py`, never by a test flow
CAPABILITIES = ["send_text", "press_button_text", "press_button_data", "forged_callback_data", "read_buttons", "read_entities", "wait_reply", "upload_file", "inline_query", "edited_flag",
                "answer_text", "start_param"]
FLOOD_SLEEP_MAX = 60                          # seconds: a flood wait up to this is slept, a longer one is returned
SEND_INTERVAL = 1.0                           # seconds between two messages to one chat (Telegram's own guidance for a single chat)
MAX_TEXT = 4096
MAX_ITEMS = 50
MAX_BUTTONS = 100
SESSION_DIR = "/session"
IO_DIR = "/io"
PINS = "/driver/test-dcs.json"
RELAY_HOST = "tgrelay"
RELAY_PORT = 1080
DEFAULT_DC = 2
CONNECT_TIMEOUT = 15
_USERNAME_RE = re.compile(r"@?([A-Za-z][A-Za-z0-9_]{2,31})", re.ASCII)
_TEST_PHONE_RE = re.compile(r"99966[123][0-9]{4}", re.ASCII)         # Telegram's test numbers: 99966, the data centre digit, four digits
PACING = {"per_chat_interval_s": SEND_INTERVAL, "flood_sleep_max_s": FLOOD_SLEEP_MAX, "max_messages_read": MAX_ITEMS}


def describe() -> Dict[str, Any]:
    """What `describe` answers: the contract's own shape, with nothing but constants."""
    return {"driver": DRIVER, "environments": list(ENVIRONMENTS), "capabilities": list(CAPABILITIES), "pacing": dict(PACING), "ops": list(CONTRACT_OPS)}


def error(kind: str, **extra: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {"error": kind}
    out.update({k: v for k, v in extra.items() if v is not None})
    return out


def username_of(value: object) -> Optional[str]:
    """`name` of `@name` or `name` (a Telegram username: 3 to 32 letters, digits and `_`, starting with a letter), lower case; None for anything else."""
    found = _USERNAME_RE.fullmatch(value) if isinstance(value, str) else None
    return found.group(1).lower() if found else None


class Pacer:
    """At most one message a second to one chat: `wait(chat)` sleeps what is left of the interval, with the clock and the sleep given (a test passes a fake pair)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep, interval: float = SEND_INTERVAL) -> None:
        self.clock, self.sleep, self.interval = clock, sleep, interval
        self.last: Dict[str, float] = {}

    def wait(self, chat: str) -> float:
        now = self.clock()
        due = self.last.get(chat)
        slept = 0.0
        if due is not None and now - due < self.interval:
            slept = self.interval - (now - due)
            self.sleep(slept)
        self.last[chat] = self.clock()
        return slept


def _text(value: object, limit: int = MAX_TEXT) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _kind_of(button: Any) -> str:
    name = type(button).__name__
    return {"KeyboardButtonCallback": "callback", "KeyboardButtonUrl": "url", "KeyboardButtonSwitchInline": "switch_inline", "KeyboardButtonWebView": "web_app",
            "KeyboardButtonSimpleWebView": "web_app", "KeyboardButton": "text", "KeyboardButtonBuy": "buy", "KeyboardButtonCopy": "copy", "KeyboardButtonUrlAuth": "url_auth"}.get(name, "other")


def buttons_of(message: Any) -> List[List[Dict[str, Any]]]:
    """The rows of inline or reply buttons of a message as `{text, kind, data?, data_hex?, url?}`; callback data is text when it is UTF-8 and always `data_hex` too."""
    markup = getattr(message, "reply_markup", None)
    rows: List[List[Dict[str, Any]]] = []
    count = 0
    for row in (getattr(markup, "rows", None) or [])[:MAX_ITEMS]:
        out: List[Dict[str, Any]] = []
        for button in (getattr(row, "buttons", None) or [])[:MAX_ITEMS]:
            if count >= MAX_BUTTONS:
                break
            count += 1
            item: Dict[str, Any] = {"text": _text(getattr(button, "text", ""), 200), "kind": _kind_of(button)}
            data = getattr(button, "data", None)
            if isinstance(data, (bytes, bytearray)):
                item["data_hex"] = bytes(data).hex()
                try:
                    item["data"] = bytes(data).decode("utf-8")
                except UnicodeDecodeError:
                    pass
            url = getattr(button, "url", None)
            if isinstance(url, str):
                item["url"] = url[:500]
            out.append(item)
        rows.append(out)
    return rows


def entities_of(message: Any) -> List[Dict[str, Any]]:
    found = []
    for entity in (getattr(message, "entities", None) or [])[:MAX_ITEMS * 4]:
        item: Dict[str, Any] = {"type": type(entity).__name__, "offset": int(getattr(entity, "offset", 0)), "length": int(getattr(entity, "length", 0))}
        url = getattr(entity, "url", None)
        if isinstance(url, str):
            item["url"] = url[:500]
        found.append(item)
    return found


def message_of(message: Any) -> Dict[str, Any]:
    """One message as the contract's shape: `{message_id, from_bot, text, entities?, buttons, edited, date}`."""
    sender = getattr(message, "sender", None)
    date = getattr(message, "date", None)
    return {"message_id": int(message.id), "from_bot": bool(getattr(sender, "bot", False)), "text": _text(getattr(message, "message", "")),
            "entities": entities_of(message), "buttons": buttons_of(message), "edited": getattr(message, "edit_date", None) is not None,
            "date": date.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if hasattr(date, "astimezone") else None}


class Driver:
    """The operations over a connected client. `client` is a Telethon `TelegramClient`; `tl` is the seam to the parts of Telethon the driver names (`GetBotCallbackAnswerRequest`, `errors`, ...),
    so a test passes fakes."""

    def __init__(self, client: Any, tl: Any, allowed: Sequence[str], *, pacer: Optional[Pacer] = None, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.client, self.tl = client, tl
        self.allowed = frozenset(a for a in (username_of(x) for x in allowed) if a)
        self.sleep, self.clock = sleep, clock
        self.pacer = pacer if pacer is not None else Pacer(clock, sleep)

    # ---- the one door of every call to Telegram: scope, pacing and flood waits
    def _chat(self, value: object) -> Optional[str]:
        name = username_of(value)
        return name if name is not None and name in self.allowed else None

    def call(self, chat: str, function: Callable[[], Any], *, paced: bool = True) -> Any:
        """Run `function` for `chat`: paced to one message a second, a flood wait of at most `FLOOD_SLEEP_MAX` seconds slept once and the call made again, a longer one raised as `_Flood`."""
        for attempt in (0, 1):
            if paced:
                self.pacer.wait(chat)
            try:
                return function()
            except Exception as exc:                                                  # noqa: BLE001 - classified below; anything else is re-raised
                seconds = self._flood_seconds(exc)
                if seconds is None:
                    raise
                if seconds > FLOOD_SLEEP_MAX or attempt == 1:
                    raise _Flood(seconds) from None
                self.sleep(seconds + 1)
        raise AssertionError("unreachable")

    def _flood_seconds(self, exc: BaseException) -> Optional[int]:
        flood = getattr(getattr(self.tl, "errors", None), "FloodWaitError", None)
        if flood is not None and isinstance(exc, flood):
            seconds = getattr(exc, "seconds", None)
            return int(seconds) if isinstance(seconds, int) and not isinstance(seconds, bool) else FLOOD_SLEEP_MAX + 1
        return None

    def run(self, op: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if op == "describe":
            return describe()
        if op not in CONTRACT_OPS and op not in ACCOUNT_OPS:
            return error("forbidden_tool", detail="not an operation of the contract")
        handler = getattr(self, "op_" + op, None)
        if handler is None:
            return error("unsupported")
        try:
            return handler(args)
        except _Flood as flood:
            return error("flood_wait", wait_seconds=flood.seconds)
        except _Refused as refused:
            return error(refused.kind, detail=refused.detail)
        except TimeoutError:
            return error("timeout")
        except Exception as exc:                                                       # noqa: BLE001 - a Telegram RPC error is an answer, not a crash
            timeout = getattr(getattr(self.tl, "errors", None), "TimeoutError", None)
            if (timeout is not None and isinstance(exc, timeout)) or type(exc).__name__ in ("TimeoutError", "ReadTimeoutError"):
                return error("timeout")
            return error("rpc_error", detail="%s: %s" % (type(exc).__name__, str(exc)[:200]))

    def _need_chat(self, args: Dict[str, Any], key: str = "chat") -> str:
        chat = self._chat(args.get(key))
        if chat is None:
            raise _Refused("not_in_scope", "the chat is not one the run names")
        return chat

    # ---- the contract
    def op_open_dialog(self, args: Dict[str, Any]) -> Dict[str, Any]:
        chat = self._need_chat(args, "bot")
        param = args.get("start_param")
        text = "/start" if not param else "/start " + _text(param, 300)
        sent = self.call(chat, lambda: self.client.send_message(chat, text))
        return {"chat": "@" + chat, "message_id": int(sent.id)}

    def op_send_text(self, args: Dict[str, Any]) -> Dict[str, Any]:
        chat = self._need_chat(args)
        reply_to = args.get("reply_to") if isinstance(args.get("reply_to"), int) else None
        sent = self.call(chat, lambda: self.client.send_message(chat, _text(args.get("text")), reply_to=reply_to))
        return {"message_id": int(sent.id)}

    def op_press_button(self, args: Dict[str, Any]) -> Dict[str, Any]:
        chat = self._need_chat(args)
        message_id = args.get("message_id")
        by, value = args.get("by"), args.get("value")
        if not isinstance(message_id, int) or by not in ("text", "data") or not isinstance(value, str):
            raise _Refused("unsupported", "press_button takes message_id, by (text or data) and value")
        found = self.client.get_messages(chat, ids=message_id)
        message = found[0] if isinstance(found, list) else found
        answer: Any = None
        if by == "data":
            # forged callback data: the raw request takes ANY bytes, which `Message.click(data=)` does not (it only matches a button the message really has)
            request = self.tl.GetBotCallbackAnswerRequest(peer=chat, msg_id=message_id, data=value.encode("utf-8"))
            answer = self.call(chat, lambda: self.client(request))
        else:
            if message is None:
                raise _Refused("unsupported", "the message is not there")
            answer = self.call(chat, lambda: message.click(text=value))
        out: Dict[str, Any] = {}
        for key, field in (("answer_text", "message"), ("alert", "alert"), ("url", "url")):
            got = getattr(answer, field, None)
            if got is not None and got is not False:
                out[key] = _text(got, 1000) if isinstance(got, str) else bool(got)
        out["new_messages"] = [message_of(m) for m in self._after(chat, message_id)]
        return out

    def _after(self, chat: str, message_id: int, limit: int = 5) -> List[Any]:
        """The messages that follow a press: the pressed message again (a bot may edit it) and everything newer, oldest first."""
        got = self.client.get_messages(chat, limit=limit)
        items = list(got) if isinstance(got, (list, tuple)) else ([got] if got is not None else [])
        return sorted((m for m in items if int(m.id) >= message_id), key=lambda m: int(m.id))

    def op_read_last(self, args: Dict[str, Any]) -> Dict[str, Any]:
        chat = self._need_chat(args)
        n = args.get("n") if isinstance(args.get("n"), int) and 1 <= args.get("n") <= MAX_ITEMS else 1
        got = self.client.get_messages(chat, limit=n)
        items = list(got) if isinstance(got, (list, tuple)) else ([got] if got is not None else [])
        return {"messages": [message_of(m) for m in items[:n]]}

    def op_wait_reply(self, args: Dict[str, Any]) -> Dict[str, Any]:
        chat = self._need_chat(args)
        after = args.get("after_message_id") if isinstance(args.get("after_message_id"), int) else 0
        timeout = min(max(float(args.get("timeout_s") or 10), 1.0), 120.0)
        count = args.get("count") if isinstance(args.get("count"), int) and 1 <= args.get("count") <= 10 else 1
        deadline = self.clock() + timeout
        seen: List[Any] = []
        while True:
            got = self.client.get_messages(chat, min_id=after, limit=MAX_ITEMS)
            items = list(got) if isinstance(got, (list, tuple)) else ([got] if got is not None else [])
            seen = sorted((m for m in items if int(m.id) > after and bool(getattr(getattr(m, "sender", None), "bot", True))), key=lambda m: int(m.id))
            if len(seen) >= count or self.clock() >= deadline:
                break
            self.sleep(min(1.0, max(0.1, deadline - self.clock())))
        return {"messages": [message_of(m) for m in seen[:MAX_ITEMS]], "timed_out": len(seen) < count}

    def op_upload_file(self, args: Dict[str, Any]) -> Dict[str, Any]:
        chat = self._need_chat(args)
        name = args.get("path")
        kind = args.get("kind") if args.get("kind") in ("file", "photo", "voice", "document") else "file"
        if not isinstance(name, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", name) is None:
            raise _Refused("unsupported", "path is the name of a file the plugin staged for this run")
        path = "%s/files/%s" % (IO_DIR, name)
        caption = _text(args.get("caption"), 1024)
        sent = self.call(chat, lambda: self.client.send_file(chat, path, caption=caption or None, voice_note=kind == "voice", force_document=kind == "document"))
        return {"message_id": int(sent.id)}

    def op_read_entities(self, args: Dict[str, Any]) -> Dict[str, Any]:
        chat = self._need_chat(args)
        message_id = args.get("message_id")
        if not isinstance(message_id, int):
            raise _Refused("unsupported", "read_entities takes a message_id")
        found = self.client.get_messages(chat, ids=message_id)
        message = found[0] if isinstance(found, list) else found
        return {"entities": entities_of(message) if message is not None else []}

    def op_inline_query(self, args: Dict[str, Any]) -> Dict[str, Any]:
        chat = self._need_chat(args, "bot")
        results = self.call(chat, lambda: self.client.inline_query(chat, _text(args.get("query"), 256)), paced=True)
        rows = []
        for item in list(results)[:MAX_ITEMS]:
            result = getattr(item, "result", item)
            rows.append({"id": _text(getattr(result, "id", ""), 100), "type": _text(getattr(result, "type", ""), 40), "title": _text(getattr(result, "title", ""), 200),
                         "description": _text(getattr(result, "description", ""), 400)})
        return {"results": rows}

    # ---- the account's own operations (`tg_accounts.py`)
    def op_whoami(self, args: Dict[str, Any]) -> Dict[str, Any]:
        me = self.client.get_me()
        return {"user_id": int(me.id), "username": getattr(me, "username", None), "bot": bool(getattr(me, "bot", False))}

    def op_signup(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Sign a fresh test number up and write the session. The number and the code come from the args file; a rejected code is `code_invalid` (the caller retries with the code one digit
        longer), a flood wait on the number is `flood_wait` (the caller picks another number); the session is written by `save_session`, by the host-side seam, and never returned."""
        phone, code = args.get("phone"), args.get("code")
        if not isinstance(phone, str) or not isinstance(code, str):
            raise _Refused("unsupported", "signup takes a phone and a code")
        if _TEST_PHONE_RE.fullmatch(phone) is None:                   # defence in depth: the caller makes the number, the driver still never signs a real one up
            raise _Refused("not_in_scope", "signup takes a Telegram test number (99966, a data centre digit 1 to 3 and four digits) and no other")
        errors = self.tl.errors
        sent = self.client.send_code_request(phone)
        sent_type = getattr(sent, "type", None)                      # the live run of 2026-12-17: Telegram announces the kind and the length of the code it wants (SentCodeTypeSms, 5); a rejected code reports both
        length = getattr(sent_type, "length", None)
        shape = "%s length=%s" % (type(sent_type).__name__ if sent_type is not None else "unknown", length if isinstance(length, int) else "unknown")
        try:
            self.client.sign_in(phone, code)
        except errors.PhoneNumberUnoccupiedError:
            self.client.sign_up(code, first_name=_text(args.get("first_name") or "QA", 64), last_name=_text(args.get("last_name") or "", 64))
        except (errors.PhoneCodeInvalidError, errors.PhoneCodeEmptyError) as exc:
            return error("code_invalid", detail="%s %s" % (type(exc).__name__, shape))
        me = self.client.get_me()
        return {"user_id": int(me.id), "signed_up": True}


class _Flood(Exception):
    def __init__(self, seconds: int) -> None:
        super().__init__(seconds)
        self.seconds = seconds


class _Refused(Exception):
    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(kind)
        self.kind, self.detail = kind, detail


# ---------------------------------------------------------------- the process: files, the session and the connection

def read_args(path: str = IO_DIR + "/args.json") -> Dict[str, Any]:
    with open(path, "rb") as handle:
        data = handle.read(256 * 1024)
    value = json.loads(data.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("the args file is a JSON object")
    return value


def write_result(result: Dict[str, Any], path: str = IO_DIR + "/result.json") -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(result, ensure_ascii=True))


def load_pins(path: str = PINS) -> Dict[int, str]:
    with open(path, "rb") as handle:
        document = json.loads(handle.read(65536).decode("utf-8"))
    return {int(k): v for k, v in document["dcs"].items()}, [int(p) for p in document["ports"]]


def connect(role: str, op: str, environ: Dict[str, str], dc: int = DEFAULT_DC) -> Any:
    """A connected Telethon client for `role`: a `StringSession` from `/session/<role>.session` (a new one for `signup`), the test DC set, the proxy the relay's SOCKS5 port, flood sleeping
    up to `FLOOD_SLEEP_MAX`. Telethon is imported here and nowhere else."""
    from telethon.sessions import StringSession                                         # noqa: PLC0415
    from telethon.sync import TelegramClient                                            # noqa: PLC0415
    api_id, api_hash = int(environ["TG_TEST_API_ID"]), environ["TG_TEST_API_HASH"]
    saved = ""
    session_path = "%s/%s.session" % (SESSION_DIR, role)
    if op != "signup":
        with open(session_path, "rb") as handle:
            saved = handle.read(16384).decode("ascii").strip()
    dcs, ports = load_pins()
    proxy = {"proxy_type": "socks5", "addr": RELAY_HOST, "port": RELAY_PORT, "rdns": False}
    client = TelegramClient(StringSession(saved), api_id, api_hash, proxy=proxy, flood_sleep_threshold=FLOOD_SLEEP_MAX, timeout=CONNECT_TIMEOUT)
    if not saved:
        client.session.set_dc(dc, dcs[dc], ports[0])
    client.connect()
    return client


def save_session(client: Any, role: str) -> None:
    """Write the session of a new account to `/session/<role>.session`, mode 0600, and nowhere else. The string is never returned, printed or logged."""
    path = "%s/%s.session" % (SESSION_DIR, role)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(client.session.save())


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2 or re.fullmatch(r"[a-z]{1,16}", args[1]) is None:
        sys.stderr.write("usage: tg_driver.py OP ROLE\n")
        return 2
    op, role = args
    if op == "describe":
        write_result(describe())
        return 0
    try:
        params = read_args()
    except (OSError, ValueError):
        write_result(error("unsupported", detail="the args file cannot be read"))
        return 0
    client = None
    try:
        from telethon import errors, functions                                           # noqa: PLC0415
        from types import SimpleNamespace                                                # noqa: PLC0415
        tl = SimpleNamespace(errors=errors, GetBotCallbackAnswerRequest=functions.messages.GetBotCallbackAnswerRequest)
        client = connect(role, op, dict(os.environ), int(params.get("dc") or DEFAULT_DC))
        allowed = [name for name in os.environ.get("QA_TG_CHATS", "").split(",") if name]
        result = Driver(client, tl, allowed).run(op, params)
        if op == "signup" and "error" not in result:
            save_session(client, role)
        write_result(result)
        return 0
    except Exception as exc:                                                             # noqa: BLE001 - the host reads the answer, never a traceback
        write_result(error("rpc_error", detail="%s: %s" % (type(exc).__name__, str(exc)[:200])))
        return 0
    finally:
        if client is not None:
            try:
                client.disconnect()
            except Exception:                                                            # noqa: BLE001, S110
                pass


if __name__ == "__main__":
    sys.exit(main())
