"""Background work: delivering messages, sending unanswered edits again, checking authors, tidying up."""

from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import httpx
from sqlalchemy import delete, select

from ..accounts import instance_keys
from ..config import settings
from ..db import SessionLocal
from ..models import Delivery, Edit, Revision, SeenActivity, User, Wiki, utcnow
from . import CONTENT_TYPE, outbound
from .remote import FetchError, client, confirm_author, find_actor, heard_from, is_blocked
from .signatures import sign_request

log = logging.getLogger("fediwiki.worker")

GIVE_UP_AFTER = timedelta(days=7)
MAX_RETRY_WAIT = 12 * 3600
CONFIRM_TRIES = 7
KEEP_REFUSED = timedelta(days=60)


def _send(delivery_id: int) -> None:
    with SessionLocal() as db:
        d = db.get(Delivery, delivery_id)
        if d is None or d.status != "pending":
            return
        signer = find_actor(db, d.signer)
        error, permanent = None, False
        if is_blocked(db, d.inbox):
            error, permanent = "That server is blocked here.", True
        elif signer is None or not signer.private_key_pem:
            error, permanent = "Whoever sent this is gone.", True
        else:
            body = d.payload.encode()
            headers = sign_request("POST", d.inbox, f"{signer.ap_id}#main-key", signer.private_key_pem, body=body,
                                   extra_headers={"Content-Type": CONTENT_TYPE, "Accept": CONTENT_TYPE})
            db.rollback()                 # nothing held while we wait
            try:
                resp = client().post(d.inbox, content=body, headers=headers, follow_redirects=False)
                heard_from(d.inbox)
                if resp.status_code >= 300:
                    error = f"HTTP {resp.status_code}"
                    permanent = resp.status_code < 500 and resp.status_code not in (401, 408, 429)
            except FetchError as e:
                error, permanent = str(e), True
            except (httpx.HTTPError, httpx.InvalidURL) as e:
                error = str(e) or type(e).__name__
        d.attempts += 1
        d.last_error = error
        if error is None:
            d.status = "done"
        elif permanent or utcnow() - d.created_at > GIVE_UP_AFTER:
            d.status = "failed"
            _undeliverable(db, d)
            log.info("gave up on a delivery to %s: %s", d.inbox, error)
        else:
            wait = min(settings.retry_base * 2 ** (d.attempts - 1), MAX_RETRY_WAIT)
            d.next_attempt_at = utcnow() + timedelta(seconds=wait)
        db.commit()


def _undeliverable(db, d: Delivery) -> None:
    """An edit that couldn't be delivered: its author should know."""
    activity = json.loads(d.payload)
    if activity.get("type") == "Offer":
        edit = db.scalar(select(Edit).where(Edit.offer_id == activity["id"], Edit.status == "sending"))
        if edit is not None:
            edit.status, edit.note = "unanswered", f"The subwiki's server didn't take the edit ({d.last_error})."


_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="fediwiki-deliver")


def _send_in_order(ids: list[int]) -> None:
    for i in ids:
        try:
            _send(i)
        except Exception:
            log.exception("delivery %s failed", i)


def deliver_due(limit: int = 200) -> int:
    """Try every delivery that's due once, those for one inbox in order."""
    with SessionLocal() as db:
        due = db.execute(select(Delivery.id, Delivery.inbox).where(
            Delivery.status == "pending", Delivery.next_attempt_at <= utcnow()).order_by(Delivery.id).limit(limit)).all()
    by_inbox: dict[str, list[int]] = {}
    for i, inbox in due:
        by_inbox.setdefault(inbox, []).append(i)
    list(_pool.map(_send_in_order, by_inbox.values()))
    return len(due)


def resend_unanswered() -> None:
    """An edit that was delivered but never answered may have been lost, or its answer was."""
    with SessionLocal() as db:
        for edit in db.scalars(select(Edit).where(Edit.status == "sending", Edit.sent_at.is_not(None))):
            waited = (utcnow() - edit.sent_at).total_seconds()
            if utcnow() - edit.published_at > GIVE_UP_AFTER:
                edit.status, edit.note = "unanswered", "The subwiki's server hasn't answered for a week."
            elif waited > min(settings.resend_after * 2 ** (edit.sends - 1), 24 * 3600):
                queued = db.scalar(select(Delivery.id).where(Delivery.status == "pending",
                                                             Delivery.inbox == edit.wiki.inbox,
                                                             Delivery.payload.contains(edit.offer_id)).limit(1))
                if queued is None:                    # if it's still being delivered, leave it
                    outbound.send_offer(db, edit)
        db.commit()


def confirm_authors(limit: int = 20) -> None:
    with SessionLocal() as db:
        now = utcnow()
        ids = db.scalars(select(Revision.id).where(
            Revision.confirmed.is_(None), (Revision.confirm_at.is_(None)) | (Revision.confirm_at <= now))
            .order_by(Revision.id.desc()).limit(limit)).all()
        for i in ids:
            revision = db.get(Revision, i)
            try:
                revision.confirmed = confirm_author(db, revision)
            except FetchError:
                # Their server may be down, or may not have heard yet that the edit was accepted.
                revision.confirm_tries += 1
                revision.confirm_at = utcnow() + timedelta(seconds=5 * 6 ** revision.confirm_tries)
                if revision.confirm_tries >= CONFIRM_TRIES:
                    revision.confirmed = False
            db.commit()


def tidy() -> None:
    with SessionLocal() as db:
        now = utcnow()
        db.execute(delete(Delivery).where(Delivery.status != "pending", Delivery.created_at < now - timedelta(days=14)))
        db.execute(delete(SeenActivity).where(SeenActivity.created_at < now - timedelta(days=60)))
        away = select(User.id).where(User.local.is_(False))
        here = select(Wiki.id).where(Wiki.local)
        db.execute(delete(Edit).where(Edit.author_id.in_(away), Edit.wiki_id.in_(here), Edit.updated_at < now - KEEP_REFUSED,
                                      Edit.status.in_(("refused", "withdrawn"))))
        db.commit()


class Worker:
    def __init__(self) -> None:
        self._stop, self._wake = threading.Event(), threading.Event()
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        self._stop.clear()
        with SessionLocal() as db:
            instance_keys(db)
        self._threads = [threading.Thread(target=self._deliver, name="fediwiki-delivery", daemon=True),
                         threading.Thread(target=self._jobs, name="fediwiki-jobs", daemon=True)]
        for t in self._threads:
            t.start()

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        for t in self._threads:
            t.join(timeout=5)

    def _deliver(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                if deliver_due():
                    continue
            except Exception:
                log.exception("delivery stopped for a moment")
            self._wake.wait(1.0)

    def _jobs(self) -> None:
        tidied = 0.0
        while not self._stop.wait(2.0):
            jobs = [resend_unanswered, confirm_authors]
            if time.monotonic() - tidied > 6 * 3600 or not tidied:
                jobs.append(tidy)
                tidied = time.monotonic()
            for job in jobs:
                try:
                    job()
                except Exception:
                    log.exception("%s failed", job.__name__)


worker = Worker()
