"""Email Send Engine — Final Version.

Features:
- Round-robin senders (4 senders = 1→2→3→4→1→2...)
- Round-robin templates (50 templates rotate)
- Scheduled sending (set time, auto-start)
- Rate control (emails per batch, delay between batches)
- Unsubscribe footer on every email
- Live status updates
"""
import threading
import time
import uuid
from datetime import datetime, timedelta
from .database import SessionLocal, Sender
from .crm_models import OutreachEntry, EventLog, Campaign, Suppression
from sqlalchemy import func
from .gmail_send import send_via_smtp, send_via_oauth
from .email_templates import get_template, render_template
from .blog_templates import get_blog_template, render_blog_template
from . import security
from .config import settings

_send_threads = {}
_stop_flags = {}
# Which campaign is currently sending for each mode. Prevents two campaigns in
# the same mode from grabbing the same pending emails (which caused duplicates).
_sending_modes = {}


def _get_senders(db, mode):
    """Get all active senders for this mode, ordered by ID.
    Excludes senders that failed auth or are still verifying.
    Blog mode reuses CLIENT senders (blog research pitches clients)."""
    sender_mode = "client" if mode == "blog" else mode
    rows = db.query(Sender).filter(
        Sender.mode == sender_mode,
        Sender.status.notin_(["auth_failed", "verifying", "paused", "inactive", "disabled"])
    ).order_by(Sender.id).all()
    # Service data alag: blog sirf client senders use karega, dusri
    # service ka sender kabhi nahi (isolation leak tha, hata diya).
    return rows


def _build_variables(entry, sender, unsub_token=""):
    """Build template variables. Body uses clean name (Today), subject uses full domain (Today.com).
    unsub_token = unique token for this email's unsubscribe link."""
    email = entry.email
    domain = (entry.domain or email.split("@")[-1]).replace("www.", "").lower()

    # Full domain for subject line: "Today.com"
    site_full = domain
    # Split into name + tld, capitalize name part: today.com -> Today.com
    parts = domain.split(".")
    if len(parts) >= 2:
        name_part = parts[0].replace("-", " ").replace("_", " ")
        # Title-case the name, keep tld lowercase
        site_full = name_part.title().replace(" ", "") + "." + ".".join(parts[1:])

    # Clean company name for body: "Today" (no .com, no weird chars)
    raw = parts[0].replace("-", " ").replace("_", " ")
    company = raw.title()

    # Unsubscribe URL: token-based (works with /unsubscribe?t=TOKEN endpoint)
    # Unsubscribe URL: token-based, using the configured public base URL.
    # (127.0.0.1 for local testing; a public domain/ngrok URL for real sends.)
    base = settings.PUBLIC_URL
    unsub_url = f"{base}/unsubscribe?t={unsub_token}" if unsub_token else f"{base}/unsubscribe?t=none"

    # Blog research: the site + article where we spotted their link. These make
    # the pitch specific ("I saw your link on X in this piece") instead of generic.
    ref_site = (getattr(entry, "ref_site", "") or "").replace("www.", "")
    ref_article = getattr(entry, "ref_article", "") or ""
    ref_site_name = ref_site.split(".")[0].replace("-", " ").title() if ref_site else ""

    return {
        # company_name in body = clean name only ("Today")
        "company_name": company,
        "ref_site": ref_site,                 # techbullion.com
        "ref_site_name": ref_site_name,       # TechBullion
        "ref_article": ref_article,           # full URL of the article
        # website/site in subject = full domain ("Today.com")
        "website": site_full,
        "sender_name": (sender.name or sender.email.split("@")[0]).split()[0].title(),
        "your_company": "Uplyncio",
        "your_website": "uplyncio.com",
        "unsubscribe_url": unsub_url,
    }


