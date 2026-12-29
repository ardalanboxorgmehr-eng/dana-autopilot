#!/usr/bin/env python3
"""
Comment-to-DM for @danestani.ruzz, run headless every 15 minutes.

For each recent post it finds the post's DM rule (keywords + message), reads
the comments, and for every NEW comment that contains a keyword it sends the
commenter one private reply (Instagram's "private reply" to a comment), then
leaves a short threaded public reply under the comment.

Rules come from two places:
  content/<post-id>/dm.json   autopilot posts, matched by caption.txt
  dm_rules.json               older posts, matched by the caption's first words,
                              or (no caption_starts) by the word the caption asks
                              people to comment ("asked"), for posts scheduled
                              before their caption is known

Safety:
  * config.json "dm.mode" must be "live" to send anything. "dry_run" only logs.
  * Comments older than config.json "dm.start_at" are never touched, so turning
    this on does not mass-message an old backlog.
  * One DM per comment and one per person per post (state/dm_sent.json).
  * Instagram only allows a private reply within 7 days of the comment.
  * At most MAX_SENDS_PER_RUN sends a run, a few seconds apart, and sending stops
    after SEND_BUDGET_S. Every post is still READ and counted after that, so
    _health.waiting_total is the real backlog and no post is starved.

When a DM bounces because the person's inbox is closed to pages (Instagram
error 2534001), it leaves a threaded public reply asking them to DM the keyword
instead. Keyword DMs that people send the page are answered from the inbox
(Instagram allows a reply within 24 hours of their message).

Exit codes: 0 fine, 1 some sends failed, 2 the Instagram connection is broken
(so GitHub emails the owner the same hour instead of DMs silently stopping).

Env: IG_ACCESS_TOKEN (required). DM_MODE overrides config ("dry_run"/"live").
     DM_LOOKBACK_HOURS or config dm.dry_run_lookback_hours (test runs only) looks back
     that many hours instead of start_at. Ignored in live mode.
Config dm.bounce_backlog: true also leaves the bounce reply on comments whose DM
     bounced before this feature existed (each once). Off by default.
Config dm.inbox: false turns off answering keyword DMs. On by default.
"""
import glob, json, os, random, re, sys, time, unicodedata
import urllib.parse, urllib.request, urllib.error
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = os.path.join(ROOT, "config.json")
RULES = os.path.join(ROOT, "dm_rules.json")
STATE = os.path.join(ROOT, "state", "dm_sent.json")
CONTENT = os.path.join(ROOT, "content")

MAX_SENDS_PER_RUN = 150       # safety net; SEND_BUDGET_S normally stops the sending first
SEND_BUDGET_S = 12 * 60       # keep sending for this long, then only read and count, so the
                              # run still finishes inside the 15-minute gap to the next one.
                              # 150 sends x 4 runs an hour stays under Instagram's ~750/hour.
SEND_GAP_S = 3
MAX_ERROR_STREAK = 3          # this many failed sends in a row means throttling: stop the run
MAX_TRIES = 4                 # a comment whose DM fails this many runs gets the public "DM us the keyword" reply instead
QUEUE = os.path.join(ROOT, "reply_queue.json")
QUEUE_PER_RUN = 12            # hand-written threaded replies posted per run (~48/hour)
THANKS_PER_RUN = 5            # automatic thank-you replies to emoji-only comments per run
THANKS = ["مرسی از کامنتت 🙏", "مرسی که همراهمونی ✨", "ممنون که نظرت رو نوشتی 🙏", "مرسی ❤️"]
STALL_ALERT_H = 2             # kept for the old "nothing sent at all" case
WAIT_ALERT_H = 1              # a keyword comment waiting longer than this: alert, day or night
ALERT_REPEAT_H = 12           # do not email the same alert more often than this
CTA_MARKS = ("📩", "کامنت کن", "کامنت بذار")   # a caption with these asks for a DM keyword
# The word a caption tells people to comment, as in: کلمه‌ی «نقشه» رو کامنت کن.
# Anchored on کلمه because captions quote other things too, e.g. «چی بپزم؟».
_ASKED_KW = re.compile(r"کلمه\S*\s*[«\"\']([^»\"\']{1,30})[»\"\']")
RUN_BUDGET_S = 20 * 60       # stop starting new posts after 20 minutes; the next run carries on
WINDOW_DAYS = 7
MAX_DM_CHARS = 950           # Instagram refuses a DM over 1000 characters; 950 leaves room for the greeting swap (Ehsan, 4 Nov 2026)
PUBLIC_REPLIES = [
    "برات فرستادم، دایرکتت رو چک کن 📩",
    "فرستادم تو دایرکت 🌱",
    "دایرکتت رو ببین، اونجاست ✨",
    "تو دایرکت منتظرته 📩",
]
PUBLIC_REPLIES_EN = [
    "Just sent it, check your DMs 📩",
    "It's in your DMs 🌱",
    "Sent! Have a look at your DMs ✨",
]
BOUNCE_CODE = "2534001"      # inbox closed to pages / thread deleted: retrying never helps
# Follow gate, 26 Nov 2026 (Ehsan, like Higgsfield): with config dm.gate on, the
# comment gets a short DM with a button instead of the content. The tap goes to
# the Cloudflare Worker in worker/, which checks the follow and sends the content.
GATE_TEXT = "سلام! مرسی که کامنت گذاشتی 😊\nدکمه‌ی زیر رو بزن تا همین الان برات بفرستمش"
GATE_BUTTON = "بفرستش برام 📩"
INBOX_HOURS = 24             # Instagram's reply window for a message they sent us


def bounce_text(keyword, english=False):
    if english:
        return f"We couldn't send it, your DMs are closed to pages 🙏 Send us a DM with the word {keyword.upper()} and we'll reply with it"
    return f"نشد برات بفرستم، دایرکتت برای پیج‌ها بسته‌ست 🙏 یه دایرکت «{keyword}» بهمون بده تا برات بفرستیم"


class IGError(RuntimeError):
    pass


# ------------------------------------------------------------------ text

_TRANS = str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک", "ة": "ه", "ۀ": "ه", "أ": "ا", "إ": "ا", "آ": "ا"})

def norm(s):
    """Lower-case, Persian letter forms unified, no ZWNJ, tatweel, marks or spaces."""
    s = unicodedata.normalize("NFKC", s or "").translate(_TRANS).lower()
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return re.sub(r"[\s‌‍ـ]+", "", s)


_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def tokens(s):
    """Whole words of a comment, each normalised like norm(). ZWNJ, emoji and punctuation split words."""
    s = unicodedata.normalize("NFKC", s or "").translate(_DIGITS)
    return {norm(w) for w in re.split(r"[^\w]+|_", s) if norm(w)}


