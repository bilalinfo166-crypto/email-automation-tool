"""Real-time Cross-Domain Email Warmup Engine (pool-based).

KEY IDEA: Warmup works best when DIFFERENT domains email each other.
- We build a shared POOL of all warmup-enabled senders (app-password
  inboxes; OAuth inboxes warm up through app/warmup.py's manual batch)
- Sender A (userX@domain1.com) emails Sender B (userY@domain2.com)
- We NEVER pair two senders from the SAME domain, and never email an
  inbox from itself under another dashboard/mode row
- More inboxes join -> bigger pool -> better, more natural warmup

Safety comes from app/warmup_policy.py, shared with the manual batch:
gradual day-wise ramp (2/day new -> 40/day ceiling), each sender's own
daily_cap, halved volume on shaky bounce/health, and an outright pause
at >=5% bounce rate. A cycle also caps how much of a day's allowance
one run may spend, so volume spreads across the day instead of bursting.

Each warmup email carries an X-Warmup header (and "WU" in the subject).
The receiving side rescues it from spam, marks it important, reads it,
and often replies — but only to senders that are actually in the pool,
so a stranger's mail that merely mentions "WU" never gets a reply.
"""
import imaplib
import smtplib
import email
import email.utils
import random
import time
import threading
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

from .database import SessionLocal, Sender
from . import health_engine
from . import security
from . import warmup_policy as policy

_warmup_thread = None
_thread = None            # alias: crm_routes historically checked _thread
_warmup_running = False
_stop_event = threading.Event()
_state_lock = threading.Lock()
_cycle_lock = threading.Lock()
_interval_minutes = 90
_last_cycle = None

MAX_CYCLE_SENDS = 60      # one cycle never sends more than this, pool-wide
MAX_RESCUE_PER_CYCLE = 30
MAX_REPLIES_PER_INBOX = 5

WARMUP_SUBJECTS = [
    "WU · Quick catch up", "WU · Following up", "WU · Project update",
    "WU · Notes from today", "WU · Re: last week", "WU · Quick question",
    "WU · Thanks for the update", "WU · Meeting recap", "WU · Next steps",
    "WU · Checking in", "WU · Re: proposal", "WU · Weekly sync",
    "WU · Draft for review", "WU · Some feedback", "WU · Friendly reminder",
    "WU · Great work", "WU · Let's connect", "WU · Update inside",
]

WARMUP_BODIES = [
    # short (10-25 words)
    "Hi,\n\nJust following up on what we discussed. Everything looks good — let me know if you need anything else.\n\nBest",
    "Hey,\n\nThanks for sending that over. I've reviewed it and it all makes sense. Talk soon.\n\nCheers",
    "Hello,\n\nQuick update — things are moving nicely. I'll share more later this week.\n\nRegards",
    "Hi,\n\nAppreciate the quick turnaround. Let's touch base tomorrow to finalize.\n\nThanks",
    "Hey,\n\nGood progress today. I've noted the changes and will update accordingly.\n\nBest",
    # medium (30-55 words)
    "Hi there,\n\nHope your week is going well. I wanted to circle back on the notes you shared earlier — they were really helpful and gave me a clearer picture of where things stand. I'll put together a short summary and send it your way before the weekend.\n\nBest regards",
    "Hello,\n\nThanks again for the call yesterday. I've had some time to think it over and I agree with the direction we settled on. A couple of small details still need ironing out, but nothing major. Let's keep the momentum going and check in again mid-week.\n\nCheers",
    "Hey,\n\nJust a quick note to say the materials arrived and everything looks complete. I went through each section carefully and didn't spot any issues. I'll start on my part first thing tomorrow and keep you posted as things progress.\n\nTalk soon",
    "Hi,\n\nAppreciate you being flexible with the timing this week. Things have been a little hectic on my end, but I'm caught up now and ready to move forward. I'll have the next piece ready shortly and will flag anything that needs your input.\n\nThanks so much",
    # longer (65-100 words)
    "Hi,\n\nI hope this finds you well. I wanted to take a moment to properly thank you for all the effort you've put in recently — it hasn't gone unnoticed. The way everything came together was genuinely impressive, and it made the whole process far smoother than I expected. I've gone back through the details a second time and I'm happy to say I don't have any concerns at all. Whenever you're ready, I think we're in a great position to take the next step. Looking forward to it.\n\nWarm regards",
    "Hello,\n\nThanks for your patience while I worked through everything on my side. It took a little longer than planned, but I wanted to make sure I gave it the attention it deserved rather than rushing. Having now reviewed all the pieces together, I'm confident we're on the right track. There are one or two minor things I'd like to run past you, but they're small and shouldn't hold anything up. Let me know a good time to chat this week and we'll wrap up the remaining points.\n\nAll the best",
    "Hey,\n\nJust wanted to send a proper update rather than another quick line. Overall things are progressing really well and I'm pleased with how it's shaping up. I spent a good part of today going through the finer details and everything is holding together nicely. A few areas could still be polished slightly, but the core is solid and I don't foresee any problems. I'll keep chipping away at the smaller items and should have a more complete version to share with you by the end of the week.\n\nCheers for now",
    "Hi,\n\nHope you're keeping well. I realised it had been a little while since my last proper note, so I wanted to check in and let you know where things stand. The good news is that everything is moving along steadily and there haven't been any surprises. I've made a point of double-checking the important parts, and they all look sound. If anything comes up that needs your attention I'll reach out straight away, but for now you can consider things well in hand.\n\nSpeak soon",
]

