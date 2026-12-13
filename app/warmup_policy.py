"""Shared warmup safety policy — pure logic, no DB and no network.

Both warmup paths use this module so they can never drift apart:
  * app/warmup.py        (manual batch between the user's own inboxes)
  * app/warmup_engine.py (background cross-domain pool)

Rules enforced here:
  1. Cross-domain only. A sender never emails its own domain, and never
     emails itself under a different dashboard/mode row.
  2. Gradual ramp. A brand-new inbox starts at 2 warmup emails/day and
     climbs slowly to a hard ceiling of 40/day over about two weeks —
     the old 5/day +5/day reached the ceiling in a week, which is exactly
     the spike pattern spam filters punish.
  3. Safety limits. The ramp target is further capped by the sender's own
     daily_cap, halved when bounce rate or health looks shaky, and cut to
     zero (paused) when bounce rate is dangerous or the sender is in a
     non-sending status.
  4. Balanced pairing. Recipients are spread across domains and across
     inboxes, so one recipient domain/inbox never absorbs the whole cycle
     and the same pair never repeats inside one plan.

Everything here is a pure function of plain values / sender-like objects,
which is what makes it unit-testable without a database or Gmail.
"""
from __future__ import annotations

import random
from datetime import date

# --- Ramp -----------------------------------------------------------------
# Index = warmup day (0-based). After the table ends the ceiling holds.
RAMP_SCHEDULE = [2, 3, 4, 5, 7, 9, 11, 14, 17, 20, 24, 28, 32, 36, 40]
WARMUP_START = RAMP_SCHEDULE[0]
WARMUP_MAX = RAMP_SCHEDULE[-1]          # hard ceiling per inbox per day
# Kept for backwards compatibility with anything importing the old names.
WARMUP_STEP = 1

# --- Safety thresholds ------------------------------------------------------
BOUNCE_PAUSE_RATE = 0.05    # >=5% bounces (with enough history) -> pause
BOUNCE_SLOW_RATE = 0.02     # >=2% bounces -> half volume
BOUNCE_MIN_HISTORY = 20     # don't judge bounce rate on a handful of sends
HEALTH_SLOW_BELOW = 50      # health under this -> half volume
NON_SENDING_STATUSES = {"paused", "auth_failed", "verifying", "inactive",
                        "disabled", "bounced"}


def domain_of(email_addr) -> str:
    """Lowercased domain part of an address, '' when there isn't one."""
    addr = (email_addr or "").strip().lower()
    if "@" not in addr:
        return ""
    return addr.rsplit("@", 1)[-1].strip().rstrip(".")


def normalize_email(email_addr) -> str:
    return (email_addr or "").strip().lower()


def ramp_target(day) -> int:
    """Warmup emails/day allowed on warmup `day` (0-based), before caps."""
    try:
        d = int(day or 0)
    except (TypeError, ValueError):
        d = 0
    d = max(0, d)
    if d >= len(RAMP_SCHEDULE):
        return WARMUP_MAX
    return RAMP_SCHEDULE[d]


def day_of(sender, today=None) -> int:
    """Warmup day from the sender's creation date (never negative)."""
    today = today or date.today()
    created = getattr(sender, "created_at", None)
    base = created.date() if created else today
    # warmup_day is also stored on the row; trust whichever is further along
    # so copying a sender to another mode doesn't restart its ramp.
    stored = getattr(sender, "warmup_day", 0) or 0
    return max(0, (today - base).days, int(stored))


def bounce_rate(sender) -> float:
    total = getattr(sender, "total_sent", 0) or 0
    if total <= 0:
        return 0.0
    return min(1.0, (getattr(sender, "failed", 0) or 0) / total)


def pause_reason(sender):
    """Why this sender must not warm up right now, or None if it may.

    Bounce pausing needs a minimum history: 1 failure out of 2 sends is
    noise, 5 failures out of 50 is a reputation emergency.
    """
    status = (getattr(sender, "status", "") or "").strip().lower()
    if status in NON_SENDING_STATUSES:
        return f"status is '{status}'"
    total = getattr(sender, "total_sent", 0) or 0
    br = bounce_rate(sender)
    if total >= BOUNCE_MIN_HISTORY and br >= BOUNCE_PAUSE_RATE:
        return (f"bounce rate {br * 100:.1f}% over {total} sends "
                f"(pause threshold {BOUNCE_PAUSE_RATE * 100:.0f}%)")
    return None


