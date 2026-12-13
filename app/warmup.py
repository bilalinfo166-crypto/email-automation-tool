"""Inbox warmup — manual batch path.

Honest scope: warmup here means sending a small, gradually-increasing number of
plain emails BETWEEN THE USER'S OWN CONNECTED INBOXES (owned mailboxes only).
It builds sending history/reputation on those accounts. It does NOT fabricate
engagement with third parties and never emails anyone the user doesn't own.

Safety (shared with the background pool engine via app/warmup_policy.py):
  * cross-domain only — same-domain pairs teach filters nothing and look
    like one person talking to themselves, so they never happen;
  * gradual ramp — 2/day for a new inbox, climbing to a 40/day ceiling
    over ~2 weeks, always inside the sender's own daily_cap;
  * bounce pause — a sender at >=5% bounces (with real history) is paused
    instead of being warmed harder;
  * health is the multi-signal score from health_engine, not "+1 per send".

The background engine (app/warmup_engine.py) adds spam rescue / mark
important / read / reply on top of the same policy. This module is the
simple synchronous batch behind POST /warmup/run.
"""
import random

from sqlalchemy.orm import Session

from .database import Sender
from . import gmail_send as sender_lib
from . import gmail_oauth as oauth
from . import health_engine
from . import security
from . import warmup_policy as policy

# Re-exported for backwards compatibility (old importers / dashboards).
WARMUP_START = policy.WARMUP_START
WARMUP_STEP = policy.WARMUP_STEP
WARMUP_MAX = policy.WARMUP_MAX
WARMED_HEALTH = 70      # health at which a mature sender counts as "warmed"
WARMED_MIN_DAY = 14     # ...and only after at least this many ramp days
MAX_BATCH = 50          # hard ceiling for one manual /warmup/run call

# Varied, ordinary-looking content. The old version sent the identical
# subject+body every time, which is a fingerprint filters learn fast.
# Subjects carry the same "WU" marker the pool engine uses so the rescue
# pass can recognise these messages in spam/inbox.
_SUBJECTS = [
    "WU · Quick catch up", "WU · Following up", "WU · Project update",
    "WU · Notes from today", "WU · Quick question", "WU · Checking in",
    "WU · Weekly sync", "WU · Next steps", "WU · Thanks for the update",
    "WU · Meeting recap",
]
_BODIES = [
    "<p>Hi,</p><p>Just following up on what we discussed. Everything looks "
    "good — let me know if you need anything else.</p><p>Best</p>",
    "<p>Hey,</p><p>Thanks for sending that over. I've reviewed it and it "
    "all makes sense. Talk soon.</p><p>Cheers</p>",
    "<p>Hello,</p><p>Quick update — things are moving nicely. I'll share "
    "more later this week.</p><p>Regards</p>",
    "<p>Hi,</p><p>Appreciate the quick turnaround. Let's touch base "
    "tomorrow to finalize.</p><p>Thanks</p>",
    "<p>Hey,</p><p>Good progress today. I've noted the changes and will "
    "update accordingly.</p><p>Best</p>",
]


def _day_of(sender: Sender) -> int:
    return policy.day_of(sender)


def _target_today(sender: Sender) -> int:
    return policy.effective_target(sender)


def _reset_daily(s: Sender):
    policy.reset_daily(s)


def _refresh_health(s: Sender) -> dict:
    """Recompute the real multi-signal health and store it on the row."""
    return health_engine.refresh_sender_health(s)


def warmup_status(db: Session) -> dict:
    senders = policy.dedupe_senders(db.query(Sender).all())
    rows = []
    for s in senders:
        _reset_daily(s)
        s.warmup_day = _day_of(s)
        h = _refresh_health(s)
        rows.append({
            "email": s.email,
            "domain": policy.domain_of(s.email),
            "warmup_on": bool(s.warmup),
            "day": s.warmup_day,
            "target_today": _target_today(s),
            "ramp_target": policy.ramp_target(s.warmup_day),
            "sent_today": s.warmup_sent_today or 0,
            "remaining_today": policy.remaining_today(s),
            "health": h["score"],
            "health_level": h["level"],
            "bounce_rate": h["bounce_rate"],
            "paused_reason": policy.pause_reason(s),
            "status": s.status,
        })
    db.commit()
    owned = len(senders)
    domains = {r["domain"] for r in rows if r["warmup_on"] and r["domain"]}
    can_warm = len(domains) >= 2
    if can_warm:
        note = ("Warmup sends only between your own connected inboxes, "
                "always across different domains.")
    elif owned >= 2:
        note = ("Warmup needs inboxes on at least two different domains — "
                "same-domain warmup is blocked for safety.")
    else:
        note = "Connect at least two inboxes to run warmup."
    return {"senders": rows, "connected_inboxes": owned,
            "domains": len(domains), "can_warm": can_warm, "note": note}


def _send_one(db: Session, frm: Sender, to: Sender) -> bool:
    subject = random.choice(_SUBJECTS)
    html = random.choice(_BODIES)
    try:
        if frm.method == "oauth":
            creds = oauth.creds_from_json(security.decrypt(frm.oauth_token))
            res = sender_lib.send_via_oauth(creds, frm.email, frm.name or "WarmWire",
                                            to.email, subject, html)
            frm.oauth_token = security.encrypt(oauth.creds_to_json(res["creds"]))
        else:
            app_pw = security.decrypt(frm.app_password)
            sender_lib.send_via_smtp(frm.email, frm.name or "WarmWire", app_pw,
                                     to.email, subject, html)
        return True
    except Exception:
        return False


def run_warmup(db: Session, max_sends: int = 10) -> dict:
    """Send up to `max_sends` warmup emails between owned inboxes.

    Pairing, ramp, daily caps and bounce pausing all come from
    warmup_policy, so this manual batch can never outrun the safety
    limits the background engine obeys.
    """
    max_sends = max(0, min(int(max_sends or 0), MAX_BATCH))
    senders = policy.dedupe_senders(
        [s for s in db.query(Sender).all() if s.warmup])
    domains = {policy.domain_of(s.email) for s in senders}
    domains.discard("")
    if len(senders) < 2:
        return {"sent": 0, "skipped": 0,
                "reason": "Need at least two connected inboxes with warmup on."}
    if len(domains) < 2:
        return {"sent": 0, "skipped": 0,
                "reason": "All warmup inboxes are on the same domain. "
                          "Warmup needs 2+ different domains for safety."}

    paused = []
    for s in senders:
        _reset_daily(s)
        s.warmup_day = _day_of(s)
        reason = policy.pause_reason(s)
        if reason:
            paused.append({"email": s.email, "reason": reason})
            # A dangerous bounce rate pauses the sender outright; a status
            # that already blocks sending is left exactly as it is.
            if s.status not in policy.NON_SENDING_STATUSES:
                s.status = "paused"
    db.commit()

    pairs = policy.plan_pairs(senders, max_sends)
    sent = skipped = 0
    failed_senders = set()
    for frm, to in pairs:
        if frm.id in failed_senders:
            skipped += 1
            continue
        if _send_one(db, frm, to):
            frm.warmup_sent_today = (frm.warmup_sent_today or 0) + 1
            frm.sent_today = (frm.sent_today or 0) + 1
            frm.total_sent = (frm.total_sent or 0) + 1
            _refresh_health(frm)
            sent += 1
        else:
            # One failure stops this sender for the batch (auth problems
            # don't fix themselves by retrying), others keep going.
            failed_senders.add(frm.id)
            skipped += 1
        db.commit()

    return {"sent": sent, "skipped": skipped, "inboxes": len(senders),
            "domains": len(domains), "paused": paused}