WARMUP_REPLIES = [
    "Thanks, sounds good!", "Perfect, appreciate it.", "Got it, will do.",
    "Great, thanks for confirming.", "Noted, talk soon.", "Awesome, thank you!",
    "Understood, thanks.", "That works for me.", "Cheers, speak soon.",
]


def _domain_of(email_addr):
    return policy.domain_of(email_addr)


def _per_cycle_limit(sender) -> int:
    """How much of today's allowance a single cycle may spend.

    New inboxes spread their tiny allowance across the day (1/cycle);
    mature ones may move a little faster. The daily target in
    warmup_policy still binds on top of this.
    """
    day = policy.day_of(sender)
    if day < 3:
        return 1
    if day < 7:
        return 2
    if day < 14:
        return 3
    return 4


def _build_pool(db):
    """ALL warmup-enabled senders with app passwords, one row per inbox.

    Returns list of (email, decrypted_pw, name, sender_obj). The same
    inbox connected in two dashboards is one pool member, not two —
    counting it twice would double its volume. Daily counters are
    rolled over here so a new day starts with a fresh allowance.
    """
    senders = db.query(Sender).filter(Sender.warmup == True).all()  # noqa: E712
    pool = []
    for s in policy.dedupe_senders(senders):
        if not s.app_password:
            continue
        try:
            pw = security.decrypt(s.app_password)
        except Exception:
            continue
        policy.reset_daily(s)
        s.warmup_day = policy.day_of(s)
        pool.append((s.email, pw, s.name or "", s))
    return pool


def _pick_targets(from_email, pool, count):
    """Pick warmup targets — NEVER same domain, never self, no repeats,
    spread across recipient domains (see warmup_policy.pick_targets)."""
    by_email = {policy.normalize_email(p[0]): p for p in pool}
    picked = policy.pick_targets(from_email, list(by_email), count)
    return [by_email[addr] for addr in picked]


def _classify_smtp_error(exc) -> str:
    """'auth' (stop using this inbox), 'bounce' (counts against health),
    or 'transient' (try again next cycle)."""
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "auth"
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "bounce"
    code = getattr(exc, "smtp_code", None)
    if code in (535, 534):
        return "auth"
    if code in (550, 551, 553, 554):
        return "bounce"
    return "transient"


def _send_warmup_result(from_email, from_pw, from_name, to_email):
    """Returns (subject, None) on success, (None, error_kind) on failure."""
    subject = random.choice(WARMUP_SUBJECTS)
    body = random.choice(WARMUP_BODIES)
    msg = MIMEMultipart()
    msg["From"] = f"{from_name} <{from_email}>" if from_name else from_email
    msg["To"] = to_email
    msg["Subject"] = subject
    msg["X-Warmup"] = "true"
    msg.attach(MIMEText(body, "plain"))
    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as s:
            s.ehlo(); s.starttls(); s.login(from_email, from_pw)
            s.send_message(msg)
        return subject, None
    except Exception as e:
        kind = _classify_smtp_error(e)
        print(f"[Warmup] Send fail ({kind}) {from_email}->{to_email}: {e}")
        return None, kind


