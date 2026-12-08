"""External uptime check for the owner's sites.

Two copies of this file run:
  * on GitHub Actions (default config below): watches the apartment catalog from outside,
    so it notices even when the whole Flatio server is down. GitHub starts scheduled runs
    irregularly (sometimes hours apart), so this is the backup channel only.
  * on the Flatio server every 5 minutes (systemd timer, MONITOR_CONFIG points to a JSON list
    of sites): the main channel for all sites.
Writes to Telegram only when a state changes (plus an hourly reminder while a site is down).
All messages of one run go out as one Telegram message.
Standard library only. Secrets come from the environment and are never printed.

Environment: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, MONITOR_CONFIG (optional JSON file),
MONITOR_STATE_DIR (optional, default ./state), MONITOR_DRY=1 (print messages, do not send),
TEST_MESSAGE=1 (send a welcome message listing the watched sites).
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import os
import pathlib
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

HERE = pathlib.Path(__file__).resolve().parent
STATE_DIR = pathlib.Path(os.environ.get("MONITOR_STATE_DIR") or HERE / "state")
STATE = STATE_DIR / "status.json"
INCIDENTS = STATE_DIR / "incidents.csv"
KYIV = ZoneInfo("Europe/Kyiv")
UA = "flatio-status/1.0 (+uptime check)"

# name, url, accepted HTTP codes, text that must be on the page ("" = no text check), alert?
DEFAULT_CHECKS = [
    ("Каталог квартир ALEЯ", "https://kvartyry.aleya.in.ua/?lang=ua", {200}, "ALEЯ", True),
    ("Каталог квартир ALEЯ: сервер і база", "https://kvartyry.aleya.in.ua/health/ready", {200}, '"database":"ok"', True),
    ("Тестовий сайт каталогу", "https://preview.apartments.grayspromotion.shop/", {200, 401}, "", False),
]
# host, name, ours? (ours = the certificate renews by itself on the Flatio server)
DEFAULT_CERTS = [
    ("kvartyry.aleya.in.ua", "Каталог квартир ALEЯ", True),
    ("apartments.grayspromotion.shop", "Стара адреса каталогу", True),
    ("preview.apartments.grayspromotion.shop", "Тестовий сайт каталогу", True),
]
CERT_WARN_DAYS = 10
TIMEOUT = 20
RETRY_DELAY = 30
REMIND_EVERY_MIN = 60
HEARTBEAT_DAYS = 7  # a commit at least this often keeps GitHub from pausing the schedule


def load_config() -> tuple[list, list]:
    path = os.environ.get("MONITOR_CONFIG")
    if not path:
        return DEFAULT_CHECKS, DEFAULT_CERTS
    cfg = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    checks = [(c["name"], c["url"], set(c.get("codes", [200])), c.get("text", ""), c.get("alert", True)) for c in cfg["checks"]]
    certs = [(c["host"], c["name"], c.get("ours", False)) for c in cfg.get("certs", [])]
    return checks, certs


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def kyiv(ts: str, fmt: str = "%H:%M") -> str:
    t = dt.datetime.fromisoformat(ts).astimezone(KYIV)
    today = now_utc().astimezone(KYIV).date()
    return t.strftime(fmt if t.date() == today else "%d.%m " + fmt)


def minutes(a: str, b: str) -> int:
    return max(0, round((dt.datetime.fromisoformat(b) - dt.datetime.fromisoformat(a)).total_seconds() / 60))


def human(mins: int) -> str:
    if mins < 60:
        return f"{mins} хв"
    if mins < 24 * 60:
        return f"{mins // 60} год {mins % 60} хв"
    return f"{mins // 1440} дн {mins % 1440 // 60} год"


def address(url: str) -> str:
    p = urllib.parse.urlsplit(url)
    return p.netloc + (p.path if p.path not in ("", "/") else "")


def probe(url: str, codes: set[int], text: str) -> tuple[bool, str, int]:
    """Returns (ok, plain-language reason, ms)."""
    start = time.monotonic()
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            code, body = r.status, r.read(400_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        code, body = e.code, ""
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, ssl.SSLError, OSError) as e:
        ms = round((time.monotonic() - start) * 1000)
        reason = getattr(e, "reason", e)
        if isinstance(reason, socket.gaierror):
            return False, "адресу сайту не знайдено (DNS)", ms
        if isinstance(reason, ssl.SSLError) or isinstance(e, ssl.SSLError):
            return False, "проблема з сертифікатом https", ms
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return False, f"сайт не відповів за {TIMEOUT} с", ms
        if isinstance(reason, ConnectionRefusedError):
            return False, "сервер сайту відмовляє у з'єднанні", ms
        return False, "немає з'єднання з сайтом", ms
    ms = round((time.monotonic() - start) * 1000)
    if code not in codes:
        if code >= 500:
            return False, f"помилка на сервері сайту (код {code})", ms
        if code in (401, 403):
            return False, f"сайт закрив доступ (код {code})", ms
        if code == 404:
            return False, "сторінку не знайдено (код 404)", ms
        return False, f"неочікувана відповідь (код {code})", ms
    if text and text not in body:
        return False, "сторінка відкривається, але без звичного вмісту (заглушка або помилка)", ms
    return True, f"код {code}", ms


def cert_days(host: str) -> tuple[int, str] | None:
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, 443), timeout=TIMEOUT) as s, ctx.wrap_socket(s, server_hostname=host) as t:
            end = dt.datetime.strptime(t.getpeercert()["notAfter"], "%b %d %H:%M:%S %Y %Z").replace(tzinfo=dt.timezone.utc)
        return (end - now_utc()).days, end.astimezone(KYIV).strftime("%d.%m.%Y")
    except Exception:  # noqa: BLE001 - an unreachable host is reported by the page check
        return None


def telegram(text: str) -> bool:
    if os.environ.get("MONITOR_DRY") == "1":
        print("--- повідомлення ---\n" + text + "\n---")
        return True
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat:
        print("Telegram не налаштовано: повідомлення не надіслано.")
        return False
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_web_page_preview": "true"}).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20) as r:
            ok = json.load(r).get("ok", False)
    except Exception as e:  # noqa: BLE001
        print(f"Telegram не прийняв повідомлення: {type(e).__name__}")
        return False
    print("Telegram: надіслано." if ok else "Telegram: відмова.")
    return ok


def load() -> dict:
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"checks": {}, "certs": {}, "heartbeat": None}


def save(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def log_incident(name: str, url: str, start: str, end: str, reason: str) -> None:
    new = not INCIDENTS.exists()
    with INCIDENTS.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["check", "url", "down_utc", "up_utc", "minutes", "reason"])
        w.writerow([name, url, start, end, minutes(start, end), reason])


def welcome(checks: list) -> str:
    names = "\n".join(f"• {n} — {address(u)}" for n, u, _c, _t, alert in checks if alert)
    return ("✅ Перевірка сайтів підключена.\n\n"
            f"Слідкую за:\n{names}\n\n"
            "Напишу, якщо сайт перестане відкриватися, нагадуватиму щогодини, поки не запрацює, "
            "і напишу, коли запрацює знову. Також попереджу заздалегідь, якщо закінчується сертифікат https.")


def main() -> int:
    checks, certs = load_config()
    if os.environ.get("TEST_MESSAGE") == "1":
        return 0 if telegram(welcome(checks)) else 1

    state, ts, changed = load(), now_utc().isoformat(), False
    msgs: list[str] = []
    down_now, alerting = 0, 0
    for name, url, codes, text, alert in checks:
        ok, reason, ms = probe(url, codes, text)
        if not ok:
            time.sleep(RETRY_DELAY)  # one blip is not an outage
            ok, reason, ms = probe(url, codes, text)
        print(f"{'OK ' if ok else 'ВПАВ'} {name}: {reason}, {ms} мс")
        alerting += alert
        down_now += alert and not ok
        prev = state["checks"].get(name, {"up": True})
        cur = {"up": ok, "since": prev.get("since") if prev.get("up") == ok else ts, "reason": reason, "ms": ms, "checked": ts}
        cur["since"] = cur["since"] or ts
        cur["reminded"] = prev.get("reminded") if not ok and prev.get("up") is False else None
        if prev.get("up", True) and not ok:
            changed = True
            if alert:
                msgs.append(f"🔴 {name} не працює\n{address(url)}\nЗ {kyiv(ts)}. Причина: {reason}.\n"
                            "Якщо не запрацює — нагадаю через годину.")
            cur["reminded"] = ts
        elif not prev.get("up", True) and ok:
            changed = True
            down_for = minutes(prev["since"], ts)
            log_incident(name, url, prev["since"], ts, prev.get("reason", ""))
            if alert:
                msgs.append(f"🟢 {name} знову працює\n{address(url)}\n"
                            f"Не працював {human(down_for)}: з {kyiv(prev['since'])} до {kyiv(ts)}.")
        elif not ok and alert and cur["reminded"] and minutes(cur["reminded"], ts) >= REMIND_EVERY_MIN:
            msgs.append(f"🔴 {name} досі не працює — уже {human(minutes(cur['since'], ts))}\n{address(url)}\nПричина: {reason}.")
            cur["reminded"] = ts
            changed = True
        state["checks"][name] = cur

    for host, name, ours in certs:
        got = cert_days(host)
        warned = state["certs"].get(host, {}).get("warned")
        if got is not None:
            days, until = got
            if days < CERT_WARN_DAYS and not warned:
                tail = ("Він мав оновитися автоматично на сервері — потрібна перевірка." if ours else
                        "Після цієї дати браузери показуватимуть відвідувачам попередження про небезпечний сайт. "
                        "Передайте тому, хто обслуговує цей сайт.")
                msgs.append(f"⚠️ {name}: сертифікат https закінчується через {days} дн. ({until})\n{host}\n{tail}")
                warned, changed = ts, True
            elif days >= CERT_WARN_DAYS and warned:
                warned, changed = None, True
        state["certs"][host] = {"days": got[0] if got else None, "warned": warned}

    names, hosts = {c[0] for c in checks}, {c[0] for c in certs}
    state["checks"] = {k: v for k, v in state["checks"].items() if k in names}
    state["certs"] = {k: v for k, v in state["certs"].items() if k in hosts}

    if msgs:
        if alerting >= 3 and down_now == alerting:
            msgs.insert(0, "Не відкривається жоден сайт одночасно — найімовірніше, зник зв'язок у самої перевірки, а не в сайтів.")
        telegram("\n\n".join(msgs))

    hb = state.get("heartbeat")
    if not hb or (now_utc() - dt.datetime.fromisoformat(hb)).days >= HEARTBEAT_DAYS:
        state["heartbeat"], changed = ts, True
    state["last_run"] = ts
    save(state)
    # tell the workflow whether a commit is worth making (a run that changed nothing is not committed)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"changed={'true' if changed else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
