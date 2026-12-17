"""python -m fediwiki <command>"""

from __future__ import annotations

import argparse
import secrets
import sys

from .config import settings


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="fediwiki", description="A wiki server that federates over ActivityPub.")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="run the server")
    serve.add_argument("--host", default=settings.host)
    serve.add_argument("--port", type=int, default=settings.port)
    commands.add_parser("make-admin", help="make someone an admin").add_argument("username")
    commands.add_parser("reset-password", help="give someone a new password").add_argument("username")
    down = commands.add_parser("download", help="save a whole subwiki to a file")
    down.add_argument("wiki")
    down.add_argument("file")
    commands.add_parser("texts", help="for developers: bring the translations up to date with the code, or start one") \
        .add_argument("language", nargs="?", help="a code like de, to start that language")
    args = parser.parse_args(argv)

    if args.command == "texts":
        from . import lang, phrases
        paths = [lang.FOLDER / f"{args.language}.po"] if args.language else sorted(lang.FOLDER.glob("*.po"))
        if args.language and args.language not in lang.WRITTEN:
            sys.exit("Give the language's code, like de.")
        for path in paths:
            total, lacking = phrases.update(path)
            print(f"{path.name}: {total} texts, {lacking} to translate")
        return

    if args.command == "serve":
        import uvicorn
        uvicorn.run("fediwiki.app:app", host=args.host, port=args.port, proxy_headers=settings.proxy_headers,
                    forwarded_allow_ips="127.0.0.1" if settings.proxy_headers else None)
        return

    from . import accounts, archive, wikis
    from .db import SessionLocal, init_db
    init_db()
    with SessionLocal() as db:
        if args.command == "download":
            wiki = wikis.find(db, args.wiki)
            if wiki is None or not wiki.local:
                sys.exit(f"There's no subwiki called {args.wiki} on this server.")
            with open(args.file, "xb") as f:
                archive.download(db, wiki, f)
            print(f"Saved {wiki.address} to {args.file}")
            return
        user = accounts.find_local(db, args.username)
        if user is None or user.deleted or user.is_bot:
            sys.exit(f"There's no account called {args.username} on this server.")
        if args.command == "make-admin":
            user.is_admin = True
            db.commit()
            print(f"@{user.username} is an admin now.")
        else:
            password = secrets.token_urlsafe(9)
            accounts.set_password(db, user, password)
            print(f"@{user.username}'s new password is: {password}\nThey should change it in Settings.")
