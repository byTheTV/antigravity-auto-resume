"""Resume Antigravity App conversations after an explicit model quota error."""

import argparse
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from urllib.error import HTTPError
from uuid import UUID


NAME = "auto-resume-quota"
BASE = Path.home() / ".gemini"
CONFIG = BASE / "config"
DATA = BASE / "antigravity" / "sidecar_data" / NAME / "data"
DEFAULT_SERVER = (Path(os.environ.get("LOCALAPPDATA", ".")) / "Programs" /
                  "antigravity" / "resources" / "bin" / "language_server.exe")
PROMPT = ("Продолжи прерванную задачу с того места, где остановился. "
          "Учитывай уже выполненную работу и текущие разрешения.")
QUOTA = re.compile(
    r"\b(?:individual quota reached|model quota (?:reached|exhausted)|"
    r"(?:model_)?quota_exhausted)\b", re.I
)
DURATION = re.compile(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", re.I)
RESET = re.compile(r"\bresets? in\s+((?:\d+[dhms]\s*)+)\b", re.I)
MAX_ATTEMPTS = 4
DAY = 86400


def seconds(value, *, allow_zero=False):
    match = DURATION.fullmatch(re.sub(r"\s+", "", value))
    if not match or not any(match.groups()):
        raise ValueError("Укажите время в формате 1h30m, 45m или 2d.")
    delay = sum(int(amount or 0) * unit for amount, unit in
                zip(match.groups(), (DAY, 3600, 60, 1)))
    if not (0 if allow_zero else 1) <= delay <= 8 * DAY:
        raise ValueError("Допустимое ожидание от 1 секунды до 8 дней.")
    return delay


def database(data=DATA):
    data.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(data / "queue.sqlite3")
    db.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, due REAL NOT NULL, attempts INTEGER NOT NULL,
            status TEXT NOT NULL
        )
    """)
    return db


def conversation_id(value):
    return str(UUID(value))


def enqueue(db, cid, due, attempts):
    db.execute("INSERT OR REPLACE INTO jobs VALUES (?, ?, ?, 'pending')",
               (cid, due, attempts))


def handle_hook(db, event, now):
    kind = event.get("hookEventName")
    cid = conversation_id(event["conversationId"])
    if kind == "PreInvocation":
        db.execute("DELETE FROM jobs WHERE id = ? AND status = 'pending'", (cid,))
        return
    if kind != "Stop":
        return

    reason = str(event.get("terminationReason", "")).lower()
    error = event.get("error", "")
    if reason not in {"error", "quota_exhausted"} or not QUOTA.search(str(error)):
        db.execute("DELETE FROM jobs WHERE id = ?", (cid,))
        return

    old = db.execute("SELECT attempts, status FROM jobs WHERE id = ?", (cid,)).fetchone()
    if old and old[1] == "pending":
        return
    attempts = old[0] if old and event.get("lastUserInput") == PROMPT else 0
    if attempts >= MAX_ATTEMPTS:
        return
    reset = RESET.search(str(error))
    delay = seconds(reset[1], allow_zero=True) if reset else min(3600 * 2 ** attempts, 21600)
    enqueue(db, cid, now + delay + 60, attempts)


def agent_command(server, args):
    return subprocess.run([str(server), "agentapi", *args], capture_output=True,
                          encoding="utf-8", errors="replace", timeout=20)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


def get_conversation(cid):
    from urllib.parse import urlsplit

    address = os.environ["ANTIGRAVITY_LS_ADDRESS"]
    token = os.environ["ANTIGRAVITY_CSRF_TOKEN"]
    target = urlsplit(f"http://{address}")
    if (target.hostname not in {"127.0.0.1", "::1", "localhost"} or not target.port
            or target.netloc != address or target.username):
        raise ValueError("Antigravity did not supply a loopback server.")
    request = Request(
        f"http://{address}/product.v1.ConversationService/GetConversation",
        data=json.dumps({"conversationId": cid}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                 "x-antigravity-csrf-token": token},
    )
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=10) as response:
            result = json.load(response)
    except HTTPError as error:
        if error.code == 404:
            return None
        raise
    return result.get("conversation", result)


def process_due(db, now, inspect, send):
    jobs = db.execute(
        "SELECT id, due, attempts FROM jobs WHERE status = 'pending' AND due <= ?",
        (now,),
    ).fetchall()
    for cid, due, attempts in jobs:
        if now - due > DAY:
            with db:
                db.execute("DELETE FROM jobs WHERE id = ? AND due = ?", (cid, due))
            continue
        try:
            conversation = inspect(cid)
        except (OSError, ValueError, KeyError) as error:
            print(f"{cid}: metadata unavailable ({type(error).__name__}); will recheck.",
                  flush=True)
            continue
        if (conversation is None or conversation.get("annotations", {}).get("archived")
                or conversation.get("metadata", {}).get("parentConversationId")):
            with db:
                db.execute("DELETE FROM jobs WHERE id = ? AND due = ?", (cid, due))
            continue
        if conversation.get("id") != cid:
            continue
        if conversation.get("state", {}).get("runState") != "RUN_STATE_IDLE":
            continue

        # Claim before sending so concurrent workers or an uncertain response
        # cannot submit the same continuation twice.
        with db:
            claimed = db.execute(
                "UPDATE jobs SET status = 'sent', attempts = attempts + 1 "
                "WHERE id = ? AND due = ? AND status = 'pending'", (cid, due)
            ).rowcount
        if not claimed:
            continue
        try:
            result = send(cid)
            outcome = "submitted" if result.returncode == 0 else f"exit {result.returncode}"
        except (OSError, subprocess.TimeoutExpired) as error:
            outcome = type(error).__name__
        print(f"{cid}: continuation {outcome}", flush=True)


def run_worker(server):
    if not server.is_file():
        raise FileNotFoundError(server)
    print("Antigravity quota worker started.", flush=True)
    with closing(database()) as db:
        while True:
            process_due(db, time.time(), get_conversation,
                        lambda cid: agent_command(server, ["send-message", "--as-user",
                                                           cid, PROMPT]))
            time.sleep(30)


def read_config(path):
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return value


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".auto-resume.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                         encoding="utf-8")
    temporary.replace(path)


def install(server, enable, config=CONFIG):
    import shlex
    import shutil

    sidecar = config / "sidecars" / NAME
    installed = sidecar / "resume.py"
    hooks_path = config / "hooks.json"
    config_path = config / "config.json"
    hooks = read_config(hooks_path)
    settings = read_config(config_path)
    sidecars = settings.setdefault("sidecars", {})
    existing = sidecars.get(NAME, {})
    if enable:
        if not server.is_file():
            raise FileNotFoundError(server)
        sidecar.mkdir(parents=True, exist_ok=True)
        if Path(__file__).resolve() != installed.resolve():
            shutil.copyfile(__file__, installed)
        write_json(sidecar / "sidecar.json", {
            "description": "Resume conversations after the model quota resets",
            "display_name": "Resume after quota reset",
            "command": sys.executable,
            "args": [str(installed), "worker", "--server", str(server)],
            "restart_policy": "always",
        })
        argv = [sys.executable, str(installed), "hook"]
        command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
        handler = {"type": "command", "command": command, "timeout": 15}
        hooks[NAME] = {"enabled": True, "PreInvocation": [handler], "Stop": [handler]}
    else:
        hooks.pop(NAME, None)
    sidecars[NAME] = {**existing, "enabled": enable}
    write_json(hooks_path, hooks)
    write_json(config_path, settings)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    for mode in ("install", "disable", "worker"):
        modes.add_parser(mode).add_argument("--server", type=Path, default=DEFAULT_SERVER)
    modes.add_parser("hook")
    modes.add_parser("status")
    modes.add_parser("cancel").add_argument("chat")
    queue = modes.add_parser("queue")
    queue.add_argument("chat")
    queue.add_argument("wait")
    args = parser.parse_args()
    if args.mode in {"install", "disable"}:
        install(args.server.resolve(), args.mode == "install")
        if args.mode == "disable" and (DATA / "queue.sqlite3").is_file():
            with closing(database()) as db, db:
                db.execute("DELETE FROM jobs")
        print("Готово. Перезапустите Antigravity.")
    elif args.mode == "worker":
        run_worker(args.server)
    elif args.mode == "hook":
        try:
            event = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
            with closing(database()) as db, db:
                handle_hook(db, event, time.time())
        except (ValueError, OSError, KeyError, TypeError, sqlite3.Error) as error:
            print(f"Auto-resume hook: {type(error).__name__}", file=sys.stderr)
        print("{}")
    else:
        with closing(database()) as db, db:
            if args.mode == "queue":
                enqueue(db, conversation_id(args.chat), time.time() + seconds(args.wait), 0)
            elif args.mode == "cancel":
                db.execute("DELETE FROM jobs WHERE id = ?", (conversation_id(args.chat),))
            elif args.mode == "status":
                for cid, due, attempts in db.execute(
                    "SELECT id, due, attempts FROM jobs WHERE status = 'pending' ORDER BY due"
                ):
                    print(cid, datetime.fromtimestamp(due).astimezone().isoformat(
                        timespec="seconds"), f"attempt {attempts + 1}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, sqlite3.Error) as error:
        sys.exit(str(error))
