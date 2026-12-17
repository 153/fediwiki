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

from .. import directory, editing, messages, pages, pictures
from ..accounts import instance_keys
from ..config import settings
from ..db import SessionLocal
from ..models import (Alert, Comment, Delivery, Edit, Follow, Page, PasswordReset, PictureOffer, Revision, SeenActivity, User,
                      Watch, Wiki, utcnow)
from . import CONTENT_TYPE, outbound, remote
from .remote import FetchError, client, confirm_author, confirm_comment, find_actor, heard_from, is_blocked
from .signatures import sign_request

log = logging.getLogger("fediwiki.worker")

GIVE_UP_AFTER = timedelta(days=7)
MAX_RETRY_WAIT = 12 * 3600
CONFIRM_TRIES = 7
KEEP_REFUSED = timedelta(days=60)
WATCHED_REFRESH = timedelta(minutes=30)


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
        if d.message_id and error == "HTTP 400" and (other := outbound.other_form(d.payload)):
            d.payload, d.next_attempt_at = other, utcnow()
            db.commit()
            return _send(delivery_id)
        if error is None:
            d.status = "done"
            if d.message_id:
                messages.delivered(db, d.message_id, None)
                d.payload = "{}"                  # it was private, and isn't needed any more
        elif permanent or utcnow() - d.created_at > GIVE_UP_AFTER:
            d.status = "failed"
            _undeliverable(db, d)
            log.info("gave up on a delivery to %s: %s", d.inbox, error)
        else:
            wait = min(settings.retry_base * 2 ** (d.attempts - 1), MAX_RETRY_WAIT)
            d.next_attempt_at = utcnow() + timedelta(seconds=wait)
        db.commit()


def _undeliverable(db, d: Delivery) -> None:
    """An edit, comment or message that couldn't be delivered: its author should know."""
    if d.message_id:
        return messages.delivered(db, d.message_id, d.last_error)
    activity = json.loads(d.payload)
    if activity.get("type") == "Offer":
        edit = db.scalar(select(Edit).where(Edit.offer_id == activity["id"], Edit.status == "sending"))
        if edit is not None:
            edit.status, edit.note = "unanswered", f"The subwiki's server didn't take the edit ({d.last_error})."
        offer = db.scalar(select(PictureOffer).where(PictureOffer.offer_id == activity["id"], PictureOffer.status == "sending"))
        if offer is not None:
            pictures.give_up(offer, f"The subwiki's server didn't take the picture ({d.last_error}).")
    elif activity.get("type") == "Create":
        comment = db.scalar(select(Comment).where(Comment.activity_id == activity["id"], Comment.status == "sending"))
        if comment is not None:
            comment.status, comment.note = "unanswered", f"The subwiki's server didn't take the comment ({d.last_error})."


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
        for comment in db.scalars(select(Comment).where(Comment.status == "sending", Comment.sent_at.is_not(None))):
            waited = (utcnow() - comment.sent_at).total_seconds()
            if utcnow() - comment.published_at > GIVE_UP_AFTER:
                comment.status, comment.note = "unanswered", "The subwiki's server hasn't answered for a week."
            elif waited > min(settings.resend_after * 2 ** (comment.sends - 1), 24 * 3600):
                if db.scalar(select(Delivery.id).where(Delivery.status == "pending",
                                                       Delivery.inbox == comment.page.wiki.inbox,
                                                       Delivery.payload.contains(comment.ap_id)).limit(1)) is None:
                    outbound.send_comment(db, comment)
        for offer in db.scalars(select(PictureOffer).where(PictureOffer.status == "sending", PictureOffer.sent_at.is_not(None))):
            waited = (utcnow() - offer.sent_at).total_seconds()
            if utcnow() - offer.published_at > GIVE_UP_AFTER:
                pictures.give_up(offer, "The subwiki's server hasn't answered for a week.")
            elif waited > min(settings.resend_after * 2 ** (offer.sends - 1), 24 * 3600):
                if db.scalar(select(Delivery.id).where(Delivery.status == "pending", Delivery.inbox == offer.wiki.inbox,
                                                       Delivery.payload.contains(offer.offer_id)).limit(1)) is None:
                    outbound.send_picture(db, offer)
        db.commit()


def confirm_authors(limit: int = 20) -> None:
    with SessionLocal() as db:
        for kind, ask in ((Revision, confirm_author), (Comment, confirm_comment)):
            where = [kind.confirmed.is_(None), (kind.confirm_at.is_(None)) | (kind.confirm_at <= utcnow())]
            if kind is Comment:
                where.append(Comment.status == "shown")
            for i in db.scalars(select(kind.id).where(*where).order_by(kind.id.desc()).limit(limit)).all():
                row = db.get(kind, i)
                try:
                    row.confirmed = ask(db, row)
                except FetchError:
                    # Their server may be down, or may not have heard yet that it was accepted.
                    row.confirm_tries += 1
                    row.confirm_at = utcnow() + timedelta(seconds=5 * 6 ** row.confirm_tries)
                    if row.confirm_tries >= CONFIRM_TRIES:
                        row.confirmed = False
                db.commit()