def _send_warmup(from_email, from_pw, from_name, to_email):
    subject, _kind = _send_warmup_result(from_email, from_pw, from_name,
                                         to_email)
    return subject


def _search_warmup(mail, unseen_only=False):
    """Message numbers of warmup mail in the selected folder.

    The X-Warmup header is the precise marker; the old SUBJECT "WU"
    search also matched unrelated real mail. Header search is tried
    first, subject search is only a fallback for servers that reject it.
    """
    prefix = "UNSEEN " if unseen_only else ""
    for criteria in (f'{prefix}HEADER X-Warmup "true"',
                     f'{prefix}SUBJECT "WU"'):
        try:
            typ, data = mail.search(None, criteria)
        except Exception:
            continue
        if typ == "OK" and data and data[0]:
            return data[0].split()
        if typ == "OK":
            return []
    return []


def _rescue_and_reply(email_addr, app_password, pool_emails=None,
                      sender_obj=None):
    """Rescue warmup mail from spam, mark important, read, reply.

    Replies go only to pool members on a different domain (never to a
    stranger whose mail matched the search), at most
    MAX_REPLIES_PER_INBOX per cycle, and only while this inbox still
    has warmup allowance left today — a reply is a send like any other.
    Returns (rescued, replied).
    """
    rescued = 0
    replied = 0
    own = policy.normalize_email(email_addr)
    pool_set = {policy.normalize_email(e) for e in (pool_emails or [])}
    mail = None
    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com", timeout=30)
        mail.login(email_addr, app_password)

        # SPAM -> INBOX ("mark not spam"). This is the key reputation move:
        # mail that lands in spam but gets pulled back teaches Gmail the
        # sender is wanted. Also mark it read/important/flagged, the same
        # engagement an inbox copy gets.
        try:
            spam_ok = False
            for folder in ('"[Gmail]/Spam"', "[Gmail]/Spam", "Spam"):
                try:
                    typ, _ = mail.select(folder)
                    if typ == "OK":
                        spam_ok = True
                        break
                except Exception:
                    continue
            if spam_ok:
                for num in _search_warmup(mail)[:MAX_RESCUE_PER_CYCLE]:
                    mail.store(num, '+X-GM-LABELS', '\\Inbox')
                    mail.store(num, '-X-GM-LABELS', '\\Spam')
                    mail.store(num, '+X-GM-LABELS', '\\Important')
                    mail.store(num, '+FLAGS', '(\\Seen \\Flagged)')
                    rescued += 1
                if rescued:
                    print(f"[Warmup] {email_addr}: rescued {rescued} "
                          f"email(s) from spam -> inbox (marked not-spam).")
        except Exception as e:
            print(f"[Warmup] {email_addr}: spam rescue error: {e}")

        # INBOX: read + important + reply (headers only — no need to
        # download whole bodies to decide on a reply).
        try:
            mail.select("INBOX")
            for num in _search_warmup(mail, unseen_only=True)[:8]:
                mail.store(num, '+FLAGS', '(\\Seen \\Flagged)')
                mail.store(num, '+X-GM-LABELS', '\\Important')
                if replied >= MAX_REPLIES_PER_INBOX:
                    continue
                if sender_obj is not None \
                        and policy.remaining_today(sender_obj) <= 0:
                    continue
                if random.random() <= 0.4:
                    continue    # ~60% reply rate looks human, 100% doesn't
                _typ, msgdata = mail.fetch(
                    num, '(BODY.PEEK[HEADER.FIELDS '
                         '(FROM SUBJECT MESSAGE-ID)])')
                if not msgdata or not msgdata[0]:
                    continue
                msg = email.message_from_bytes(msgdata[0][1])
                reply_to = policy.normalize_email(
                    email.utils.parseaddr(msg["From"] or "")[1])
                if not reply_to or reply_to == own:
                    continue
                if pool_set and reply_to not in pool_set:
                    continue    # not a pool member — never auto-reply
                if policy.domain_of(reply_to) == policy.domain_of(own):
                    continue
                orig = msg["Subject"] or "WU"
                r = MIMEText(random.choice(WARMUP_REPLIES), "plain")
                r["From"] = email_addr
                r["To"] = reply_to
                r["Subject"] = orig if orig.lower().startswith("re:") \
                    else "Re: " + orig
                r["X-Warmup"] = "true"
                if msg["Message-ID"]:
                    r["In-Reply-To"] = msg["Message-ID"]
                    r["References"] = msg["Message-ID"]
                try:
                    with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as s:
                        s.ehlo(); s.starttls(); s.login(email_addr,
                                                         app_password)
                        s.send_message(r)
                    replied += 1
                    if sender_obj is not None:
                        sender_obj.warmup_sent_today = \
                            (sender_obj.warmup_sent_today or 0) + 1
                        sender_obj.sent_today = \
                            (sender_obj.sent_today or 0) + 1
                        sender_obj.total_sent = \
                            (sender_obj.total_sent or 0) + 1
                        sender_obj.replies = \
                            (sender_obj.replies or 0) + 1
                except Exception:
                    pass
        except Exception as e:
            print(f"[Warmup] {email_addr}: inbox pass error: {e}")
    except Exception as e:
        print(f"[Warmup] IMAP fail {email_addr}: {e}")
    finally:
        if mail is not None:
            try:
                mail.logout()
            except Exception:
                pass
    return rescued, replied


