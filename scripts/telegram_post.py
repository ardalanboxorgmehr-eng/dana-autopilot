#!/usr/bin/env python3
"""Post each Dana post's prompts to the Telegram channel at its slot (3 Dec 2026).

Runs inside every comment-to-DM sweep (scripts/sweep.sh), because GitHub's cron
on this repo mostly does not fire and the sweep loop is what stays alive.

Source: dm_rules.json rules whose id is n<YYYY-MM-DD>-<HHMM> (London time).
Channel text: "📌 <title>" + blank line + the DM message without the greeting
line and without the trailing Telegram link line (it is the channel itself).
"title" is the Instagram caption's first line; builds should add it to the rule.
Without it the DM's first content line is used.

Posts a slot once, from its time until GRACE_H hours later, never before START.
No TELEGRAM_BOT_TOKEN: prints a line and exits 0, so the sweep is unaffected.
TG_TEST=1: sends one test message to the channel and nothing else.
"""
import json, os, re, sys, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE = os.path.join(ROOT, "state", "telegram_sent.json")
CHAT = os.environ.get("TG_CHAT", "@danestani_ruzz")
# 3 to 10 Dec were scheduled by hand in Telegram; the bot takes over from 11 Dec.
START = datetime(2026, 12, 11, tzinfo=ZoneInfo("Europe/London"))
GRACE_H = 3
LONDON = ZoneInfo("Europe/London")
ID_RE = re.compile(r"^n(\d{4}-\d{2}-\d{2})-(\d{2})(\d{2})$")
GREETING = "سلام! مرسی که کامنت گذاشتی"


def slot_of(rule):
    m = ID_RE.match(rule.get("id", ""))
    if not m:
        return None
    d, hh, mm = m.groups()
    return datetime.fromisoformat(f"{d}T{hh}:{mm}").replace(tzinfo=LONDON)


def channel_text(rule):
    lines = rule["message"].strip().split("\n")
    if lines and lines[0].startswith(GREETING):
        lines = lines[1:]
    while lines and (not lines[-1].strip() or "t.me/danestani_ruzz" in lines[-1]):
        lines.pop()
    while lines and not lines[0].strip():
        lines.pop(0)
    title = (rule.get("title") or "").strip()
    if not title:
        if not lines:
            return None
        title, lines = lines[0].rstrip(":"), lines[1:]
        while lines and not lines[0].strip():
            lines.pop(0)
    body = "\n".join(lines).strip()
    return f"📌 {title}\n\n{body}" if body else f"📌 {title}"


def due(rules, sent, now):
    out = []
    for r in rules:
        s = slot_of(r)
        if s is None or s < START or r["id"] in sent:
            continue
        if s <= now < s + timedelta(hours=GRACE_H):
            out.append(r)
    return out


def send(token, text):
    data = urllib.parse.urlencode({"chat_id": CHAT, "text": text,
                                   "disable_web_page_preview": "true"}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            reply = json.load(resp)
    except urllib.error.HTTPError as e:
        reply = json.loads(e.read() or b"{}")
    if not reply.get("ok"):
        raise RuntimeError(f"Telegram refused: {reply.get('error_code')} {reply.get('description')}")
    return reply["result"]["message_id"]


def selftest():
    r = {"id": "n2026-12-11-0600", "message":
         f"{GREETING} 😊\nاینم ۳ پرامپت:\n\n۱) یک\n۲) دو\n\nکانال تلگرام: t.me/danestani_ruzz"}
    assert slot_of(r) == datetime(2026, 12, 11, 6, 0, tzinfo=LONDON)
    assert channel_text(r) == "📌 اینم ۳ پرامپت\n\n۱) یک\n۲) دو", channel_text(r)
    r["title"] = "تیتر"
    assert channel_text(r) == "📌 تیتر\n\nاینم ۳ پرامپت:\n\n۱) یک\n۲) دو"
    t = slot_of(r)
    assert due([r], {}, t) == [r] and due([r], {}, t - timedelta(minutes=1)) == []
    assert due([r], {r["id"]: 1}, t) == [] and due([r], {}, t + timedelta(hours=GRACE_H)) == []
    old = {"id": "n2026-12-10-1530", "message": r["message"]}
    assert due([old], {}, slot_of(old)) == []


def main():
    selftest()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("telegram: no TELEGRAM_BOT_TOKEN secret, skipping")
        return 0
    if os.environ.get("TG_TEST") == "1":
        mid = send(token, "✅ تست ربات دانستنی روز")
        print(f"telegram: test message sent ({mid})")
        return 0
    with open(os.path.join(ROOT, "dm_rules.json"), encoding="utf-8") as f:
        rules = json.load(f).get("rules", [])
    try:
        with open(STATE, encoding="utf-8") as f:
            sent = json.load(f)
    except (OSError, ValueError):
        sent = {}
    now = datetime.now(timezone.utc)
    todo = due(rules, sent, now)
    for r in todo:
        text = channel_text(r)
        if not text:
            print(f"telegram: {r['id']} has no text, skipped")
            continue
        try:
            mid = send(token, text[:4096])
        except Exception as e:  # keep what already went out; the next sweep retries this one
            print(f"telegram: {r['id']} failed: {e}")
            continue
        sent[r["id"]] = {"at": now.isoformat(timespec="seconds"), "message_id": mid}
        print(f"telegram: posted {r['id']} ({mid})")
    if todo:
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump(sent, f, ensure_ascii=False, indent=2)
            f.write("\n")
    else:
        print("telegram: nothing due")
    return 0


if __name__ == "__main__":
    sys.exit(main())