def start_campaign_send(campaign_id: int, mode: str, emails_per_batch: int = 10,
                        delay_seconds: int = 30, scheduled_time: str = None,
                        sender_filter: str = None, total_target: int = 0,
                        autopilot: bool = False, min_delay: int = 0, max_delay: int = 0):
    """delay_seconds is the base gap. If min_delay/max_delay given, each email
    waits a RANDOM time in that range (more natural, no fixed pattern)."""
    import random
    # If explicit range not given, build a natural range around delay_seconds:
    # e.g. delay_seconds=30 -> random 15-40ish. Range is [delay*0.5, delay*1.35].
    if min_delay <= 0:
        min_delay = max(10, int(delay_seconds * 0.5))
    if max_delay <= 0:
        max_delay = int(delay_seconds * 1.35)
    if max_delay < min_delay:
        max_delay = min_delay + 10
    """Start sending. sender_filter = comma-separated emails (only use these senders)."""
    # Resume-safe: only refuse if a thread is ACTUALLY still alive. A stale entry
    # from a stopped/finished campaign is cleaned up so resume works.
    existing = _send_threads.get(campaign_id)
    if existing is not None:
        if existing.is_alive():
            return {"error": "Campaign already sending"}
        # Dead/finished thread left an entry — clear it so we can resume
        _send_threads.pop(campaign_id, None)
    _stop_flags.pop(campaign_id, None)  # clear any old stop flag before resuming

    # CRITICAL: only ONE campaign per mode may send at a time. Pending emails are
    # selected by MODE, so two campaigns running together would both grab the same
    # emails and send every message twice.
    other = _sending_modes.get(mode)
    if other and other != campaign_id:
        t_other = _send_threads.get(other)
        if t_other is not None and t_other.is_alive():
            return {"error": f"Campaign #{other} is already sending for '{mode}'. "
                             f"Stop it first."}
    _sending_modes[mode] = campaign_id
    _stop_flags[campaign_id] = {"stop": False}

    def _run():
        # Wait for scheduled time
        if scheduled_time:
            try:
                target = datetime.fromisoformat(str(scheduled_time).replace("Z","+00:00"))
                if target.tzinfo is not None:
                    from datetime import timezone as _tz
                    target = target.astimezone(_tz.utc).replace(tzinfo=None)
                    wait = (target - datetime.utcnow()).total_seconds()
                else:
                    wait = (target - datetime.now()).total_seconds()
                while wait > 0:
                    if _stop_flags.get(campaign_id, {}).get("stop"):
                        print(f"[SendEngine] Campaign #{campaign_id} scheduled wait mein stop ho gayi.")
                        return
                    time.sleep(min(5, wait))
                    wait -= 5
            except Exception as _se:
                # Ghalat schedule par foran send karna khatarnak hai — roko
                print(f"[SendEngine] Scheduled time ghalat hai ({scheduled_time}): {_se}")
                _db = SessionLocal()
                try:
                    _c = _db.get(Campaign, campaign_id)
                    if _c:
                        _c.status = "error: bad schedule"; _db.commit()
                finally:
                    _db.close()
                return

        db = SessionLocal()
        try:
            campaign = db.get(Campaign, campaign_id)
            if not campaign:
                return
            campaign.status = "sending"
            db.commit()

            senders = _get_senders(db, mode)
            # STRICT: if the user picked specific senders, use ONLY those.
            if sender_filter:
                allowed = [e.strip().lower() for e in sender_filter.split(",") if e.strip()]
                usable = [s for s in senders if s.email.lower() in allowed]
                missing = [a for a in allowed
                           if a not in [s.email.lower() for s in usable]]
                if missing:
                    print(f"[SendEngine] These chosen senders can't be used "
                          f"(not found / auth failed): {', '.join(missing)}")
                senders = usable
            # Drop senders that have NO usable credential — an app-password sender
            # with no password, or an OAuth sender with no token. Otherwise every
            # email handed to them fails and the campaign stalls early.
            ready = []
            dropped = []
            for s in senders:
                ok = False
                if s.method == "app_password":
                    ok = bool(s.app_password)
                elif s.method == "oauth":
                    ok = bool(s.oauth_token)
                if ok:
                    ready.append(s)
                else:
                    dropped.append(s.email)
            if dropped:
                print(f"[SendEngine] Skipping {len(dropped)} sender(s) with no "
                      f"credential: {', '.join(dropped)}")
            senders = ready
            # Roll over each sender's daily counter if we're on a new day, so
            # yesterday's count doesn't make a fresh sender look "full" today.
            from datetime import date as _date
            _today = _date.today()
            for s in senders:
                if getattr(s, "last_send_date", None) != _today:
                    s.sent_today = 0
                    s.last_send_date = _today
            db.commit()
            if not senders:
                campaign.status = "error: no senders"
                db.commit()
                print("[SendEngine] Campaign stopped — none of the chosen senders are usable.")
                return
            print(f"[SendEngine] Campaign #{campaign_id}: sending "
                  f"{total_target if total_target > 0 else 'all pending'} email(s) "
                  f"via {len(senders)} sender(s): "
                  f"{', '.join(s.email for s in senders)}")

            # Get pending entries.
            # When a target is set we deliberately fetch MORE than the target:
            # some rows turn out to be unsendable (bad address, unsubscribed,
            # already claimed) and must be replaced, otherwise asking for 100
            # would deliver fewer than 100. The loop stops the moment exactly
            # `total_target` emails have actually gone out.
            # RECOVERY: rows stuck in "sending" from a stopped/crashed run of
            # THIS campaign go back to pending (no live thread exists for it).
            db.query(OutreachEntry).filter(
                OutreachEntry.campaign_id == campaign_id,
                OutreachEntry.status == "sending",
            ).update({"status": "pending"}, synchronize_session=False)
            db.commit()

            # OWN LIST ONLY: atomically reserve unassigned entries for this
            # campaign, up to today's real sender capacity (caps are NEVER
            # raised). Other campaigns can never take reserved rows.
            capacity = sum(max(0, (s.daily_cap or 0) - (s.sent_today or 0))
                           for s in senders)
            already_sent = db.query(OutreachEntry).filter(
                OutreachEntry.campaign_id == campaign_id,
                OutreachEntry.status.in_(["sent", "opened", "replied"])).count()
            already_reserved = db.query(OutreachEntry).filter(
                OutreachEntry.campaign_id == campaign_id,
                OutreachEntry.status.in_(["pending", "queued"])).count()
            if total_target > 0:
                needed = max(0, total_target - already_sent - already_reserved)
                # Kuch reserved invalid/suppressed/duplicate nikal sakte hain;
                # replacement buffer rakho, target pura hote hi extra release.
                reserve_n = min(capacity + needed, needed * 2) if needed else 0
            else:
                reserve_n = max(0, capacity - already_reserved)
            if reserve_n > 0:
                unassigned = [r[0] for r in db.query(OutreachEntry.id).filter(
                    OutreachEntry.mode == mode,
                    OutreachEntry.campaign_id == 0,
                    OutreachEntry.status.in_(["pending", "queued"]),
                ).order_by(OutreachEntry.id).limit(reserve_n).all()]
                # reserve exactly today's capacity — never lock other
                # campaigns' future contacts
                for eid in unassigned:
                    db.query(OutreachEntry).filter(
                        OutreachEntry.id == eid,
                        OutreachEntry.campaign_id == 0,
                    ).update({"campaign_id": campaign_id},
                             synchronize_session=False)
                db.commit()

            q = db.query(OutreachEntry).filter(
                OutreachEntry.mode == mode,
                OutreachEntry.campaign_id == campaign_id,
                OutreachEntry.status.in_(["pending", "queued"])
            ).order_by(OutreachEntry.id)
            pending = q.all()

            # Suppression list loaded once; checked before every send.
            suppressed = {r[0].strip().lower() for r in
                          db.query(Suppression.email).all() if r[0]}

            sent_count = db.query(OutreachEntry).filter(
                OutreachEntry.campaign_id == campaign_id,
                OutreachEntry.status.in_(["sent", "opened", "replied"])).count()
            template_idx = 0
            stop_flag = _stop_flags.setdefault(campaign_id, {"stop": False})
            # Track when each sender last sent, so the gap applies PER SENDER.
            # Round-robin: sender1, sender2, sender3, sender4, then sender1 again —
            # and sender1's 2nd email waits delay_seconds after sender1's 1st (not
            # after sender4's). Different senders send back-to-back with no wait.
            last_sent_at = {}
            capped_senders = set()   # senders that hit Gmail's daily limit this run
            # EQUAL DISTRIBUTION: track how many THIS campaign has sent per sender,
            # so we always hand the next email to whoever is furthest behind. This
            # keeps the load even (no sender doing 100 while another does 20).
            camp_sent = {s.email: 0 for s in senders}

            for i, entry in enumerate(pending):
                # EXACT TARGET: stop the moment we've sent what was asked for.
                if total_target > 0 and sent_count >= total_target:
                    print(f"[SendEngine] Target reached — sent exactly "
                          f"{sent_count}/{total_target}.")
                    break

                # Check if manually stopped (fast in-memory flag, not DB)
                if stop_flag["stop"]:
                    print(f"[SendEngine] Campaign #{campaign_id} manually stopped.")
                    break

                # ATOMIC CLAIM — the single most important duplicate guard.
                # Flip this row pending/queued -> "sending" in ONE SQL statement.
                # If it updates 0 rows, someone else already took it, so skip.
                # This makes double-sends impossible even if two loops overlap.
                try:
                    claimed = db.query(OutreachEntry).filter(
                        OutreachEntry.id == entry.id,
                        OutreachEntry.status.in_(["pending", "queued"])
                    ).update({"status": "sending"}, synchronize_session=False)
                    db.commit()
                except Exception:
                    db.rollback()
                    claimed = 0
                if not claimed:
                    continue  # already claimed/sent by someone else — skip it

                # GLOBAL DUPLICATE GUARD — never email the same address twice,
                # even from a different sender, campaign, or run. The atomic
                # claim above stops two loops grabbing the same ROW, but the
                # same PERSON can sit on more than one row (e.g. imported twice
                # long ago, or the same address under two domains). Before we
                # actually send, check whether this address has ALREADY been
                # contacted anywhere. If so, don't send again — mark this row so
                # it leaves the queue and move on.
                addr = (entry.email or "").strip().lower()
                if addr not in suppressed:
                    # Campaign ke beech unsubscribe hua ho to bhi pakro
                    _sup = db.query(Suppression.id).filter(
                        func.lower(Suppression.email) == addr).first()
                    if _sup:
                        suppressed.add(addr)
                if addr in suppressed:
                    entry.status = "unsubscribed"
                    db.commit()
                    print(f"[SendEngine] Skipped {entry.email} — on suppression list.")
                    continue
                already_contacted = db.query(OutreachEntry.id).filter(
                    func.lower(OutreachEntry.email) == addr,
                    OutreachEntry.id != entry.id,
                    OutreachEntry.status.in_(["sent", "opened", "replied",
                                              "bounced", "unsubscribed"]),
                ).first()
                if already_contacted:
                    entry.status = "duplicate"      # already reached this person
                    entry.sender_email = entry.sender_email or ""
                    db.commit()
                    print(f"[SendEngine] Skipped {entry.email} — already contacted "
                          f"earlier (no duplicate send).")
                    continue

                # EQUAL DISTRIBUTION: pick the sender that has sent the FEWEST in
                # this campaign so far AND still has daily capacity. Ties break by
                # round-robin order. This spreads the emails evenly across all
                # selected senders instead of overloading a few.
                sender = None
                # Beech mein pause/auth-fail/cap change ho to foran asar ho
                for _s in list(senders):
                    try:
                        db.refresh(_s)
                    except Exception:
                        pass
                senders = [s for s in senders if s.status not in
                           ("paused", "auth_failed", "verifying", "inactive", "disabled")]
                avail = [s for s in senders
                         if (s.sent_today or 0) < (s.daily_cap or 0)]  # cap 0 = bilkul send nahi
                if avail:
                    now = time.time()
                    # Prefer senders that are READY right now (their personal gap
                    # has already elapsed) so we never block the whole campaign
                    # waiting on one sender while others sit idle. Among ready
                    # senders, pick the one that has sent the fewest this campaign.
                    def _ready(s):
                        prev = last_sent_at.get(s.email)
                        return prev is None or (now - prev) >= min_delay
                    ready_now = [s for s in avail if _ready(s)]
                    pool = ready_now if ready_now else avail
                    pool.sort(key=lambda s: camp_sent.get(s.email, 0))
                    sender = pool[0]
                # All senders hit their daily cap — caps are NEVER raised.
                # Requeue this entry and pause until tomorrow.
                if sender is None:
                    entry.status = "pending"
                    campaign.status = "paused: daily limit"
                    db.commit()
                    print("[SendEngine] All senders at daily cap — campaign "
                          "paused, caps unchanged. Resume tomorrow.")
                    break

                # PER-SENDER gap: if THIS sender sent recently, wait out the remainder
                # of its personal gap. Gap is RANDOM in [min_delay, max_delay] each time
                # so there's no fixed pattern (looks natural to Gmail). Other senders
                # are unaffected and send in parallel.
                prev = last_sent_at.get(sender.email)
                if prev is not None:
                    this_gap = random.randint(min_delay, max_delay)
                    # Safety for NEW inboxes: a sender still early in warmup gets a
                    # bigger gap even in fast mode, so a fresh account isn't pushed
                    # hard enough to get flagged/banned.
                    wday = getattr(sender, "warmup_day", 0) or 0
                    if getattr(sender, "warmup", False) and wday < 7:
                        this_gap = max(this_gap, 25)
                    elapsed = time.time() - prev
                    remaining = this_gap - elapsed
                    if remaining > 0:
                        print(f"[SendEngine] {sender.email} waiting {remaining:.0f}s (random {this_gap}s gap)...")
                        waited = 0
                        while waited < remaining and not stop_flag["stop"]:
                            time.sleep(min(1, remaining - waited))
                            waited += 1
                        if stop_flag["stop"]:
                            entry.status = "pending"
                            db.commit()
                            break

                # Generate unique unsubscribe token for this email
                token = uuid.uuid4().hex
                entry.unsub_token = token

                # Round-robin template (each mode has its own set)
                try:
                  if mode == "vendor":
                      from .vendor_templates import get_vendor_template, render_vendor_template
                      template = get_vendor_template(template_idx)
                      variables = _build_variables(entry, sender, unsub_token=token)
                      rendered = render_vendor_template(template, variables)
                  elif mode == "blog" and (entry.ref_article or ""):
                      # Blog research prospects get templates that name the exact
                      # site and article where we found their link.
                      template = get_blog_template(template_idx)
                      variables = _build_variables(entry, sender, unsub_token=token)
                      rendered = render_blog_template(template, variables)
                  else:
                      # No article on record (older prospect) — use the generic
                      # pitch rather than sending a mail with blanks in it.
                      template = get_template(template_idx)
                      variables = _build_variables(entry, sender, unsub_token=token)
                      rendered = render_template(template, variables)
                except Exception as _te:
                    entry.status = "failed"
                    db.commit()
                    print(f"[SendEngine] Template fail {entry.email}: {_te} — agli entry par ja rahe hain.")
                    continue
                template_idx += 1

                # OPEN TRACKING: inject an invisible 1x1 pixel at the end of the
                # email body. When the recipient opens the email, their client
                # loads this image, which hits /track/open?t=TOKEN and marks the
                # email as "opened". Uses the same token as unsubscribe.
                tracking_pixel = (
                    f'<img src="{settings.PUBLIC_URL}/track/open?t={token}" '
                    f'width="1" height="1" alt="" '
                    f'style="display:none;width:1px;height:1px" />'
                )
                rendered["body_html"] = rendered["body_html"] + tracking_pixel

                # VERIFY email before sending (MX check) — reduces bounces.
                # Only skip if the address is CLEARLY invalid (bad syntax/no MX).
                # On any network/timeout error we proceed with the send so a flaky
                # DNS lookup never stops the campaign.
                try:
                    from .email_verify import quick_verify
                    is_valid, reason = quick_verify(entry.email)
                    if not is_valid and reason in ("invalid_syntax", "no_mx_record"):
                        # Not a real bounce — we never sent it. Mark 'invalid' so
                        # it leaves the queue without inflating the bounce rate
                        # (which would hurt the sender's apparent reputation).
                        entry.status = "invalid"
                        db.commit()
                        print(f"[SendEngine] Skipped invalid: {entry.email} ({reason})")
                        continue
                except Exception:
                    pass  # verification failed — proceed with send anyway

                # Send email — supports BOTH OAuth and app-password senders.
                try:
                    sent_ok = False
                    if sender.method == "app_password":
                        app_pw = security.decrypt(sender.app_password) if sender.app_password else ""
                        if app_pw:
                            res = send_via_smtp(
                                sender_email=sender.email,
                                sender_name=sender.name or "",
                                app_password=app_pw,
                                to=entry.email,
                                subject=rendered["subject"],
                                body_html=rendered["body_html"],
                            )
                            entry.message_id = res.get("message_id", "")
                            if not entry.thread_root_id:
                                entry.thread_root_id = entry.message_id
                                entry.thread_refs = entry.message_id
                            sent_ok = True
                    elif sender.method == "oauth":
                        import json
                        creds_json = security.decrypt(sender.oauth_token) if sender.oauth_token else ""
                        if creds_json:
                            creds_dict = json.loads(creds_json)
                            result = send_via_oauth(
                                creds_dict=creds_dict,
                                sender_email=sender.email,
                                sender_name=sender.name or "",
                                to=entry.email,
                                subject=rendered["subject"],
                                body_html=rendered["body_html"],
                            )
                            # OAuth may refresh the token — save the updated one
                            if result.get("creds"):
                                sender.oauth_token = security.encrypt(json.dumps(result["creds"]))
                            entry.message_id = result.get("message_id", "")
                            entry.gmail_id = result.get("gmail_id", "")
                            if not entry.thread_root_id:
                                entry.thread_root_id = entry.message_id
                                entry.thread_refs = entry.message_id
                            if result.get("thread_id"):
                                entry.gmail_thread_id = result["thread_id"]
                            sent_ok = True

                    if sent_ok:
                        # Tell the label worker what this message should be tagged as
                        entry.label_target = f"{entry.mode}:0"
                        entry.status = "sent"
                        entry.sent_at = datetime.utcnow()
                        entry.sender_email = sender.email
                        entry.subject = rendered["subject"]
                        sender.sent_today = (sender.sent_today or 0) + 1
                        sender.total_sent = (sender.total_sent or 0) + 1
                        camp_sent[sender.email] = camp_sent.get(sender.email, 0) + 1
                        db.add(EventLog(campaign_id=campaign_id, sender_id=sender.id,
                                       type="sent", contact_id=0))
                        db.commit()
                        sent_count += 1
                        last_sent_at[sender.email] = time.time()
                        try:
                            from . import gmail_labels
                            gmail_labels.kick()   # label it almost immediately
                        except Exception:
                            pass
                        print(f"[SendEngine] Sent #{sent_count}: {entry.email} via {sender.email}")
                    else:
                        entry.status = "failed"
                        db.commit()
                        print(f"[SendEngine] FAILED (no valid creds): {entry.email} via {sender.email}")

                except Exception as e:
                    emsg = str(e).lower()
                    # Gmail "5.4.5 Daily user sending limit exceeded" — the email
                    # is fine, the SENDER is just out of quota for today. Don't
                    # burn the email as bounced: put it back to pending and drop
                    # this sender for the rest of the run.
                    if "5.4.5" in emsg or "daily user sending limit" in emsg \
                            or "sending limit exceeded" in emsg:
                        entry.status = "pending"
                        entry.sender_email = ""
                        db.commit()
                        capped_senders.add(sender.email)
                        senders = [s for s in senders if s.email not in capped_senders]
                        print(f"[SendEngine] {sender.email} hit Gmail's daily limit "
                              f"— skipping it for today ({len(senders)} sender(s) left).")
                        if not senders:
                            campaign.status = "paused: daily limit"
                            db.commit()
                            print("[SendEngine] All senders hit their daily Gmail "
                                  "limit. Campaign paused — resume tomorrow when "
                                  "the limits reset.")
                            break
                        continue
                    # Bad app-password: this SENDER can't log in. Don't burn the
                    # email — requeue it and drop the sender for this run, and say
                    # clearly WHICH sender needs its app-password fixed.
                    if "5.7.8" in emsg or "badcredentials" in emsg \
                            or "username and password not accepted" in emsg:
                        entry.status = "pending"
                        entry.sender_email = ""
                        db.commit()
                        capped_senders.add(sender.email)
                        senders = [s for s in senders if s.email not in capped_senders]
                        print(f"[SendEngine] ⚠ BAD APP-PASSWORD: {sender.email} "
                              f"— Gmail rejected its login. Fix this sender's "
                              f"app-password. Skipping it ({len(senders)} left).")
                        if not senders:
                            campaign.status = "error: bad credentials"
                            db.commit()
                            print("[SendEngine] All chosen senders have bad "
                                  "app-passwords. Campaign stopped — fix them "
                                  "in the Senders tab.")
                            break
                        continue
                    # Transient masla (timeout/connection/4xx) par email
                    # zaya nahi — pending wapas, watchdog dobara try karega
                    # dusre sender se. 3 retry ke baad hi failed.
                    transient = any(k in emsg for k in
                        ["timeout", "timed out", "connection", "temporar",
                         "try again", "4.2.", "4.4.", "4.5.", "eof", "reset"])
                    if transient:
                        tries = db.query(EventLog).filter(
                            EventLog.campaign_id == campaign_id,
                            EventLog.type == "send_retry",
                            EventLog.meta == entry.email).count()
                        db.add(EventLog(campaign_id=campaign_id,
                                        sender_id=sender.id, type="send_retry",
                                        contact_id=0, meta=entry.email))
                        if tries >= 2:
                            entry.status = "failed"
                            print(f"[SendEngine] {entry.email} 3 retry ke baad failed.")
                        else:
                            entry.status = "pending"
                            entry.sender_email = ""
                            print(f"[SendEngine] {entry.email} transient fail "
                                  f"({e}) — retry hoga dusre sender se.")
                        db.commit()
                        continue
                    entry.status = "bounced"
                    db.add(EventLog(campaign_id=campaign_id, sender_id=sender.id,
                                   type="failed", contact_id=0))
                    db.commit()
                    print(f"[SendEngine] Failed: {entry.email} via {sender.email} — {e}")

                # (Gap is handled per-sender at the top of the loop — no global wait here,
                # so different senders send back-to-back while each sender paces itself.)

            # Campaign complete — lekin pending baqi ho (transient retry /
            # naye entries) to completed NAHI, watchdog khud resume karega.
            # campaign khatam/target pura: bache hue reserved release
            if stop_flag["stop"] or (total_target > 0 and sent_count >= total_target):
                db.query(OutreachEntry).filter(
                    OutreachEntry.campaign_id == campaign_id,
                    OutreachEntry.status.in_(["pending", "queued"]),
                ).update({"campaign_id": 0}, synchronize_session=False)
                db.commit()
            remaining = db.query(OutreachEntry).filter(
                OutreachEntry.campaign_id == campaign_id,
                OutreachEntry.status.in_(["pending", "queued"])).count()
            if stop_flag["stop"]:
                campaign.status = "stopped"
                db.commit()
                print(f"[SendEngine] Campaign #{campaign_id} stopped by user, "
                      f"{remaining} pending mehfooz hain.")
            elif remaining > 0 and not (total_target > 0 and sent_count >= total_target):
                campaign.status = "sending"
                db.commit()
                print(f"[SendEngine] Campaign #{campaign_id}: {remaining} pending "
                      f"baqi — watchdog resume karega, campaign ruki nahi.")
            elif total_target > 0 and sent_count < total_target:
                left = db.query(OutreachEntry).filter(
                    OutreachEntry.mode == mode,
                    OutreachEntry.campaign_id == 0,
                    OutreachEntry.status.in_(["pending", "queued"])).count()
                # Replacement contacts baqi hain to campaign zinda rakho;
                # watchdog capacity milte hi resume karke top-up karega.
                campaign.status = "sending" if left > 0 else "completed"
                db.commit()
                print(f"[SendEngine] Campaign #{campaign_id} finished with "
                      f"{sent_count}/{total_target} sent — ran out of valid "
                      f"contacts ({left} left in the list, but they were "
                      f"unsendable: bad address, unsubscribed or already sent).")
            else:
                campaign.status = "completed"
                db.commit()
                print(f"[SendEngine] Campaign #{campaign_id} done. "
                      f"Sent {sent_count} email(s)"
                      + (f" — exactly the {total_target} requested."
                         if total_target > 0 else "."))

        except Exception as e:
            print(f"[SendEngine] Error: {e}")
            try:
                campaign = db.get(Campaign, campaign_id)
                if campaign:
                    campaign.status = "error"
                    db.commit()
            except:
                pass
        finally:
            db.close()
            _send_threads.pop(campaign_id, None)
            _stop_flags.pop(campaign_id, None)
            # Release this mode so another campaign may send later
            if _sending_modes.get(mode) == campaign_id:
                _sending_modes.pop(mode, None)

    t = threading.Thread(target=_run, daemon=True)
    _send_threads[campaign_id] = t
    t.start()
    return {"status": "sending", "campaign_id": campaign_id,
            "scheduled": scheduled_time or "now"}


