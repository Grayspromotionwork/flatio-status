"""Daily backup check with a plain-language Telegram message.

Runs the project's own scripts/check_backups.sh (unchanged) in /home/ubuntu/flatio and turns its
OK/FAIL lines into a short message for the owner. Exit code is the check's own, so systemd still
shows a failed check as failed. Secrets come from the environment and are never printed.
Environment: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, BACKUP_ALERT_ON_SUCCESS (1 = also report OK),
MONITOR_DRY=1 (print instead of sending); the rest is passed to check_backups.sh as is.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

PROJECT = os.environ.get("FLATIO_DIR", "/home/ubuntu/flatio")
KYIV = ZoneInfo("Europe/Kyiv")
WHAT = {"postgres": "база (квартири, ціни, заявки)", "uploads": "файли (фото, плани, тури)"}


def telegram(text: str) -> None:
    if os.environ.get("MONITOR_DRY") == "1":
        print("--- повідомлення ---\n" + text + "\n---")
        return
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat:
        print("Telegram не налаштовано: повідомлення не надіслано.", file=sys.stderr)
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_web_page_preview": "true"}).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20) as r:
            print("Telegram: надіслано." if json.load(r).get("ok") else "Telegram: відмова.")
    except Exception as e:  # noqa: BLE001
        print(f"Telegram не прийняв повідомлення: {type(e).__name__}", file=sys.stderr)


def build(lines: list[str], status: int) -> str | None:
    date = dt.datetime.now(KYIV).strftime("%d.%m")
    m = next((re.search(r"_(\d{4})(\d{2})(\d{2})_", ln) for ln in lines if ln.startswith("OK postgres backup")), None)
    if m:
        date = f"{m.group(3)}.{m.group(2)}"
    local_bad, offsite_bad, other = [], [], []
    no_drive = timer_off = False
    for ln in lines:
        if not ln.startswith("FAIL"):
            continue
        kind = next((k for k in WHAT if f" {k} " in ln + " "), None)
        if ln.startswith("FAIL off-site"):
            offsite_bad.append({"postgres": "база", "uploads": "файли"}.get(kind, "копія"))
        elif ln.startswith("FAIL cannot list off-site"):
            no_drive = True
        elif ln.startswith("FAIL timer is not active"):
            timer_off = True
        elif "stale" in ln:
            age = re.search(r"\((\d+)h old\)", ln)
            local_bad.append(f"{WHAT.get(kind, 'копія')} — остання копія {age.group(1) + ' год тому' if age else 'застаріла'}")
        elif "missing" in ln:
            local_bad.append(f"{WHAT.get(kind, 'копія')} — копії немає")
        elif "empty" in ln:
            local_bad.append(f"{WHAT.get(kind, 'копія')} — копія порожня")
        else:
            other.append(ln)

    if status == 0:
        if os.environ.get("BACKUP_ALERT_ON_SUCCESS") != "1":
            return None
        return f"✅ Бекап за {date} у порядку: база й файли збережені на сервері та на Google Диску."

    parts = []
    if local_bad or timer_off:
        parts.append(f"🔴 Нічний бекап за {date} не вдався")
        parts += [f"• {x}" for x in local_bad]
        if timer_off:
            parts.append("• автоматичні нічні бекапи вимкнені на сервері")
        parts.append("Потрібна перевірка сервера.")
    if offsite_bad or no_drive:
        head = "⚠️ " if not parts else ""
        if no_drive:
            parts.append(f"{head}Бекап за {date}: немає доступу до Google Диска — копія туди не потрапила.")
        else:
            parts.append(f"{head}Бекап за {date}: копія на сервері є, але на Google Диск не потрапила "
                         f"({' й '.join(offsite_bad)}).")
            parts.append("Найчастіша причина — на Google Диску закінчилось місце. Після звільнення місця "
                         "наступної ночі копія піде сама.")
        if not local_bad and not timer_off:
            parts.append("Копії на сервері робляться щоночі, як звичайно.")
    if other or not parts:
        parts.append("⚠️ Перевірка бекапу повідомила про проблему:" if not parts else "Ще:")
        parts += [f"• {x}" for x in (other or lines[-3:])]
    return "\n".join(parts)


def main() -> int:
    r = subprocess.run(["sh", "scripts/check_backups.sh"], cwd=PROJECT, capture_output=True, text=True)
    lines = [ln.strip() for ln in (r.stdout + "\n" + r.stderr).splitlines() if ln.strip()]
    print("\n".join(lines))
    msg = build(lines, r.returncode)
    if msg:
        telegram(msg)
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