def refresh_watched(limit: int = 20) -> None:
    """Pages people here watch in subwikis nobody here follows: their servers won't tell us about changes."""
    with SessionLocal() as db:
        followed = select(Follow.wiki_id).join(User, Follow.user_id == User.id).where(User.local, Follow.accepted)
        ids = db.scalars(select(Page.id).join(Wiki, Page.wiki_id == Wiki.id).where(
            Page.id.in_(select(Watch.page_id)), Wiki.local.is_(False), Wiki.deleted.is_(False), Page.deleted.is_(False),
            Wiki.id.not_in(followed), (Page.fetched_at.is_(None)) | (Page.fetched_at < utcnow() - WATCHED_REFRESH))
            .order_by(Page.fetched_at).limit(limit)).all()
        for i in ids:
            page = db.get(Page, i)
            try:
                remote.refresh(db, page)
                if page.wiki.comment_policy and not page.deleted:
                    remote.refresh_talk(db, page)
            except FetchError as e:
                db.rollback()
                log.info("couldn't look for changes to a watched page: %s", e)
                db.get(Page, i).fetched_at = utcnow()              # leave it until next time
                db.commit()


def index_waiting() -> None:
    with SessionLocal() as db:
        while pages.index_waiting(db):
            time.sleep(0.05)                          # let others write


def fill_copied_texts(limit: int = 10) -> None:
    """A fork starts with the original's history. The texts this server didn't have follow a few at a time."""
    with SessionLocal() as db:
        here = select(Page.id).join(Wiki, Page.wiki_id == Wiki.id).where(Wiki.local, Page.fork_of.is_not(None))
        ids = db.scalars(select(Revision.id).where(
            Revision.source.is_(None), Revision.hidden.is_(False), Revision.page_id.in_(here),
            Revision.confirm_tries < CONFIRM_TRIES, (Revision.confirm_at.is_(None)) | (Revision.confirm_at <= utcnow()))
            .order_by(Revision.page_id, Revision.number.desc()).limit(limit)).all()
        for i in ids:
            row = db.get(Revision, i)
            try:
                remote.fetch_copied_text(db, row)
            except FetchError as e:
                db.rollback()
                log.info("couldn't copy an old version for a fork: %s", e)
                row = db.get(Revision, i)
                row.confirm_tries += 1
                row.confirm_at = utcnow() + timedelta(seconds=30 * 6 ** row.confirm_tries)
                db.commit()


def refresh_directories() -> None:
    with SessionLocal() as db:
        for url in directory.due(db):
            directory.refresh(db, url)


def tidy() -> None:
    with SessionLocal() as db:
        now = utcnow()
        db.execute(delete(Delivery).where(Delivery.status != "pending", Delivery.created_at < now - timedelta(days=14)))
        db.execute(delete(SeenActivity).where(SeenActivity.created_at < now - timedelta(days=60)))
        away = select(User.id).where(User.local.is_(False))
        here = select(Wiki.id).where(Wiki.local)
        db.execute(delete(Edit).where(Edit.author_id.in_(away), Edit.wiki_id.in_(here), Edit.updated_at < now - KEEP_REFUSED,
                                      Edit.status.in_(("refused", "withdrawn"))))
        db.execute(delete(Comment).where(Comment.author_id.in_(away), Comment.updated_at < now - KEEP_REFUSED,
                                         Comment.status == "refused"))
        db.execute(delete(PictureOffer).where(PictureOffer.status.not_in(("sending", "fetching")),
                                              PictureOffer.updated_at < now - KEEP_REFUSED))
        db.execute(delete(Alert).where(Alert.seen, Alert.created_at < now - KEEP_REFUSED))
        db.execute(delete(PasswordReset).where(PasswordReset.created_at < now - timedelta(days=2)))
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
        tidied, looked, turn = 0.0, time.monotonic(), 0
        while not self._stop.wait(2.0):
            jobs = [resend_unanswered, confirm_authors, editing.unlock_expired, pictures.fetch_waiting, index_waiting]
            if turn % 5 == 0:
                jobs += [fill_copied_texts, refresh_directories]
            turn += 1
            if time.monotonic() - tidied > 6 * 3600 or not tidied:
                jobs.append(tidy)
                tidied = time.monotonic()
            if time.monotonic() - looked > 300:
                jobs.append(refresh_watched)
                looked = time.monotonic()
            for job in jobs:
                try:
                    job()
                except Exception:
                    log.exception("%s failed", job.__name__)


worker = Worker()
