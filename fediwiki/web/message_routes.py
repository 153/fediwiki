"""Private messages."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import accounts, messages, ratelimit, urls
from ..ap import remote
from ..db import get_db
from ..errors import ServiceError
from ..lang import say, tr
from ..models import Message, User
from .deps import flash, render, require_user, verify_csrf

router = APIRouter()
FORM = [Depends(verify_csrf)]


def go(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


def private(response):
    response.headers["Cache-Control"] = "no-store"
    return response


def _person(db: Session, handle: str) -> User:
    who = accounts.find_handle(db, handle)
    if who is None or who.is_bot and who.local:
        raise HTTPException(404, tr("Nobody by that name is known here."))
    if who.deleted:
        raise HTTPException(410, tr("This account has been deleted."))
    return who


def _list(request: Request, db: Session, user: User, status: int = 200, error: str = "", to: str = ""):
    return private(render(request, "messages.html", user, status=status, error=error, to=to,
                          conversations=messages.conversations(db, user)))


def _conversation(request: Request, db: Session, user: User, who: User, before: int = 0, status: int = 200,
                  error: str = "", text: str = ""):
    rows, earlier = messages.between(db, user, who, before)
    new = {m.id for m in rows if not m.seen}
    if new:
        messages.mark_seen(db, user, who)
    return private(render(request, "conversation.html", user, status=status, who=who, rows=rows, earlier=earlier, new=new,
                          before=before, error=error, text=text, blocked=messages.has_blocked(db, user, who)))


@router.get("/messages")
def message_list(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    return _list(request, db, user)


@router.post("/messages", dependencies=FORM)
def write_to(request: Request, to: str = Form(""), user: User = Depends(require_user), db: Session = Depends(get_db)):
    """Find someone by their address, on any server."""
    if not to.strip().strip("@"):
        return _list(request, db, user, 400, tr("Say who it's for."))
    if not ratelimit.fetches_member.allow((user.id,)):
        raise ServiceError(tr("You've looked up many things on other servers. Try again later."), 429)
    try:
        who = remote.find_person(db, to)
    except remote.FetchError as e:
        return _list(request, db, user, 404 if e.gone else 502, tr("{name} couldn't be found: {why}.", name=to.strip()[:200], why=say(str(e))), to)
    if who.id == user.id:
        return _list(request, db, user, 400, tr("That's you."), to)
    return go(f"/messages/{_person(db, who.handle).handle}")


@router.get("/messages/{message_id}/status")
def message_status(message_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    message = db.get(Message, message_id)
    if message is None or message.owner_id != user.id:
        raise HTTPException(404, tr("There's no such message."))
    return {"status": message.status}


@router.get("/message/{token}")
def message_by_address(token: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    """The address other software has for a message. It leads the two people in it to their conversation."""
    message = db.scalar(select(Message).where(Message.owner_id == user.id, Message.ap_id == f"{urls.base()}/message/{token}"))
    if message is None:
        raise HTTPException(404, tr("There's no such message."))
    return go(f"/messages/{message.other.handle}#latest")


@router.get("/messages/{handle}")
def conversation(request: Request, handle: str, before: int = 0, user: User = Depends(require_user),
                 db: Session = Depends(get_db)):
    who = _person(db, handle)
    return go("/messages") if who.id == user.id else _conversation(request, db, user, who, before)


@router.post("/messages/{handle}", dependencies=FORM)
def send(request: Request, handle: str, text: str = Form(""), user: User = Depends(require_user),
         db: Session = Depends(get_db)):
    who = _person(db, handle)
    try:
        if not who.local:
            who = remote.find_person(db, who.handle)           # where to send it may have changed
        messages.send(db, user, who, text)
    except remote.FetchError as e:
        return _conversation(request, db, user, who, status=502, error=tr("That didn't work: {why}.", why=say(str(e))), text=text)
    except ServiceError as e:
        return _conversation(request, db, user, who, status=e.status, error=e.message, text=text)
    return go(f"/messages/{who.handle}#latest")


@router.post("/messages/{handle}/block", dependencies=FORM)
def block(request: Request, handle: str, undo: str = Form(""), back: str = Form(""), user: User = Depends(require_user),
          db: Session = Depends(get_db)):
    who = _person(db, handle)
    messages.set_blocked(db, user, who, not undo)
    flash(request, tr("{name} can send you messages again, if your settings let them.", name=who.label) if undo
          else tr("{name} can't send you messages any more. They aren't told.", name=who.label))
    return go("/settings#messages" if back == "settings" else f"/messages/{who.handle}")


@router.post("/messages/{handle}/report", dependencies=FORM)
def report(request: Request, handle: str, note: str = Form(""), user: User = Depends(require_user),
           db: Session = Depends(get_db)):
    who = _person(db, handle)
    messages.report(db, user, who, note)
    flash(request, tr("The admins of this server can see your report now."))
    return go(f"/messages/{who.handle}")


@router.post("/messages/{handle}/delete", dependencies=FORM)
def delete(request: Request, handle: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    who = _person(db, handle)
    messages.delete_conversation(db, user, who)
    flash(request, tr("Your messages with {name} are deleted here. {name} still has theirs.", name=who.label))
    return go("/messages")


@router.post("/settings/messages", dependencies=FORM)
def save_policy(request: Request, policy: str = Form(""), user: User = Depends(require_user),
                db: Session = Depends(get_db)):
    messages.set_policy(db, user, policy)
    flash(request, tr("Saved."))
    return go("/settings#messages")
