"""External uptime check for the Aleya apartment site.

Runs on GitHub Actions every few minutes. Opens each page from outside, decides up/down,
and writes to Telegram only when the state changes (plus an hourly reminder while a site
is down). State lives in state/status.json, every outage in state/incidents.csv.
Standard library only. Secrets come from the environment and are never printed.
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
STATE = HERE / "state" / "status.json"
INCIDENTS = HERE / "state" / "incidents.csv"
KYIV = ZoneInfo("Europe/Kyiv")
UA = "flatio-status/1.0 (+uptime check)"

# name, url, accepted HTTP codes, text that must be on the page ("" = no text check), alert?
CHECKS = [
    ("Сайт", "https://kvartyry.aleya.in.ua/?lang=ua", {200}, "ALEЯ", True),
    ("Стан сервера", "https://kvartyry.aleya.in.ua/health/ready", {200}, '"database":"ok"', True),
    ("Тестовий сайт", "https://preview.apartments.grayspromotion.shop/", {200, 401}, "", False),
]
CERT_HOSTS = ["kvartyry.aleya.in.ua", "apartments.grayspromotion.shop", "preview.apartments.grayspromotion.shop"]
CERT_WARN_DAYS = 10
TIMEOUT = 20
RETRY_DELAY = 30
REMIND_EVERY_MIN = 60
HEARTBEAT_DAYS = 7  # a commit at least this often keeps GitHub from pausing the schedule


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def kyiv(ts: str) -> str:
    return dt.datetime.fromisoformat(ts).astimezone(KYIV).strftime("%d.%m %H:%M")


def minutes(a: str, b: str) -> int:
    return max(0, round((dt.datetime.fromisoformat(b) - dt.datetime.fromisoformat(a)).total_seconds() / 60))


def human(mins: int) -> str:
    return f"{mins} хв" if mins < 60 else f"{mins // 60} год {mins % 60} хв"


def probe(url: str, codes: set[int], text: str) -> tuple[bool, str, int]:
    """Returns (ok, reason, ms)."""
    start = time.monotonic()
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            code, body = r.status, r.read(400_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        code, body = e.code, ""
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, ssl.SSLError) as e:
        reason = getattr(e, "reason", e)
        return False, f"немає відповіді ({type(reason).__name__})", round((time.monotonic() - start) * 1000)
    ms = round((time.monotonic() - start) * 1000)
    if code not in codes:
        return False, f"код {code}", ms
    if text and text not in body:
        return False, "сторінка відкрилась без очікуваного вмісту", ms
    return True, f"код {code}", ms


def cert_days(host: str) -> int | None:
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, 443), timeout=TIMEOUT) as s, ctx.wrap_socket(s, server_hostname=host) as t:
            end = dt.datetime.strptime(t.getpeercert()["notAfter"], "%b %d %H:%M:%S %Y %Z").replace(tzinfo=dt.timezone.utc)
        return (end - now_utc()).days
    except Exception:  # noqa: BLE001 - an unreachable host is reported by the page check
        return None


def telegram(text: str) -> bool:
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
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def log_incident(name: str, url: str, start: str, end: str, reason: str) -> None:
    new = not INCIDENTS.exists()
    with INCIDENTS.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["check", "url", "down_utc", "up_utc", "minutes", "reason"])
        w.writerow([name, url, start, end, minutes(start, end), reason])


def main() -> int:
    if os.environ.get("TEST_MESSAGE") == "1":
        sent = telegram("✅ Перевірка сайту ЖК ALEЯ підключена. Сюди прийде повідомлення, якщо сайт перестане відповідати, і коли знову запрацює.")
        return 0 if sent else 1

    state, ts, changed = load(), now_utc().isoformat(), False
    for name, url, codes, text, alert in CHECKS:
        ok, reason, ms = probe(url, codes, text)
        if not ok:
            time.sleep(RETRY_DELAY)  # one blip is not an outage
            ok, reason, ms = probe(url, codes, text)
        print(f"{'OK ' if ok else 'ВПАВ'} {name}: {reason}, {ms} мс")
        prev = state["checks"].get(name, {"up": True})
        cur = {"up": ok, "since": prev.get("since") if prev.get("up") == ok else ts, "reason": reason, "ms": ms, "checked": ts}
        cur["since"] = cur["since"] or ts
        cur["reminded"] = prev.get("reminded") if not ok and prev.get("up") is False else None
        if prev.get("up", True) and not ok:
            changed = True
            if alert:
                telegram(f"🔴 {name} не відповідає ({reason}) з {kyiv(ts)}.\n{url}")
            cur["reminded"] = ts
        elif not prev.get("up", True) and ok:
            changed = True
            down_for = minutes(prev["since"], ts)
            log_incident(name, url, prev["since"], ts, prev.get("reason", ""))
            if alert:
                telegram(f"🟢 {name} знову працює. Простій {human(down_for)} (з {kyiv(prev['since'])} до {kyiv(ts)}).")
        elif not ok and alert and cur["reminded"] and minutes(cur["reminded"], ts) >= REMIND_EVERY_MIN:
            telegram(f"🔴 {name} досі не відповідає: {human(minutes(cur['since'], ts))} ({reason}).")
            cur["reminded"] = ts
            changed = True
        state["checks"][name] = cur

    for host in CERT_HOSTS:
        days = cert_days(host)
        warned = state["certs"].get(host, {}).get("warned")
        if days is not None and days < CERT_WARN_DAYS and not warned:
            telegram(f"⚠️ Сертифікат HTTPS для {host} закінчується через {days} дн. Автооновлення мало спрацювати раніше.")
            warned, changed = ts, True
        elif days is not None and days >= CERT_WARN_DAYS and warned:
            warned, changed = None, True
        state["certs"][host] = {"days": days, "warned": warned}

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