def run_warmup_cycle(mode=None):
    """One warmup cycle using the FULL cross-domain pool.

    mode is ignored for pairing (pool is global) but kept for API
    compatibility. Overlapping cycles (background loop + manual
    run-once) are refused instead of double-sending.
    """
    global _last_cycle
    if not _cycle_lock.acquire(blocking=False):
        return {"error": "A warmup cycle is already running.",
                "sent": 0, "rescued": 0, "replied": 0}
    db = SessionLocal()
    stats = {"sent": 0, "rescued": 0, "replied": 0, "skipped": 0,
             "pool_size": 0, "domains": 0, "paused": []}
    try:
        pool = _build_pool(db)
        stats["pool_size"] = len(pool)
        domains = {_domain_of(p[0]) for p in pool}
        domains.discard("")
        stats["domains"] = len(domains)
        db.commit()     # persist daily-counter rollovers

        if len(pool) < 2:
            return {"error": "Need at least 2 warmup senders", **stats}
        if len(domains) < 2:
            return {"error": "All senders are same domain. Warmup needs 2+ "
                             "different domains for safety. Add senders "
                             "from another domain, or more users need to "
                             "join the pool.", **stats}

        by_email = {policy.normalize_email(p[0]): p for p in pool}
        for _em, _pw, _nm, s_obj in pool:
            reason = policy.pause_reason(s_obj)
            if reason:
                stats["paused"].append({"email": s_obj.email,
                                        "reason": reason})
                if s_obj.status not in policy.NON_SENDING_STATUSES:
                    s_obj.status = "paused"
        db.commit()

        pairs = policy.plan_pairs(
            [p[3] for p in pool], MAX_CYCLE_SENDS,
            per_sender_limit=_per_cycle_limit)
        dead = set()    # auth-failed this cycle: don't retry them
        for frm_obj, to_obj in pairs:
            frm_key = policy.normalize_email(frm_obj.email)
            if frm_key in dead:
                stats["skipped"] += 1
                continue
            _em, from_pw, from_name, _o = by_email[frm_key]
            subject, kind = _send_warmup_result(
                frm_obj.email, from_pw, from_name, to_obj.email)
            if subject:
                stats["sent"] += 1
                frm_obj.warmup_sent_today = \
                    (frm_obj.warmup_sent_today or 0) + 1
                frm_obj.sent_today = (frm_obj.sent_today or 0) + 1
                frm_obj.total_sent = (frm_obj.total_sent or 0) + 1
                health_engine.refresh_sender_health(frm_obj)
            else:
                stats["skipped"] += 1
                if kind == "auth":
                    frm_obj.status = "auth_failed"
                    dead.add(frm_key)
                elif kind == "bounce":
                    # A refused warmup recipient is a real bounce signal:
                    # count it, and let the pause rule bite next cycle.
                    frm_obj.failed = (frm_obj.failed or 0) + 1
                    frm_obj.total_sent = (frm_obj.total_sent or 0) + 1
                    frm_obj.sent_today = (frm_obj.sent_today or 0) + 1
                    frm_obj.warmup_sent_today = \
                        (frm_obj.warmup_sent_today or 0) + 1
                    health_engine.refresh_sender_health(frm_obj)
                    if policy.pause_reason(frm_obj) and \
                            frm_obj.status not in \
                            policy.NON_SENDING_STATUSES:
                        frm_obj.status = "paused"
                        dead.add(frm_key)
            db.commit()     # counters survive a crash mid-cycle
            time.sleep(random.uniform(3, 8))

        # Rescue + reply phase. Give fresh mail a moment to land first,
        # but don't wait when nothing was sent (old spam may still need
        # rescuing, and the manual endpoint shouldn't hang).
        if stats["sent"]:
            time.sleep(15)
        pool_emails = [p[0] for p in pool]
        for email_addr, pw, _nm, s_obj in pool:
            if policy.normalize_email(email_addr) in dead:
                continue
            r, rep = _rescue_and_reply(email_addr, pw, pool_emails, s_obj)
            stats["rescued"] += r
            stats["replied"] += rep
            if rep:
                health_engine.refresh_sender_health(s_obj)
            db.commit()
    except Exception as e:
        print(f"[Warmup] Cycle error: {e}")
        stats["error"] = str(e)
        try:
            db.rollback()
        except Exception:
            pass
    finally:
        db.close()
        _cycle_lock.release()
    _last_cycle = dict(stats)
    return stats