def hit(text, t, words, k):
    """Match rules, set 29 Sep 2026.
    A number keyword (the 7 Oct onward CTA) fires only when the comment IS that
    number, once digits are made Latin and spaces, emoji and punctuation are
    dropped: "5", "۵", "5 🙏" yes; "10/10", "۵ دقیقه" no.
    A keyword of 3 letters or fewer must be a whole word, so «ورد» no longer
    fires on «مورد», «متا» on «متاسفانه», «ویس» on «بنویس».
    Longer keywords keep the old contains-match, which catches misspellings."""
    nk = norm(k).translate(_DIGITS)
    if not nk:
        return False
    if nk.isdigit():
        bare = "".join(ch for ch in unicodedata.normalize("NFKC", text or "").translate(_DIGITS)
                       if ch.isalnum())
        return bare == nk
    if len(nk) <= 3:
        return nk in words
    if nk in t:
        return True
    # Misspellings (7 Oct 2026: «پرتمپت», «گیت آب», «جونای» never got their DM).
    # Only for short comments, so a long sentence never matches by accident.
    if len(t) <= len(nk) + 3:
        return edit_distance(t, nk) <= (1 if len(nk) <= 4 else 2)
    return False


def edit_distance(a, b):
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def matches(text, keywords, exclude):
    t = norm(text)
    words = tokens(text)
    if any(hit(text, t, words, x) for x in exclude):
        return False
    return any(hit(text, t, words, k) for k in keywords)


# ------------------------------------------------------------------ io

