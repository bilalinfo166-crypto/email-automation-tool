"""CRM tables: domains, extracted business contacts, suppression list,
campaigns (with structural compliance fields), send queue, and event log."""
from datetime import datetime
from sqlalchemy import String, Integer, Boolean, DateTime, Text, ForeignKey, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from .database import Base


class Domain(Base):
    __tablename__ = "domains"
    __table_args__ = (UniqueConstraint("mode", "domain", name="uq_domain_mode_domain"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    domain: Mapped[str] = mapped_column(String, index=True)
    status: Mapped[str] = mapped_column(String, default="pending")  # pending/scraped/failed
    mode: Mapped[str] = mapped_column(String, default="vendor", index=True)  # vendor / client
    contacts_found: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Contact(Base):
    __tablename__ = "contacts"
    __table_args__ = (UniqueConstraint("mode", "email", name="uq_contact_mode_email"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String, index=True)
    domain: Mapped[str] = mapped_column(String, index=True)
    mode: Mapped[str] = mapped_column(String, default="vendor", index=True)  # vendor / client
    source_url: Mapped[str] = mapped_column(String, default="")   # the public page it came from
    role_based: Mapped[bool] = mapped_column(Boolean, default=False)  # info@/contact@/sales@ ...
    mx_ok: Mapped[bool] = mapped_column(Boolean, default=False)   # domain has a mail server
    status: Mapped[str] = mapped_column(String, default="new")   # new/queued/sent
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Suppression(Base):
    __tablename__ = "suppression"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String, unique=True, index=True)
    reason: Mapped[str] = mapped_column(String, default="unsubscribe")  # unsubscribe/bounce/complaint/manual
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Campaign(Base):
    __tablename__ = "campaigns"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String)
    mode: Mapped[str] = mapped_column(String, default="vendor", index=True)  # vendor / client
    category: Mapped[str] = mapped_column(String, default="")   # for Gmail label / grouping
    # --- required for a lawful, identifiable email (CAN-SPAM style) ---
    subject: Mapped[str] = mapped_column(String, default="")
    from_name: Mapped[str] = mapped_column(String, default="")
    company: Mapped[str] = mapped_column(String, default="")
    postal_address: Mapped[str] = mapped_column(String, default="")
    reason_for_contact: Mapped[str] = mapped_column(Text, default="")
    unsubscribe_url: Mapped[str] = mapped_column(String, default="")   # optional external; app also injects a working one
    body_html: Mapped[str] = mapped_column(Text, default="")
    # --- gates ---
    lawful_basis_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String, default="draft")  # draft/pending_review/approved/sending/completed
    # --- pacing (rate limits) ---
    per_sender_daily_cap: Mapped[int] = mapped_column(Integer, default=100)
    min_delay_sec: Mapped[int] = mapped_column(Integer, default=25)
    max_delay_sec: Mapped[int] = mapped_column(Integer, default=60)
    # --- autopilot & scheduling ---
    emails_per_batch: Mapped[int] = mapped_column(Integer, default=10)
    delay_seconds: Mapped[int] = mapped_column(Integer, default=60)
    scheduled_time: Mapped[str] = mapped_column(String, default="")   # ISO datetime or empty
    sender_emails: Mapped[str] = mapped_column(Text, default="")      # comma-separated selected senders
    autopilot: Mapped[bool] = mapped_column(Boolean, default=False)   # keep sending daily until list done
    total_target: Mapped[int] = mapped_column(Integer, default=0)     # how many emails this campaign should send
    sent_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class QueueItem(Base):
    __tablename__ = "queue_items"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id"), index=True)
    contact_id: Mapped[int] = mapped_column(Integer, default=0)
    sender_id: Mapped[int] = mapped_column(Integer, default=0)
    email: Mapped[str] = mapped_column(String, default="")
    subject: Mapped[str] = mapped_column(String, default="")
    body_html: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String, default="queued")
    unsub_token: Mapped[str] = mapped_column(String, default="", index=True)
    error: Mapped[str] = mapped_column(String, default="")
    sent_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class EventLog(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    campaign_id: Mapped[int] = mapped_column(Integer, index=True, default=0)
    contact_id: Mapped[int] = mapped_column(Integer, default=0)
    sender_id: Mapped[int] = mapped_column(Integer, default=0)
    type: Mapped[str] = mapped_column(String, index=True)  # sent/opened/clicked/replied/failed/unsubscribed
    meta: Mapped[str] = mapped_column(String, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class CompanyProfile(Base):
    """One-time company profile. Its details auto-fill the footer of every email."""
    __tablename__ = "company_profile"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)  # single row (id=1)
    company_name: Mapped[str] = mapped_column(String, default="")
    website_url: Mapped[str] = mapped_column(String, default="")
    business_address: Mapped[str] = mapped_column(String, default="")
    sender_name: Mapped[str] = mapped_column(String, default="")
    reply_to_email: Mapped[str] = mapped_column(String, default="")
    completed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ScraperJob(Base):
    """One scraping job (a batch of domains). Scoped by mode so vendor/client never mix."""
    __tablename__ = "scraper_jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mode: Mapped[str] = mapped_column(String, default="vendor", index=True)  # vendor / client
    name: Mapped[str] = mapped_column(String, default="")
    source: Mapped[str] = mapped_column(String, default="manual")   # manual / sheet
    status: Mapped[str] = mapped_column(String, default="queued")   # queued/running/stopped/completed
    total: Mapped[int] = mapped_column(Integer, default=0)
    done: Mapped[int] = mapped_column(Integer, default=0)
    emails_found: Mapped[int] = mapped_column(Integer, default=0)
    max_per_domain: Mapped[int] = mapped_column(Integer, default=2)   # keep best N emails per site
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ScraperJobDomain(Base):
    __tablename__ = "scraper_job_domains"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("scraper_jobs.id"), index=True)
    domain: Mapped[str] = mapped_column(String, index=True)
    status: Mapped[str] = mapped_column(String, default="pending")  # pending/scraping/completed/failed/no_email/duplicate
    source_url: Mapped[str] = mapped_column(String, default="")
    error: Mapped[str] = mapped_column(String, default="")
    is_duplicate: Mapped[bool] = mapped_column(Boolean, default=False)
    vendor_signals: Mapped[str] = mapped_column(String, default="")  # JSON: guest_post, blog, sponsored etc.
    last_checked: Mapped[datetime] = mapped_column(DateTime, nullable=True)