def _warmup_loop(interval_minutes):
    global _warmup_running
    while not _stop_event.is_set():
        print("[Warmup] Running cross-domain cycle...")
        stats = run_warmup_cycle()
        print(f"[Warmup] Done: {stats}")
        # Interruptible wait: stop_warmup() takes effect immediately
        # instead of after the whole interval.
        if _stop_event.wait(interval_minutes * 60):
            break
    _warmup_running = False


def start_warmup(mode="client", interval_minutes=90):
    global _warmup_thread, _thread, _warmup_running, _interval_minutes
    try:
        interval_minutes = int(interval_minutes)
    except (TypeError, ValueError):
        interval_minutes = 90
    interval_minutes = max(15, min(interval_minutes, 24 * 60))
    with _state_lock:
        if _warmup_thread is not None and _warmup_thread.is_alive() \
                and not _stop_event.is_set():
            return {"status": "already running",
                    "interval_minutes": _interval_minutes}
        _stop_event.clear()
        _interval_minutes = interval_minutes
        _warmup_running = True
        _warmup_thread = threading.Thread(
            target=_warmup_loop, args=(interval_minutes,), daemon=True)
        _thread = _warmup_thread
        _warmup_thread.start()
    return {"status": "started", "interval_minutes": interval_minutes}


def stop_warmup():
    global _warmup_running
    _stop_event.set()
    _warmup_running = False
    return {"status": "stopped", "running": False}


def warmup_status():
    running = bool(_warmup_thread is not None
                   and _warmup_thread.is_alive()
                   and not _stop_event.is_set())
    return {"running": running, "interval_minutes": _interval_minutes,
            "last_cycle": _last_cycle}


def pool_info(db):
    """Info about the warmup pool (old keys kept, eligibility added)."""
    pool = _build_pool(db)
    domains = {}
    eligible = 0
    paused = 0
    for em, _pw, _nm, s_obj in pool:
        d = _domain_of(em)
        domains[d] = domains.get(d, 0) + 1
        if policy.pause_reason(s_obj):
            paused += 1
        elif policy.remaining_today(s_obj) > 0:
            eligible += 1
    return {
        "pool_size": len(pool),
        "domains": len(domains),
        "domain_breakdown": domains,
        "can_warmup": len(domains) >= 2,
        "eligible_senders": eligible,
        "paused_senders": paused,
    }