def effective_target(sender, today=None) -> int:
    """Today's warmup allowance for one sender, after every safety cap.

    min(ramp, sender daily_cap, hard ceiling), halved on shaky signals,
    zero when paused. This is a *target for the whole day*; callers
    subtract what was already sent today.
    """
    if pause_reason(sender):
        return 0
    target = ramp_target(day_of(sender, today))
    daily_cap = getattr(sender, "daily_cap", 0) or 0
    if daily_cap > 0:
        target = min(target, int(daily_cap))
    target = min(target, WARMUP_MAX)

    total = getattr(sender, "total_sent", 0) or 0
    shaky = False
    if total >= BOUNCE_MIN_HISTORY and bounce_rate(sender) >= BOUNCE_SLOW_RATE:
        shaky = True
    health = getattr(sender, "health", None)
    # Only slow down on health once the inbox has some history; a new
    # inbox's low score just means "unproven", and the ramp already
    # keeps it slow.
    if health is not None and total >= BOUNCE_MIN_HISTORY \
            and health < HEALTH_SLOW_BELOW:
        shaky = True
    if shaky:
        target = max(1, target // 2)
    return target


def remaining_today(sender, today=None) -> int:
    """Warmup sends still allowed today.

    Warmup mail counts against the sender's overall daily_cap too: if
    outreach already used the cap, warmup does not pile on top of it.
    Callers must reset the daily counters first (see reset_daily).
    """
    target = effective_target(sender, today)
    already = getattr(sender, "warmup_sent_today", 0) or 0
    remaining = target - already
    daily_cap = getattr(sender, "daily_cap", 0) or 0
    if daily_cap > 0:
        sent_today = getattr(sender, "sent_today", 0) or 0
        remaining = min(remaining, int(daily_cap) - sent_today)
    return max(0, remaining)


def reset_daily(sender, today=None) -> bool:
    """Zero the per-day counters when the calendar day has rolled over."""
    today = today or date.today()
    if getattr(sender, "last_send_date", None) != today:
        sender.sent_today = 0
        sender.warmup_sent_today = 0
        sender.last_send_date = today
        return True
    return False


def dedupe_senders(senders):
    """One row per real inbox.

    The same Gmail can exist once per dashboard mode. For warmup it is
    still one inbox: counting it twice would double its volume and let
    it email itself. Keep the row with the most warmup already sent
    today (the conservative choice for caps).
    """
    by_email = {}
    for s in senders:
        key = normalize_email(getattr(s, "email", ""))
        if not key or "@" not in key:
            continue
        current = by_email.get(key)
        if current is None or (getattr(s, "warmup_sent_today", 0) or 0) > \
                (getattr(current, "warmup_sent_today", 0) or 0):
            by_email[key] = s
    return list(by_email.values())


def pick_targets(from_email, pool, count, rng=None):
    """Pick up to `count` recipients for one sender from `pool`.

    `pool` items may be email strings or objects with an .email.
    Guarantees: never the sender itself, never the sender's domain,
    never the same recipient twice, and recipients are interleaved
    across domains so one domain doesn't take the whole batch.
    """
    rng = rng or random
    from_addr = normalize_email(from_email)
    from_domain = domain_of(from_addr)
    if not from_domain or count <= 0:
        return []

    by_domain = {}
    seen = set()
    for item in pool:
        addr = normalize_email(item if isinstance(item, str)
                               else getattr(item, "email", ""))
        dom = domain_of(addr)
        if not dom or dom == from_domain or addr == from_addr \
                or addr in seen:
            continue
        seen.add(addr)
        by_domain.setdefault(dom, []).append(item)

    for items in by_domain.values():
        rng.shuffle(items)
    domains = list(by_domain)
    rng.shuffle(domains)

    picked = []
    while len(picked) < count:
        progressed = False
        for dom in domains:
            if by_domain[dom] and len(picked) < count:
                picked.append(by_domain[dom].pop())
                progressed = True
        if not progressed:
            break
    return picked


def plan_pairs(senders, max_sends, per_sender_limit=None, today=None,
               rng=None):
    """Plan one warmup cycle: list of (sender, recipient) pairs.

    Respects each sender's remaining_today (and an optional lower
    per-cycle limit), cross-domain pairing, no repeated pair, and
    recipient load-balancing (least-loaded recipient first). Senders
    are visited round-robin so max_sends is shared fairly instead of
    the first sender eating the whole batch.
    """
    rng = rng or random
    pool = dedupe_senders(senders)
    if max_sends <= 0 or len(pool) < 2:
        return []
    if len({domain_of(s.email) for s in pool}) < 2:
        return []

    allowance = {}
    for s in pool:
        left = remaining_today(s, today)
        if per_sender_limit is not None:
            # int for everyone, {email: limit} map, or callable(sender)
            if callable(per_sender_limit):
                limit = per_sender_limit(s)
            elif isinstance(per_sender_limit, dict):
                limit = per_sender_limit.get(normalize_email(s.email), left)
            else:
                limit = per_sender_limit
            left = min(left, int(limit))
        allowance[normalize_email(s.email)] = max(0, left)

    order = list(pool)
    rng.shuffle(order)
    received = {normalize_email(s.email): 0 for s in pool}
    used_pairs = set()
    pairs = []

    while len(pairs) < max_sends:
        progressed = False
        for frm in order:
            if len(pairs) >= max_sends:
                break
            frm_key = normalize_email(frm.email)
            if allowance.get(frm_key, 0) <= 0:
                continue
            candidates = [
                s for s in pool
                if domain_of(s.email) != domain_of(frm.email)
                and normalize_email(s.email) != frm_key
                and (frm_key, normalize_email(s.email)) not in used_pairs
            ]
            if not candidates:
                allowance[frm_key] = 0
                continue
            # Least-loaded recipient first; shuffle first so ties are fair.
            rng.shuffle(candidates)
            candidates.sort(key=lambda s: received[normalize_email(s.email)])
            to = candidates[0]
            to_key = normalize_email(to.email)
            used_pairs.add((frm_key, to_key))
            received[to_key] += 1
            allowance[frm_key] -= 1
            pairs.append((frm, to))
            progressed = True
        if not progressed:
            break
    return pairs