class ScraperResult(Base):
    __tablename__ = "scraper_results"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("scraper_jobs.id"), index=True)
    domain: Mapped[str] = mapped_column(String, index=True)
    email: Mapped[str] = mapped_column(String, index=True)
    email_type: Mapped[str] = mapped_column(String, default="domain_email")  # domain_email / free_provider_email
    confidence: Mapped[str] = mapped_column(String, default="medium")        # high / medium / low
    source_url: Mapped[str] = mapped_column(String, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

class OutreachEntry(Base):
    """Campaign sheet — unique emails to send, with live status tracking."""
    __tablename__ = "outreach_entries"
    # One email can exist once PER mode (vendor/client/blog kept separate).
    # This is enforced by the database, so no code path — scraper import, CSV
    # import, campaign builder — can ever create a duplicate again.
    __table_args__ = (
        UniqueConstraint("mode", "email", name="uq_outreach_mode_email"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mode: Mapped[str] = mapped_column(String, default="vendor", index=True)
    campaign_id: Mapped[int] = mapped_column(Integer, default=0, index=True)  # 0=unassigned; reserved at campaign start
    category: Mapped[str] = mapped_column(String, default="")   # for Gmail label / grouping
    email: Mapped[str] = mapped_column(String, index=True)
    domain: Mapped[str] = mapped_column(String, default="")
    email_type: Mapped[str] = mapped_column(String, default="domain_email")
    confidence: Mapped[str] = mapped_column(String, default="medium")
    source_url: Mapped[str] = mapped_column(String, default="")
    # Status tracking
    status: Mapped[str] = mapped_column(String, default="pending")  # pending/sent/opened/replied/bounced/unsubscribed
    sent_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    opened_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    replied_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    sender_email: Mapped[str] = mapped_column(String, default="")  # which sender sent this
    subject: Mapped[str] = mapped_column(String, default="")
    unsub_token: Mapped[str] = mapped_column(String, default="", index=True)  # unique per-email unsubscribe token
    # Follow-up reminders (sent only if there's still no reply)
    followup_count: Mapped[int] = mapped_column(Integer, default=0)
    last_followup_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    # Gmail labelling: how we find the sent copy, and which label it should carry
    # Where we found this prospect (blog research): the site that linked to them
    # and the exact article — used to personalise the pitch.
    ref_site: Mapped[str] = mapped_column(String, default="")
    ref_article: Mapped[str] = mapped_column(String, default="")
    ref_title: Mapped[str] = mapped_column(String, default="")
    message_id: Mapped[str] = mapped_column(String, default="", index=True)
    # Threading: the first message of the conversation, and everything since.
    # Follow-ups quote these so they land under the original email.
    thread_root_id: Mapped[str] = mapped_column(String, default="")
    thread_refs: Mapped[str] = mapped_column(Text, default="")
    gmail_thread_id: Mapped[str] = mapped_column(String, default="")
    gmail_id: Mapped[str] = mapped_column(String, default="")   # Gmail's own id (OAuth sends)
    deal_stage: Mapped[str] = mapped_column(String, default="")   # "" | "dealing" | "done"
    label_state: Mapped[str] = mapped_column(String, default="")  # what is applied now
    label_target: Mapped[str] = mapped_column(String, default="")  # what it should be
    days_since_sent: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class BlogResearchJob(Base):
    """A blog research job — user adds sites, tool finds external links."""
    __tablename__ = "blog_research_jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String, default="")
    sites: Mapped[str] = mapped_column(Text, default="")        # comma/newline separated
    time_range: Mapped[str] = mapped_column(String, default="1m")
    max_articles: Mapped[int] = mapped_column(Integer, default=150)
    status: Mapped[str] = mapped_column(String, default="pending")  # pending/running/done/stopped
    total_sites: Mapped[int] = mapped_column(Integer, default=0)
    done_sites: Mapped[int] = mapped_column(Integer, default=0)
    articles_found: Mapped[int] = mapped_column(Integer, default=0)
    # Live progress: har candidate article jo check ho gaya (valid + purana +
    # fail sab), aur total candidates jo ab tak mile. UI bina refresh
    # "articles checked X / Y (Z%)" dikhata hai.
    articles_checked: Mapped[int] = mapped_column(Integer, default=0)
    articles_total: Mapped[int] = mapped_column(Integer, default=0)
    current_site: Mapped[str] = mapped_column(String, default="")
    links_found: Mapped[int] = mapped_column(Integer, default=0)
    emails_found: Mapped[int] = mapped_column(Integer, default=0)
    phase: Mapped[str] = mapped_column(String, default="")
    # Plain-English summary of why articles did / didn't yield links
    summary: Mapped[str] = mapped_column(String, default="")  # articles/links/emails
    autopilot: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class BlogResearchLink(Base):
    """One discovered external link — a potential client prospect."""
    __tablename__ = "blog_research_links"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(Integer, default=0)
    source_site: Mapped[str] = mapped_column(String, default="")     # blog we researched
    source_article: Mapped[str] = mapped_column(Text, default="")    # article the link was in
    target_domain: Mapped[str] = mapped_column(String, default="")   # the prospect's domain
    target_url: Mapped[str] = mapped_column(Text, default="")        # full link
    email: Mapped[str] = mapped_column(String, default="")           # scraped email (later)
    email_status: Mapped[str] = mapped_column(String, default="pending")  # pending/found/no_email
    published_date: Mapped[str] = mapped_column(String, default="")   # article publish date (YYYY-MM-DD)
    category: Mapped[str] = mapped_column(String, default="")         # site section the article came from
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Deal(Base):
    """A live negotiation with a site owner / vendor.

    One row per contact (not per site) — an owner with fifty sites is still one
    person to deal with, so all their domains sit on the same row.
    Populated automatically from their replies, then kept up to date as the
    conversation continues.
    """
    __tablename__ = "deals"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mode: Mapped[str] = mapped_column(String, default="vendor", index=True)

    # who
    vendor_email: Mapped[str] = mapped_column(String, index=True)   # their address
    our_email: Mapped[str] = mapped_column(String, default="")      # sender we used

    # what they own
    primary_site: Mapped[str] = mapped_column(String, default="")   # the site we contacted
    sites: Mapped[str] = mapped_column(Text, default="")            # every domain they offer
    sheet_url: Mapped[str] = mapped_column(String, default="")      # price list they shared

    # commercials
    currency: Mapped[str] = mapped_column(String, default="")        # USD / EUR / GBP ...
    guest_post_price: Mapped[str] = mapped_column(String, default="")
    link_insert_price: Mapped[str] = mapped_column(String, default="")
    dofollow_links: Mapped[str] = mapped_column(String, default="")
    nofollow_links: Mapped[str] = mapped_column(String, default="")
    tat: Mapped[str] = mapped_column(String, default="")             # turnaround time
    sample_url: Mapped[str] = mapped_column(String, default="")

    # state
    status: Mapped[str] = mapped_column(String, default="pending")   # pending/dealing/done
    deal_date: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    first_reply_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    last_reply_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AppSetting(Base):
    """Tiny key/value store for per-mode toggles that must survive restarts.
    Used for the follow-up On/Off switch per dashboard (vendor/client/blog)."""
    __tablename__ = "app_settings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String, unique=True, index=True)
    value: Mapped[str] = mapped_column(String, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class HealthSnapshot(Base):
    """One row per sender per day — the raw material for real trend charts.
    Written once a day (and on demand) so we can draw health/bounce/reply/auth
    over 7d / 30d / 90d from actual recorded history, not fabricated curves."""
    __tablename__ = "health_snapshots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    sender_email: Mapped[str] = mapped_column(String, index=True)
    day: Mapped[str] = mapped_column(String, index=True)   # YYYY-MM-DD
    health: Mapped[int] = mapped_column(Integer, default=0)
    bounce_rate: Mapped[float] = mapped_column(Integer, default=0)
    reply_rate: Mapped[float] = mapped_column(Integer, default=0)
    auth_score: Mapped[int] = mapped_column(Integer, default=0)
    total_sent: Mapped[int] = mapped_column(Integer, default=0)
    warmup_sent: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