def load(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


GREETING = "سلام! مرسی که کامنت گذاشتی 😊"
GREETING_EN = "Hi! Thanks for your comment 😊"
GREETINGS_EN = [GREETING_EN, "Hi! Thank you for commenting 😊", "Hi 👋 Thanks for commenting!",
                "Hello! Thanks for your comment 🌱", "Hello! Thank you for your comment ✨"]
GREETINGS = [GREETING, "سلام! ممنون از کامنتت 😊", "سلام 👋 مرسی که کامنت گذاشتی!",
             "سلام! خوشحالم که کامنت گذاشتی 🌱", "سلام! مرسی از کامنتت ✨"]


def vary(msg):
    """Swap the stock greeting for one of a few (8 Oct 2026): hundreds of identical
    private replies in a row is what Meta throttles with HTTP 500 code 1."""
    if msg.startswith(GREETING):
        return random.choice(GREETINGS) + msg[len(GREETING):]
    if msg.startswith(GREETING_EN):
        return random.choice(GREETINGS_EN) + msg[len(GREETING_EN):]
    return msg


ENGLISH = {}   # rule id -> (English keywords, English message) for rules that have both languages
ASKED = {}   # rule id -> (asked word, earliest post time) for rules matched by the asked word


def load_rules():
    """[(caption_prefix, keywords, message, rule_id)] from both sources.
    A rule with no caption_starts has prefix "" (rule_for never picks it) and is
    matched by asked_rule() instead, from its "asked" word (added 19 Nov 2026)."""
    out = []
    old = load(RULES, {"rules": [], "exclude": []})
    exclude = old.get("exclude", [])
    ASKED.clear()
    ENGLISH.clear()
    for r in old.get("rules", []):
        out.append((r.get("caption_starts", ""), r["keywords"], r["message"], r["id"]))
        if r.get("asked") and not r.get("caption_starts"):
            ASKED[r["id"]] = (r["asked"], r.get("after", ""))
        if r.get("message_en") and r.get("keywords_en"):
            ENGLISH[r["id"]] = (r["keywords_en"], r["message_en"])
    for d in sorted(glob.glob(os.path.join(CONTENT, "*", "dm.json"))):
        folder = os.path.dirname(d)
        cap_path = os.path.join(folder, "caption.txt")
        if not os.path.exists(cap_path):
            continue
        dm = load(d)
        with open(cap_path, encoding="utf-8") as f:
            first = f.read().strip().split("\n")[0]
        if dm.get("dm_single") and dm.get("keywords"):
            out.append((first[:40], dm["keywords"], dm["dm_single"], os.path.basename(folder)))
    return out, exclude


def wants_english(rid, kws, text):
    """True when a comment used the post's English word, so it gets the English DM
    (Ehsan, 29 Dec 2026: GLASS gets English, «استکان» gets Farsi). keywords_en is a
    subset of keywords. The Farsi word wins if both are there. A Latin misspelling
    goes to the closest word."""
    if rid not in ENGLISH:
        return False
    t, words = norm(text), tokens(text)
    en = [norm(k) for k in ENGLISH[rid][0]]
    fa = [k for k in map(norm, kws) if k not in en]

    def exact(ks):
        return any(k in words if len(k) <= 3 else k in t for k in ks)
    if exact(fa):
        return False
    if exact(en):
        return True
    if any("\u0600" <= ch <= "\u06ff" for ch in t):
        return False                     # written in Farsi, no English word in it
    return min(edit_distance(t, k) for k in en) <= min((edit_distance(t, k) for k in fa), default=99)


def dm_for(rid, kws, msg, text):
    """The DM text for this comment or message, in the language of the word it used."""
    return ENGLISH[rid][1] if wants_english(rid, kws, text) else msg


def asked_words(caption):
    """Words a caption asks people to comment: کلمه‌ی «X», or any «X» in a caption with a CTA."""
    cap = caption or ""
    if not any(k in cap for k in CTA_MARKS):
        return set()
    found = [m.group(1) for m in _ASKED_KW.finditer(cap)] + re.findall(r"«([^»]{1,30})»", cap)
    return {norm(w).translate(_DIGITS) for w in found if norm(w)}


def asked_rule(media, rules):
    """Added 19 Nov 2026 (Ehsan: posts kept going out with no DM rule because their
    captions were written in Instagram's scheduler, not in this repo). A rule can
    name the word its post asks for instead of the caption's first words; the
    newest such rule whose "after" time the post is not older than wins."""
    want = asked_words(media.get("caption"))
    if not want:
        return None
    by_id = {r[3]: r for r in rules}
    best = None
    for rid, (word, after) in ASKED.items():
        if norm(word).translate(_DIGITS) not in want or rid not in by_id:
            continue
        try:
            if after and media.get("timestamp") and ts(media["timestamp"]) < ts(after):
                continue
        except ValueError:
            continue
        if best is None or after > best[0]:
            best = (after, by_id[rid])
    return best[1] if best else None


def rule_for(caption, rules):
    c = norm(caption)
    best = None
    for prefix, kws, msg, rid in rules:
        p = norm(prefix)
        if p and c.startswith(p) and (best is None or len(p) > len(norm(best[0]))):
            best = (prefix, kws, msg, rid)
    return best


# ------------------------------------------------------------------ api

class IG:
    def __init__(self, token, version):
        self.token = token
        self.base = f"https://graph.instagram.com/{version}"

    def _call(self, method, path, params=None, body=None):
        if path.startswith("http"):          # a paging "next" link, already signed
            url = path
        else:
            params = dict(params or {}, access_token=self.token)
            url = f"{self.base}{path}?{urllib.parse.urlencode(params)}"
        data, headers = None, {}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        elif method == "POST":
            data = b""
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            raise IGError(f"{method} {path[:60]} -> HTTP {e.code}: {e.read().decode(errors='replace')[:400]}") from None
        except urllib.error.URLError as e:
            raise IGError(f"{method} {path[:60]} -> {e.reason}") from None

    def me(self):
        return self._call("GET", "/me", {"fields": "user_id,username"})

    def recent_media(self, limit=1000):
        """Every post on the page, newest first. Pages through all of them (fixed
        7 Oct 2026: only the newest 60 were read, so a comment on an older post
        that went viral later was never seen)."""
        out = []
        r = self._call("GET", "/me/media", {"fields": "id,caption,timestamp", "limit": 100})
        while True:
            out += r.get("data", [])
            nxt = r.get("paging", {}).get("next")
            if not nxt or len(out) >= limit:
                return out
            r = self._call("GET", nxt)

    def comments(self, media_id, since=None):
        """All comments, or, when the API returns them newest first, stop paging
        once a whole page is older than `since` (fixed 7 Oct 2026: re-reading
        5,000 comments on the big posts every run made runs take 45 minutes)."""
        out = []
        try:
            r = self._call("GET", f"/{media_id}/comments", {"fields": "id,text,timestamp,from,username,replies{username,from}", "limit": 50})
        except IGError:   # older API versions without nested replies
            r = self._call("GET", f"/{media_id}/comments", {"fields": "id,text,timestamp,from,username", "limit": 50})
        while True:
            page = r.get("data", [])
            out += page
            nxt = r.get("paging", {}).get("next")
            if not nxt or len(out) > 6000:
                return out
            if since is not None and page:
                stamps = [ts(c["timestamp"]) for c in page if c.get("timestamp")]
                newest_first = all(a >= b for a, b in zip(stamps, stamps[1:]))
                if newest_first and stamps and stamps[-1] < since:
                    return out
            r = self._call("GET", nxt)

    def private_reply(self, comment_id, text):
        return self._call("POST", "/me/messages", body={"recipient": {"comment_id": comment_id}, "message": {"text": text}})

    def private_reply_button(self, comment_id, rid):
        """First DM of the follow gate: one line and a button whose tap the Worker answers."""
        return self._call("POST", "/me/messages", body={"recipient": {"comment_id": comment_id}, "message": {
            "attachment": {"type": "template", "payload": {"template_type": "button", "text": GATE_TEXT,
                "buttons": [{"type": "postback", "title": GATE_BUTTON, "payload": f"DANA:SEND:{rid}"}]}}}})

    def public_reply(self, comment_id, text):
        return self._call("POST", f"/{comment_id}/replies", {"message": text})

    def conversations(self):
        return self._call("GET", "/me/conversations", {
            "platform": "instagram", "limit": 50,
            "fields": "updated_time,messages.limit(10){id,created_time,from,message}"}).get("data", [])

    def send_to_user(self, user_id, text):
        return self._call("POST", "/me/messages", body={"recipient": {"id": user_id}, "message": {"text": text}})


def ts(s):
    return datetime.strptime(s.replace("Z", "+0000"), "%Y-%m-%dT%H:%M:%S%z")


# ------------------------------------------------------------------ main

def run(ig, cfg, state, now, log=print, checkpoint=None):
    dmcfg = cfg.get("dm", {})
    mode = os.environ.get("DM_MODE") or dmcfg.get("mode", "dry_run")
    start_at = ts(dmcfg["start_at"]) if dmcfg.get("start_at") else now
    look = os.environ.get("DM_LOOKBACK_HOURS") or dmcfg.get("dry_run_lookback_hours")
    if look and mode != "live":          # test runs only: look further back
        start_at = now - timedelta(hours=float(look))
    window_start = max(start_at, now - timedelta(days=WINDOW_DAYS))
    rules, exclude = load_rules()
    forget_retryable(state)

    try:
        who = ig.me()
    except IGError as e:
        log(f"CONNECTION BROKEN: {e}")
        return 2, 0
    own = {str(who.get("user_id", "")), who.get("username", "")}
    log(f"connected to @{who.get('username')} · mode={mode} · handling comments after {window_start.isoformat()}")

    started = time.monotonic()
    sends = errors = skipped = bounced = streak = posts_read = thanked = 0
    sending = True               # False once the send budget is used: read and count only
    oldest = None                # timestamp of the oldest keyword comment still waiting
    waiting = {}
    failures = []
    active = []                      # (media, rule) for every recent post with a rule, newest first
    pins = state.setdefault("_media_rules", {})     # media id -> rule id, fixed 7 Oct 2026
    by_id = {r[3]: r for r in rules}
    unmatched = []
    desk_seen = []                   # (media, rule, comments in the window) for the Reply Desk
    for m in ig.recent_media():
        rule = by_id.get(pins.get(m["id"])) or rule_for(m.get("caption", ""), rules) \
            or asked_rule(m, rules)
        if rule:
            # Once a post has matched, remember it by its id: editing the caption
            # later (it happened to the Opus 5.5 and iOS 27 posts) cannot break it.
            pins[m["id"]] = rule[3]
            active.append((m, rule))
        elif any(k in (m.get("caption") or "") for k in CTA_MARKS) and \
                ts(m["timestamp"]) >= now - timedelta(days=WINDOW_DAYS):
            cap = m.get("caption") or ""
            kw = _ASKED_KW.search(cap)
            unmatched.append({"id": m["id"], "caption": cap[:60],
                              "asks_for": kw.group(1).strip() if kw else ""})
    for u in unmatched:
        log(f"NO DM RULE for a post that asks for a keyword: {u['caption']}")
    for m, rule in active:
        # No cut-off on the POST's age (fixed 7 Oct 2026): Instagram's 7-day limit
        # is on the COMMENT, and old posts (Claude slides, Gemini, Photoshop) keep
        # pulling keyword comments. window_start already limits comments to 7 days.
        _, kws, msg, rid = rule
        done = state.setdefault(m["id"], {})
        users_done = {v.get("user") for v in done.values() if "failed" not in v}
        if dmcfg.get("bounce_backlog") and mode == "live":
            for cid, rec in done.items():
                if BOUNCE_CODE in rec.get("failed", "") and "bounced" not in rec and "bounce_failed" not in rec:
                    if bounced >= MAX_SENDS_PER_RUN:
                        break
                    bounce(ig, cid, rec, kws[0], now, log, rid)
                    bounced += 1
                    time.sleep(SEND_GAP_S)
        if time.monotonic() - started > RUN_BUDGET_S:
            log("time budget for this run used, the rest go next run")
            break
        try:
            comments = ig.comments(m["id"], since=window_start)
        except IGError as e:
            # One unreadable post must not stop the others (fixed 7 Oct 2026).
            err = str(e)[:300]
            failures.append({"post": rid, "user": "", "error": "read: " + err})
            log(f"READ FAILED {rid}: {err}")
            continue
        fresh = [c for c in comments if ts(c["timestamp"]) >= window_start]
        desk_seen.append((m, rule, fresh))
        posts_read += 1
        log(f"post {rid}: {len(comments)} comments read, {len(fresh)} in the window")
        # Oldest first (8 Oct 2026): Instagram returns newest first, so with a
        # backlog the oldest comments ran out of their 7-day DM window unsent.
        for c in sorted(comments, key=lambda c: c.get("timestamp", "")):
            if c["id"] in done or ts(c["timestamp"]) < window_start:
                continue
            frm = c.get("from") or {}
            user = frm.get("username") or c.get("username", "")
            if str(frm.get("id", "")) in own or user in own:
                continue
            if not matches(c.get("text", ""), kws, exclude):
                continue
            replies = (c.get("replies") or {}).get("data", [])
            if any((r.get("username") in own) or (str((r.get("from") or {}).get("id", "")) in own) for r in replies):
                if mode == "live":
                    done[c["id"]] = {"user": user, "at": now.isoformat(), "skipped": "we already replied"}
                skipped += 1
                continue
            if user in users_done:
                if mode == "live":
                    done[c["id"]] = {"user": user, "at": now.isoformat(), "skipped": "already sent to this person"}
                skipped += 1
                continue
            if not sending:
                break                    # budget spent: this post is only being counted now
            english = wants_english(rid, kws, c.get("text", ""))
            text = dm_for(rid, kws, msg, c.get("text", ""))
            word = ENGLISH[rid][0][0] if english else kws[0]
            if len(text) > MAX_DM_CHARS:
                # Too long: Instagram would refuse it and the person would wrongly be told
                # their inbox is closed. Leave the comment waiting; health() raises the alert.
                continue
            if streak >= MAX_ERROR_STREAK:
                log(f"{streak} failures in a row, Instagram is throttling: stopping, the rest go next run")
                sending = False
                break
            if mode != "live":
                log(f"[dry run] {rid}: would DM @{user} for «{c.get('text','')[:30]}»")
                continue
            try:
                if (cfg.get("dm") or {}).get("gate"):
                    ig.private_reply_button(c["id"], rid)
                else:
                    ig.private_reply(c["id"], vary(text))
            except IGError as e:
                errors += 1
                streak += 1
                err = str(e)[:300]
                failures.append({"post": rid, "user": user, "error": err})
                log(f"DM FAILED {rid} @{user}: {err}")
                # Fixed 7 Oct 2026: a burst of failures is Instagram throttling,
                # not hundreds of closed inboxes. Only a lone closed-inbox error
                # is final; everything else is retried on a later run.
                tries = state.setdefault("_tries", {})
                tries[c["id"]] = tries.get(c["id"], 0) + 1
                if (BOUNCE_CODE in err and streak == 1) or tries[c["id"]] >= MAX_TRIES:
                    # Final: a closed inbox, or a comment Instagram keeps refusing
                    # (same HTTP 500 run after run). Leave the public reply asking
                    # them to DM the keyword, so nobody is left without an answer.
                    done[c["id"]] = {"user": user, "at": now.isoformat(), "failed": err, "tries": tries.pop(c["id"]),
                                     "c_at": c.get("timestamp", ""), "text": (c.get("text") or "")[:120]}
                    bounce(ig, c["id"], done[c["id"]], word, now, log, rid, english)
                time.sleep(SEND_GAP_S * 3)
                continue
            streak = 0
            # c_at added 9 Nov 2026: without it the comment-to-DM wait cannot be measured.
            done[c["id"]] = {"user": user, "at": now.isoformat(), "c_at": c.get("timestamp", "")}
            if english:
                done[c["id"]]["lang"] = "en"
            users_done.add(user)
            sends += 1
            if checkpoint:
                checkpoint()
            log(f"DM sent {rid} @{user}")
            try:
                ig.public_reply(c["id"], random.choice(PUBLIC_REPLIES_EN if english else PUBLIC_REPLIES))
            except IGError as e:
                done[c["id"]]["public_failed"] = str(e)[:200]
                log(f"public reply failed {rid} @{user}: {e}")
            time.sleep(SEND_GAP_S)
        if mode == "live" and thanked < THANKS_PER_RUN:
            thanked += thank_emoji(ig, fresh, state, own, now, log, THANKS_PER_RUN - thanked)
        left, oldest_here = count_waiting(fresh, done, own, kws, exclude)
        if left:
            waiting[rid] = left
            if oldest_here and (oldest is None or oldest_here < oldest):
                oldest = oldest_here
        # Fixed 9 Nov 2026: this used to break out of the sweep once the send cap was
        # reached, so on a busy day only the 3-5 newest posts were ever read. Keyword
        # comments on older posts waited up to 22 hours and waiting_total counted a
        # fraction of the real backlog. Now the sweep always finishes; only the
        # SENDING stops.
        if not sending:
            continue
        if sends + errors >= MAX_SENDS_PER_RUN or time.monotonic() - started > SEND_BUDGET_S:
            log("send budget for this run used; still reading the remaining posts to count them")
            sending = False
        elif streak >= MAX_ERROR_STREAK:
            log(f"{streak} failures in a row, Instagram is throttling: no more sends this run")
            sending = False
    queue_sent = run_queue(ig, state, own, mode, now, log, extra=auto_items(state, now, log)) if mode == "live" else 0
    desk_snapshot(state, desk_seen, own, exclude, now)
    try:
        desk_inbox(ig, state, own, mode, now, log)
    except Exception as e:                       # never break the comment job
        log(f"desk inbox skipped: {e}")
    try:
        phone_alerts(state, now, log)
    except Exception as e:
        log(f"phone alert skipped: {e}")
    inbox_sent = 0
    if dmcfg.get("inbox", True) and sends < MAX_SENDS_PER_RUN:
        inbox_sent = answer_inbox(ig, state, active, own, exclude, mode, max(start_at, now - timedelta(hours=INBOX_HOURS)),
                                  now, MAX_SENDS_PER_RUN - sends, log)
    state["_report"] = {"at": now.isoformat(), "mode": mode, "sent": sends, "failed": errors,
                        "skipped": skipped, "inbox_sent": inbox_sent, "bounce_backlog": bounced,
                        "queue_replies": queue_sent, "thanks": thanked,
                        "failures": failures[:20]}
    log(f"done: {sends} sent, {errors} failed, {skipped} skipped, {inbox_sent} answered from the inbox")
    too_long = sorted({f"{r[3]} ({len(text)})" for _, r in active
                       for text in (r[2], ENGLISH.get(r[3], ([], ""))[1]) if len(text) > MAX_DM_CHARS})
    alert = health(state, now, mode, sends + inbox_sent, waiting, unmatched,
                   posts_read, len(active), log, too_long, oldest)
    # Fail the job (GitHub then emails the owner) when sending is broken
    # outright, or when health() raises an alert.
    return (1 if (errors and not sends) or alert else 0), sends


def has_our_reply(c, own):
    replies = (c.get("replies") or {}).get("data", [])
    return any((r.get("username") in own) or (str((r.get("from") or {}).get("id", "")) in own) for r in replies)


def thank_emoji(ig, comments, state, own, now, log, budget):
    """Comments that are only emoji or hearts get a short threaded thank-you
    (Ehsan, 7 Oct 2026: never leave a comment without the right response)."""
    log_ = state.setdefault("_thanked", {})
    n = 0
    for c in comments:
        if n >= budget:
            break
        frm = c.get("from") or {}
        user = frm.get("username") or c.get("username", "")
        if c["id"] in log_ or user in own or str(frm.get("id", "")) in own or has_our_reply(c, own):
            continue
        if any(ch.isalnum() for ch in (c.get("text") or "")):
            continue
        try:
            ig.public_reply(c["id"], THANKS[len(log_) % len(THANKS)])
            log_[c["id"]] = {"user": user, "at": now.isoformat()}
            n += 1
            time.sleep(SEND_GAP_S)
        except IGError as e:
            log(f"thank-you reply failed @{user}: {e}")
            break
    return n


def near_keyword(text, keyword):
    k = norm(keyword)
    return bool(k) and any(edit_distance(w, k) <= 2 for w in tokens(text) if len(w) >= 3)


def auto_items(state, now, log):
    """Reply Desk auto-send (added 7 Oct 2026). Groups Ehsan switched on in the
    app (desk_auto.json) are answered here without waiting for approval, using
    the last desk snapshot. Only "chat" (a thank-you), "tip" (thanks for a tip) and
    "wants_dm" (the post's DM) can ever be switched on; questions and spam always wait for him."""
    import desk_common
    auto = desk_common.load_auto()
    on = {g: v for g, v in auto["groups"].items() if g in desk_common.AUTO_GROUPS and v.get("on")}
    if not on:
        return []
    desk = state.get("_desk", {})
    done = state.get("_queue", {})
    skip = set(auto["skip"])
    try:
        rules, _ = load_rules()
        msgs = {r[3]: (r[1], r[2]) for r in rules}
    except Exception:
        msgs = {}
    thanks = auto["thanks"] or desk_common.THANKS
    out = []
    for it in desk.get("items", []):
        if it["id"] in done or it["id"] in skip:
            continue
        post = desk.get("posts", {}).get(it["media"], {})
        kws, msg = msgs.get(it.get("rule"), ([post.get("keyword", "")], ""))
        kw = post.get("keyword") or (kws[0] if kws else "")
        g = desk_common.group_of(it["text"], kw, near_keyword)
        if g not in on:
            continue
        try:
            at = ts(it["at"])
            since = ts(on[g].get("since", "2000-01-01T00:00:00+0000"))
        except (KeyError, ValueError):
            continue
        if at < since:
            continue
        if g == "chat":
            kind, text = "thanks", thanks[len(out) % len(thanks)]
        elif g == "tip":
            kind, text = "thanks", desk_common.TIP_REPLIES[len(out) % len(desk_common.TIP_REPLIES)]
        elif msg and now - at < timedelta(days=7):
            kind, text = "dm", dm_for(it.get("rule"), kws, msg, it["text"])
        else:
            kind, text = "nudge", "یه دایرکت «%s» بهمون بده تا برات بفرستیم 📩" % kw
        out.append({"id": it["id"], "media": it["media"], "user": it["user"], "kind": kind, "text": text,
                    "at": int(at.timestamp()), "via": "auto"})
    if out:
        log(f"auto-send: {len(out)} replies from switched-on groups ({', '.join(on)})")
    return out


def run_queue(ig, state, own, mode, now, log, extra=()):
    """Post the hand-written threaded replies in reply_queue.json, a few per run.
    Answers first, then thank-yous, then the 'DM us the keyword' replies.
    YouTube items (platform "yt") are left for scripts/yt_comments.py."""
    q = [i for i in load(QUEUE, {"items": []}).get("items", []) if i.get("platform", "ig") == "ig"]
    have = {i["id"] for i in q}
    q += [i for i in extra if i["id"] not in have]
    done = state.setdefault("_queue", {})
    order = {"dm": 0, "answer": 0, "thanks": 1, "nudge": 2}
    todo = [i for i in q if i.get("text") and i["id"] not in done]
    todo.sort(key=lambda i: (order.get(i.get("kind"), 3), -int(i.get("at") or 0)))
    sent = fails = 0
    for item in todo:
        if sent >= QUEUE_PER_RUN or fails >= MAX_ERROR_STREAK:
            break
        cid = item["id"]
        try:
            c = ig._call("GET", f"/{cid}", {"fields": "id,replies{username,from}"})
            # A retry from the Failed DMs tab: our "DM us the keyword" reply is
            # already under the comment, so do not treat that as answered.
            if has_our_reply(c, own) and not item.get("retry"):
                done[cid] = {"at": now.isoformat(), "skipped": "already answered"}
                continue
            if item.get("kind") == "dm":
                # Reply Desk: the post's DM, sent as Instagram's one private reply
                # to this comment (allowed within 7 days of the comment).
                ig.private_reply(cid, item["text"])
                if item.get("media"):
                    state.setdefault(item["media"], {})[cid] = {"user": item.get("user", ""), "at": now.isoformat(), "via": "desk"}
                try:
                    ig.public_reply(cid, random.choice(
                        PUBLIC_REPLIES_EN if item["text"].startswith(GREETING_EN) else PUBLIC_REPLIES))
                except IGError:
                    pass
            else:
                ig.public_reply(cid, item["text"])
            done[cid] = {"at": now.isoformat(), "kind": item.get("kind"), "via": item.get("via", "desk")}
            sent += 1
            fails = 0
        except IGError as e:
            err = str(e)[:200]
            log(f"queue reply failed {cid} @{item.get('user')}: {err}")
            if ("HTTP 400" in err and ("does not exist" in err or "Unsupported" in err)) or item.get("retry"):
                done[cid] = {"at": now.isoformat(), "failed": err}   # comment deleted, or a one-shot retry
            else:
                fails += 1
        time.sleep(SEND_GAP_S)
    left = len([i for i in q if i.get("text") and i["id"] not in done])
    if q:
        log(f"reply queue: {sent} posted this run, {left} left")
    state.setdefault("_health", {})["queue_left"] = left
    return sent


DESK_MAX = 400                # newest unanswered comments kept for the Reply Desk


def desk_snapshot(state, seen, own, exclude, now):
    """Unanswered comments for the Reply Desk app (desk/app.py), added 7 Oct 2026.
    Public comments only: the repo is public, so DMs are never written here.
    Leaves out our own comments, anything we already replied to, DM'd,
    thanked or queued, and keyword comments the job is about to DM."""
    handled = set(state.get("_thanked", {})) | set(state.get("_queue", {}))
    items = []
    for m, (_, kws, msg, rid), comments in seen:
        done = state.get(m["id"], {})
        for c in comments:
            frm = c.get("from") or {}
            user = frm.get("username") or c.get("username", "")
            if c["id"] in done or c["id"] in handled or user in own or str(frm.get("id", "")) in own:
                continue
            if has_our_reply(c, own) or matches(c.get("text", ""), kws, exclude):
                continue
            if not any(ch.isalnum() for ch in (c.get("text") or "")):
                continue                     # emoji-only: the job thanks those itself
            items.append({"id": c["id"], "media": m["id"], "rule": rid, "user": user,
                          "text": (c.get("text") or "")[:500], "at": c.get("timestamp", "")})
    items.sort(key=lambda i: i["at"], reverse=True)
    posts = {}
    for m, (_, kws, msg, rid), _c in seen:
        posts[m["id"]] = {"rule": rid, "keyword": kws[0] if kws else "",
                          "caption": (m.get("caption") or "").split("\n")[0][:80]}
    state["_desk"] = {"at": now.isoformat(), "items": items[:DESK_MAX],
                      "posts": {k: v for k, v in posts.items() if any(i["media"] == k for i in items[:DESK_MAX])}}


def desk_inbox(ig, state, own, mode, now, log):
    """Reply Desk DM inbox (added 7 Oct 2026). Conversations whose last message
    is theirs and inside Instagram's 24-hour reply window are written to
    state/desk_inbox.enc, sealed with DESK_KEY so DM text never sits in the
    public repo. Replies Ehsan approves arrive sealed in desk_out.enc and are
    sent here. Keyword DMs are still answered by answer_inbox()."""
    import desk_common
    key = os.environ.get("DESK_KEY", "").strip()
    if not key:
        return
    done = state.setdefault("_inbox_sent", {})
    out = desk_common.read_sealed(desk_common.OUTBOX_ENC, key, {"items": []})
    sent = 0
    if mode == "live":
        for it in out.get("items", []):
            if it.get("id") in done or not it.get("uid") or not it.get("text"):
                continue
            if sent >= 10:
                break
            try:
                ig.send_to_user(it["uid"], it["text"])
                done[it["id"]] = {"at": now.isoformat()}
                sent += 1
            except IGError as e:
                done[it["id"]] = {"at": now.isoformat(), "failed": str(e)[:200]}
                log(f"desk DM failed: {e}")
            time.sleep(SEND_GAP_S)
    convs = ig.conversations()
    keyword = {k for k in state.get("_inbox", {})}
    items = []
    for conv in convs:
        msgs = sorted((conv.get("messages") or {}).get("data", []), key=lambda x: x.get("created_time", ""))
        if not msgs:
            continue
        last = msgs[-1]
        frm = last.get("from") or {}
        uid, user = str(frm.get("id", "")), frm.get("username", "")
        if not uid or uid in own or user in own or last.get("id") in keyword or last.get("id") in done:
            continue
        try:
            if now - ts(last["created_time"]) > timedelta(hours=23):
                continue
        except (KeyError, ValueError):
            continue
        thread = [{"me": (str((m.get("from") or {}).get("id", "")) in own or (m.get("from") or {}).get("username") in own),
                   "text": (m.get("message") or "")[:600], "at": m.get("created_time", "")} for m in msgs[-6:]]
        items.append({"id": last["id"], "uid": uid, "user": user, "at": last.get("created_time", ""), "thread": thread})
    import hashlib
    digest = hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()[:16]
    if digest != state.get("_inbox_hash") or not os.path.exists(os.path.join(ROOT, "state", "desk_inbox.enc")):
        desk_common.write_sealed(os.path.join(ROOT, "state", "desk_inbox.enc"), key, {"at": now.isoformat(), "items": items})
        state["_inbox_hash"] = digest
    state.setdefault("_health", {})["inbox_waiting"] = len(items)
    if sent:
        log(f"desk inbox: {sent} DMs sent")


def phone_alerts(state, now, log):
    """Push to Ehsan's phone through ntfy (added 7 Oct 2026): questions or DMs
    waiting more than 2 hours, once each, never 23:00-08:00 London; and a
    Monday-morning nudge that the weekly summary is ready. Counts only, no
    comment text, because ntfy topics are not private."""
    import desk_common
    from zoneinfo import ZoneInfo
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        return
    local = now.astimezone(ZoneInfo("Europe/London"))
    # Added 9 Nov 2026: DMs stalling is the one thing Ehsan wants at any hour.
    hstate = state.get("_health", {})
    stalled = hstate.get("oldest_waiting_hours", 0) >= WAIT_ALERT_H
    if stalled:
        last_stall = state.get("_alerted_stall", "")
        if not last_stall or datetime.fromisoformat(last_stall) < now - timedelta(hours=1):
            state["_alerted_stall"] = now.isoformat()
            body = (f"DMs are behind: oldest keyword comment waiting "
                    f"{hstate.get('oldest_waiting_hours')} h, {hstate.get('waiting_total')} waiting")
            try:
                urllib.request.urlopen(urllib.request.Request(
                    "https://ntfy.sh/" + urllib.parse.quote(topic), data=body.encode(),
                    headers={"Title": "DMs behind", "Tags": "warning", "Priority": "high"},
                    method="POST"), timeout=20).read()
                log("phone alert (any hour): " + body)
            except Exception as e:
                log(f"stall push failed: {e}")
    # Added 12 Nov 2026. A post that asks for a keyword with no rule behind it
    # only ever reached a failed run and a GitHub email, and sat unnoticed for
    # two days while 14 people commented and got nothing. Same treatment as a
    # stall now: straight to the phone, at any hour, because every hour it
    # stands is more people left hanging. Repeated every 6 hours per post.
    norule = hstate.get("unmatched_posts") or []
    seen_nr = state.get("_alerted_norule")
    if seen_nr is not None:
        live = {u["id"] for u in norule}
        for k in list(seen_nr):
            if k not in live:
                seen_nr.pop(k)              # rule added, stop tracking it
        if not seen_nr:
            state.pop("_alerted_norule")
    if norule:
        seen_nr = state.setdefault("_alerted_norule", {})
        due = []
        for u in norule:
            last = seen_nr.get(u["id"])
            if not last or datetime.fromisoformat(last) < now - timedelta(hours=6):
                due.append(u)
        if due:
            for u in due:
                seen_nr[u["id"]] = now.isoformat()
            words = ", ".join(u.get("asks_for") or u["caption"][:20] for u in due)
            body = (f"{len(due)} post(s) ask for a keyword with no DM rule: {words}. "
                    f"Anyone commenting gets nothing until a rule is added.")
            try:
                urllib.request.urlopen(urllib.request.Request(
                    "https://ntfy.sh/" + urllib.parse.quote(topic), data=body.encode(),
                    headers={"Title": "Post has no DM rule", "Tags": "warning",
                             "Priority": "high"},
                    method="POST"), timeout=20).read()
                log("phone alert (any hour): " + body)
            except Exception as e:
                log(f"no-rule push failed: {e}")
    if local.hour < 8 or local.hour >= 23:
        return
    seen = state.setdefault("_alerted", {})
    old = now - timedelta(hours=2)
    new_q = []
    desk = state.get("_desk", {})
    for it in desk.get("items", []):
        if it["id"] in seen or it["id"] in state.get("_queue", {}):
            continue
        kw = desk.get("posts", {}).get(it["media"], {}).get("keyword", "")
        try:
            late = ts(it["at"]) < old and ts(it["at"]) > now - timedelta(days=3)
        except (KeyError, ValueError):
            continue
        if late and desk_common.group_of(it["text"], kw, near_keyword) == "question":
            new_q.append(it["id"])
    dms = state.get("_health", {}).get("inbox_waiting", 0)
    seen_fail = state.setdefault("_alerted_fail", {})
    new_fail = []
    for k, recs in state.items():
        if k.startswith("_") or not isinstance(recs, dict):
            continue
        for cid, r in recs.items():
            if r.get("failed") and cid not in seen_fail:
                try:
                    if datetime.fromisoformat(r["at"]) > now - timedelta(days=1):
                        new_fail.append(cid)
                except (KeyError, ValueError):
                    pass
    lines = []
    if new_q:
        lines.append(f"{len(new_q)} question{'s' if len(new_q) > 1 else ''} waiting over 2 hours")
    last_dm = state.get("_alerted_dm", "")
    if dms and (not last_dm or datetime.fromisoformat(last_dm) < now - timedelta(hours=3)):
        lines.append(f"{dms} DM{'s' if dms > 1 else ''} waiting for a reply")
        state["_alerted_dm"] = now.isoformat()
    if new_fail:
        lines.append(f"{len(new_fail)} keyword DM{'s' if len(new_fail) > 1 else ''} failed, see the Failed DMs tab")
    week = local.strftime("%G-W%V")
    if local.weekday() == 0 and state.get("_weekly_push") != week:
        lines.append("Weekly summary is ready in the Weekly tab")
        state["_weekly_push"] = week
    if not lines:
        return
    req = urllib.request.Request("https://ntfy.sh/" + urllib.parse.quote(topic), data="\n".join(lines).encode(),
                                 headers={"Title": "Reply Desk", "Tags": "speech_balloon"}, method="POST")
    urllib.request.urlopen(req, timeout=20).read()
    for i in new_q:
        seen[i] = now.isoformat()
    for i in new_fail:
        seen_fail[i] = now.isoformat()
    state["_alerted_fail"] = {k: v for k, v in seen_fail.items() if v >= (now - timedelta(days=10)).isoformat()}
    cut = (now - timedelta(days=10)).isoformat()
    state["_alerted"] = {k: v for k, v in seen.items() if v >= cut}
    log("phone alert: " + "; ".join(lines))


def count_waiting(comments, done, own, kws, exclude):
    """Keyword comments in the window that still have no DM and no reply from us.
    Returns (count, timestamp of the oldest one) so health() can alert on the wait
    itself rather than on whether anything was sent."""
    users = {v.get("user") for v in done.values() if "failed" not in v}
    n = 0
    oldest = None
    for c in comments:
        frm = c.get("from") or {}
        user = frm.get("username") or c.get("username", "")
        if c["id"] in done or user in own or str(frm.get("id", "")) in own or user in users:
            continue
        if not matches(c.get("text", ""), kws, exclude):
            continue
        replies = (c.get("replies") or {}).get("data", [])
        if any((r.get("username") in own) or (str((r.get("from") or {}).get("id", "")) in own) for r in replies):
            continue
        n += 1
        at = c.get("timestamp")
        if at and (oldest is None or at < oldest):
            oldest = at
    return n, oldest


def health(state, now, mode, sent, waiting, unmatched, posts_read, posts_total, log, too_long=(), oldest=None):
    """Write state['_health'] every run and decide whether to alert (added 7 Oct 2026,
    after a bug left ~800 people without their DM for days unnoticed)."""
    h = state.setdefault("_health", {})
    if sent:
        h["last_sent_at"] = now.isoformat()
    waited_h = 0.0
    if oldest:
        try:
            waited_h = (now - ts(oldest)).total_seconds() / 3600
        except ValueError:
            waited_h = 0.0
    h.update({"at": now.isoformat(), "mode": mode, "waiting": waiting,
              "waiting_total": sum(waiting.values()), "unmatched_posts": unmatched,
              "posts_read": posts_read, "posts_with_rule": posts_total,
              "oldest_waiting_at": oldest, "oldest_waiting_hours": round(waited_h, 2),
              "swept_all_posts": posts_read >= posts_total})
    problems = []
    last = h.get("last_sent_at")
    # Fixed 9 Nov 2026. The old test was "nothing sent for 2 hours". On a busy day every
    # run sent its full cap, so last_sent_at was refreshed every run and this never fired
    # while comments on older posts waited 22 hours. Alert on the WAIT instead.
    if mode == "live" and waited_h >= WAIT_ALERT_H:
        worst = sorted(waiting.items(), key=lambda kv: -kv[1])[:5]
        problems.append(f"a keyword comment has been waiting {waited_h:.1f} hours; "
                        f"{h['waiting_total']} waiting across {len(waiting)} post(s), worst: "
                        + ", ".join(f"{k} ({v})" for k, v in worst))
    elif mode == "live" and h["waiting_total"] and \
            (not last or datetime.fromisoformat(last) < now - timedelta(hours=STALL_ALERT_H)):
        problems.append(f"{h['waiting_total']} keyword comments waiting and nothing sent for "
                        f"{STALL_ALERT_H}+ hours: {waiting}")
    if unmatched:
        problems.append(f"{len(unmatched)} post(s) ask for a keyword but have no DM rule: "
                        + "; ".join(u["caption"] for u in unmatched))
    if too_long:
        problems.append(f"{len(too_long)} DM text(s) over {MAX_DM_CHARS} characters, not being sent until shortened: "
                        + ", ".join(too_long))
    h["problems"] = problems
    if not problems:
        h.pop("alerted_at", None)
        return False
    for p in problems:
        log("ALERT: " + p)
    last_alert = h.get("alerted_at")
    if last_alert and datetime.fromisoformat(last_alert) > now - timedelta(hours=ALERT_REPEAT_H):
        return False                       # already emailed for this, stay quiet
    h["alerted_at"] = now.isoformat()
    return True


def forget_retryable(state):
    """Drop failure records that were not final, so those comments are tried again:
    Instagram 500s, and closed-inbox errors whose public reply also failed (the
    7 Oct 2026 throttling burst). Real closed inboxes keep their record."""
    for mid, recs in state.items():
        if mid.startswith("_") or not isinstance(recs, dict):
            continue
        for cid in list(recs):
            r = recs[cid]
            f = r.get("failed", "")
            if f and ("bounce_failed" in r or ("HTTP 500" in f and not r.get("tries"))):
                del recs[cid]


def bounce(ig, comment_id, rec, keyword, now, log, rid, english=False):
    """Public threaded reply when the DM could not be delivered. Once per comment."""
    try:
        ig.public_reply(comment_id, bounce_text(keyword, english))
        rec["bounced"] = now.isoformat()
        log(f"bounce reply left {rid} @{rec.get('user')}")
    except IGError as e:
        rec["bounce_failed"] = str(e)[:200]
        log(f"bounce reply failed {rid} @{rec.get('user')}: {e}")


def answer_inbox(ig, state, active, own, exclude, mode, since, now, budget, log):
    """Send the post's DM to people who messaged the page one of its keywords."""
    try:
        convs = ig.conversations()
    except IGError as e:
        log(f"inbox not readable, skipped this run: {e}")
        return 0
    box = state.setdefault("_inbox", {})
    got = {}                                         # media id -> usernames already sent by comment
    sent = 0
    for conv in convs:
        msgs = (conv.get("messages") or {}).get("data", [])
        for mm in sorted(msgs, key=lambda x: x.get("created_time", "")):
            if sent >= budget:
                return sent
            frm = mm.get("from") or {}
            uid, user = str(frm.get("id", "")), frm.get("username", "")
            if not uid or uid in own or user in own or mm.get("id") in box:
                continue
            try:
                if ts(mm["created_time"]) < since:
                    continue
            except (KeyError, ValueError):
                continue
            hit = None
            for m, (_, kws, msg, rid) in active:     # newest post first
                if matches(mm.get("message", ""), kws, exclude):
                    hit = (m, kws, msg, rid)
                    break
            if not hit:
                continue
            m, kws, msg, rid = hit
            msg = dm_for(rid, kws, msg, mm.get("message", ""))
            if m["id"] not in got:
                got[m["id"]] = {v.get("user") for v in state.get(m["id"], {}).values() if "failed" not in v}
            if user in got[m["id"]] or any(v.get("uid") == uid and v.get("rule") == rid and "failed" not in v
                                          for v in box.values()):
                if mode == "live":
                    box[mm["id"]] = {"user": user, "uid": uid, "rule": rid, "at": now.isoformat(), "skipped": "already has it"}
                continue
            if len(msg) > MAX_DM_CHARS:
                continue
            if mode != "live":
                log(f"[dry run] inbox {rid}: would DM @{user} for «{mm.get('message','')[:30]}»")
                continue
            try:
                ig.send_to_user(uid, msg)
            except IGError as e:
                box[mm["id"]] = {"user": user, "uid": uid, "rule": rid, "at": now.isoformat(), "failed": str(e)[:300]}
                log(f"inbox DM FAILED {rid} @{user}: {e}")
                continue
            box[mm["id"]] = {"user": user, "uid": uid, "rule": rid, "at": now.isoformat()}
            got[m["id"]].add(user)
            sent += 1
            log(f"inbox DM sent {rid} @{user}")
            time.sleep(SEND_GAP_S)
    return sent


def prune(state, now, days=90):
    """Forget sent-message records older than the privacy policy allows."""
    cutoff = now - timedelta(days=days)
    for mid in list(state):
        if mid.startswith("_") and mid not in ("_inbox", "_inbox_sent"):
            continue
        recs = state[mid]
        for cid in list(recs):
            try:
                if datetime.fromisoformat(recs[cid]["at"]) < cutoff:
                    del recs[cid]
            except (KeyError, ValueError):
                pass
        if not recs:
            del state[mid]


def main():
    token = os.environ.get("IG_ACCESS_TOKEN", "").strip()
    if not token:
        print("CONNECTION BROKEN: IG_ACCESS_TOKEN is empty")
        return 2
    cfg = load(CONFIG, {})
    state = load(STATE, {})
    ig = IG(token, cfg.get("api_version", "v25.0"))
    now = datetime.now(timezone.utc)
    # Save after every send and on any crash, so a run that dies half way
    # (7 Oct 2026: two runs died after sending and recorded nothing) keeps
    # its record and nobody is messaged twice.
    try:
        code, _ = run(ig, cfg, state, now, checkpoint=lambda: save(STATE, state))
    finally:
        prune(state, now)
        save(STATE, state)
    return code


if __name__ == "__main__":
    sys.exit(main())