def stop_campaign(campaign_id: int):
    # Set in-memory flag so the running thread stops immediately
    if campaign_id in _stop_flags:
        _stop_flags[campaign_id]["stop"] = True
    db = SessionLocal()
    try:
        campaign = db.get(Campaign, campaign_id)
        if not campaign:
            return {"error": "Campaign not found"}
        campaign.status = "stopped"
        db.commit()
        # reserved pending rows release karo taake dusri campaign le sakay
        db.query(OutreachEntry).filter(
            OutreachEntry.campaign_id == campaign_id,
            OutreachEntry.status.in_(["pending", "queued"]),
        ).update({"campaign_id": 0}, synchronize_session=False)
        db.commit()
        # rows claimed by the stopping run go back to pending
        db.query(OutreachEntry).filter(
            OutreachEntry.campaign_id == campaign_id,
            OutreachEntry.status == "sending",
        ).update({"status": "pending"}, synchronize_session=False)
        db.commit()
    finally:
        db.close()
    return {"status": "stopped"}


# ---------------- Campaign watchdog — campaign beech mein rukti nahi ----------------
_watchdog_started = False
_watchdog_last_try = {}


def _watchdog_once():
    """Ek check: jo campaign sending/paused/error mein atki hai aur uska
    thread zinda nahi, use khud resume karo. Server crash/restart, sender
    fail, daily limit — har surat mein campaign wapas chalti hai."""
    db = SessionLocal()
    try:
        camps = db.query(Campaign).filter(
            Campaign.status.in_(["sending", "paused: daily limit", "error",
                                 "scheduled", "error: no senders",
                                 "error: bad credentials"])
        ).all()
        for camp in camps:
            t = _send_threads.get(camp.id)
            if t is not None and t.is_alive():
                continue
            # error wali ko har 5 minute se zyada tang na karo
            now = time.time()
            if camp.status.startswith("error") and now - _watchdog_last_try.get(camp.id, 0) < 300:
                continue
            sent_done = db.query(OutreachEntry).filter(
                OutreachEntry.campaign_id == camp.id,
                OutreachEntry.status.in_(["sent", "opened", "replied"])).count()
            if (camp.total_target or 0) > 0 and sent_done >= camp.total_target:
                db.query(OutreachEntry).filter(
                    OutreachEntry.campaign_id == camp.id,
                    OutreachEntry.status.in_(["pending", "queued"]),
                ).update({"campaign_id": 0}, synchronize_session=False)
                camp.status = "completed"; db.commit(); continue
            pending = db.query(OutreachEntry).filter(
                OutreachEntry.mode == camp.mode,
                OutreachEntry.campaign_id.in_([camp.id, 0]),
                OutreachEntry.status.in_(["pending", "queued"])).count()
            if pending == 0:
                if camp.status in ("sending", "scheduled"):
                    camp.status = "completed"
                    db.commit()
                continue
            senders = _get_senders(db, camp.mode)
            if camp.sender_emails:
                allowed = {e.strip().lower() for e in camp.sender_emails.split(",") if e.strip()}
                senders = [x for x in senders if x.email.lower() in allowed]
            from datetime import date as _d
            capacity = 0
            for s in senders:
                sent = 0 if getattr(s, "last_send_date", None) != _d.today() else (s.sent_today or 0)
                capacity += max(0, (s.daily_cap or 0) - sent)
            if capacity <= 0:
                continue  # aaj ki limit full, kal khud resume hogi
            _watchdog_last_try[camp.id] = now
            print(f"[Watchdog] Campaign #{camp.id} ({camp.status}) resume ho rahi hai, "
                  f"{pending} pending, capacity {capacity}.")
            start_campaign_send(
                campaign_id=camp.id, mode=camp.mode,
                emails_per_batch=camp.emails_per_batch or 10,
                delay_seconds=camp.delay_seconds or 30,
                min_delay=camp.min_delay_sec or 0,
                max_delay=camp.max_delay_sec or 0,
                sender_filter=camp.sender_emails or "",
                scheduled_time=(camp.scheduled_time or None) if camp.status == "scheduled" else None,
                total_target=camp.total_target or 0,
                autopilot=bool(camp.autopilot))
    except Exception as e:
        print(f"[Watchdog] check warning: {e}")
    finally:
        db.close()


def start_watchdog(interval_seconds=60):
    global _watchdog_started
    if _watchdog_started:
        return
    _watchdog_started = True

    def _loop():
        time.sleep(20)
        while True:
            _watchdog_once()
            time.sleep(interval_seconds)

    threading.Thread(target=_loop, daemon=True).start()
    print("[Watchdog] Campaign watchdog on hai — atki campaign khud resume hogi.")
