"""Books for an e-reader: a small OPDS catalog of the user's Audiobookshelf ebooks.

KOReader and CrossPoint can browse a catalog and download from it, with the
same sign in as the progress sync. A user gets a set number of new books a
week (`EREADER_BOOKS_PER_WEEK`, counted over the last seven days). A book they
already got is theirs: getting it again is free and never counts. The files go
out unchanged, so the progress sync knows them.

Every page and file is one address with a query (`?list=new`, `?book=<id>`).
CrossPoint adds a link to the end of the address it is on instead of resolving
it, and this way both readers get it right, with or without a slash at the end
and behind a proxy that serves the catalog under another path.
"""

from __future__ import annotations

import asyncio
import json
import time
import unicodedata
from datetime import datetime
from urllib.parse import quote, urlencode
from xml.sax.saxutils import escape, quoteattr

from .abs_client import AbsError, ebook_file
from .ereader import Account, EReader

WEEK_SEC = 7 * 86400
PAGE_SIZE = 25              # e-readers keep a page in very little memory
CATALOG_TTL_SEC = 300.0
FEED_TYPE = "application/atom+xml;profile=opds-catalog"
EPUB_TYPE = "application/epub+zip"


class NoBooksLeft(Exception):
    """The week's books are used up."""


def plain(text: str) -> str:
    """Lowercase without accents, for sorting and searching."""
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c))


def title_key(book: dict) -> str:
    title = plain(book["title"]).lstrip("\"'([ ")
    for article in ("the ", "a ", "an "):
        if title.startswith(article):
            return title[len(article):]
    return title


def author_key(book: dict) -> str:
    first = book["author"].split(",")[0].split()
    return plain(" ".join([first[-1], *first[:-1]])) if first else ""


def initial(key: str) -> str:
    return key[0].upper() if key[:1].isalpha() else "#"


def file_name(book: dict) -> str:
    name = f"{book['author'].split(',')[0].strip()} - {book['title']}" if book["author"] else book["title"]
    return "".join(c if c.isprintable() and c not in '/\\:*?"<>|' else " " for c in name)[:120].strip(" .") or "book"


class Feed:
    def __init__(self, title: str):
        self.title, self.entries, self.links = title, [], []

    def link(self, rel: str, **query):
        self.links.append(f"<link rel={quoteattr(rel)} type={quoteattr(FEED_TYPE)} href={quoteattr(_href(query))}/>")

    def folder(self, title: str, **query):
        self._entry(title, _href(query), f"<link rel=\"subsection\" type={quoteattr(FEED_TYPE)} "
                                         f"href={quoteattr(_href(query))}/>")

    def book(self, book: dict):
        author = f"<author><name>{_text(book['author'])}</name></author>" if book["author"] else ""
        self._entry(book["title"], book["id"],
                    f"{author}<link rel=\"http://opds-spec.org/acquisition\" type={quoteattr(EPUB_TYPE)} "
                    f"href={quoteattr(_href({'book': book['id']}) + '&name=book.epub')}/>")

    def _entry(self, title: str, key: str, inner: str):
        self.entries.append(f"<entry><title>{_text(title)}</title><id>urn:nobookends:{_text(quote(key))}</id>"
                            f"<updated>{_now()}</updated>{inner}</entry>")

    def xml(self) -> str:
        return ('<?xml version="1.0" encoding="UTF-8"?>\n<feed xmlns="http://www.w3.org/2005/Atom">'
                f"<id>urn:nobookends:catalog</id><title>{_text(self.title)}</title><updated>{_now()}</updated>"
                f"<link rel=\"start\" type={quoteattr(FEED_TYPE)} href=\"?list=start\"/>"
                f"<link rel=\"search\" type={quoteattr(FEED_TYPE)} href=\"?q={{searchTerms}}\"/>"
                + "".join(self.links) + "".join(self.entries) + "</feed>")


def _href(query: dict) -> str:
    return "?" + urlencode({k: v for k, v in query.items() if v not in (None, "")})


def _text(text: str) -> str:
    return escape("".join(c for c in text if c in "\t\n" or ord(c) >= 32))


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class Books:
    def __init__(self, reader: EReader, per_week: int):
        self.reader, self.db, self.per_week = reader, reader.db, per_week
        self.catalogs: dict[str, tuple[float, list[dict]]] = {}

    async def _catalog(self, account: Account) -> list[dict]:
        """The EPUBs this user can open in Audiobookshelf."""
        cached = self.catalogs.get(account.user_id)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        files = await asyncio.to_thread(self.db.er_files)
        books = []
        for r in await self.reader.library(account):
            row = files.get(r["id"])
            # A Kindle book counts when an EPUB lies next to it, which the index knows
            if r["has_ebook"] == 1 or (r["has_ebook"] and row and row["file_hash"]):
                books.append({"id": r["id"], "title": r["title"] or "Untitled", "author": r["author"] or "",
                              "added": r["added_at"] or 0,
                              "audio_ids": json.loads(row["audio_ids"]) if row else []})
        self.catalogs[account.user_id] = (time.monotonic() + CATALOG_TTL_SEC, books)
        return books

    def _allowance(self, user_id: str) -> tuple[dict[str, float], int, float]:
        """(books this user got and when, how many are left, when the next one is)"""
        got = self.db.er_books(user_id)
        recent = sorted(t for t in got.values() if t > time.time() - WEEK_SEC)
        left = max(0, self.per_week - len(recent))
        return got, left, recent[-self.per_week] + WEEK_SEC if not left and recent else 0.0

    # ------------------------------------------------------------ pages

    async def page(self, account: Account, query: dict) -> str:
        books = await self._catalog(account)
        got, left, next_at = await asyncio.to_thread(self._allowance, account.user_id)
        mine = [b for b in books if b["id"] in got]
        which, q = query.get("list") or "start", (query.get("q") or "").strip()
        left_text = f"{left} new {'book' if left == 1 else 'books'} left this week"

        if which == "mine" and not q:
            return self._books("Your books", sorted(mine, key=lambda b: -got[b["id"]]), query)
        if not left:
            # Only what they have: nothing here can fail to download
            day = datetime.fromtimestamp(next_at).strftime("%a, %b %d").replace(" 0", " ") if next_at else ""
            feed = Feed("NoBookEnds")
            feed.folder(f"No new books until {day}" if day else "No new books", list="start")
            if mine:
                feed.folder(f"Your books ({len(mine)})", list="mine")
            return feed.xml()
        if q:
            words = plain(q).split()
            found = [b for b in books if all(w in plain(f"{b['title']} {b['author']}") for w in words)]
            return self._books(f"{q}: {left_text}", sorted(found, key=title_key), {"q": q, **query})
        if which == "new":
            return self._books(f"Newest: {left_text}", sorted(books, key=lambda b: -b["added"]), query)
        if which == "reading":
            return self._books(f"In progress: {left_text}", await self._in_progress(account, books), query)
        if which in ("title", "author"):
            key = title_key if which == "title" else author_key
            ordered = sorted(books, key=lambda b: (key(b), title_key(b)))
            letter = query.get("letter")
            if letter:
                return self._books(f"{letter}: {left_text}", [b for b in ordered if initial(key(b)) == letter], query)
            feed = Feed("By title" if which == "title" else "By author")
            counts: dict[str, int] = {}
            for b in ordered:
                counts[initial(key(b))] = counts.get(initial(key(b)), 0) + 1
            for letter, n in sorted(counts.items()):
                feed.folder(f"{letter} ({n})", list=which, letter=letter)
            return feed.xml()

        feed = Feed("NoBookEnds")
        feed.folder(f"Newest ({left} left this week)", list="new")
        if mine:
            feed.folder(f"Your books ({len(mine)})", list="mine")
        if await self._in_progress(account, books):
            feed.folder("In progress", list="reading")
        feed.folder("By title", list="title")
        feed.folder("By author", list="author")
        return feed.xml()

    def _books(self, title: str, books: list[dict], query: dict) -> str:
        pages = max(1, -(-len(books) // PAGE_SIZE))
        page = query.get("page") or "1"
        page = min(pages, max(1, int(page))) if page.isdecimal() and len(page) < 6 else 1
        feed = Feed(title)
        here = {k: query.get(k) for k in ("list", "letter", "q")}
        if page > 1:
            feed.link("previous", **here, page=page - 1)
        if page < pages:
            feed.link("next", **here, page=page + 1)
        for b in books[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]:
            feed.book(b)
        return feed.xml()

    async def _in_progress(self, account: Account, books: list[dict]) -> list[dict]:
        """Books started in either format, the last one first."""
        me = await account.json("/api/me") or {}
        started = {p.get("libraryItemId"): p.get("lastUpdate") or 0 for p in me.get("mediaProgress") or []
                   if not p.get("isFinished") and not p.get("episodeId")}
        when = {b["id"]: max((started.get(i, 0) for i in (b["id"], *b["audio_ids"])), default=0) for b in books}
        return sorted((b for b in books if when[b["id"]]), key=lambda b: -when[b["id"]])

    # ------------------------------------------------------------ files

    async def find(self, account: Account, book_id: str) -> dict | None:
        return next((b for b in await self._catalog(account) if b["id"] == book_id), None)

    async def file(self, account: Account, book: dict) -> bytes:
        """The book's EPUB, which counts as one of the week's when it is new to this user."""
        since = time.time() - WEEK_SEC
        taken = await asyncio.to_thread(self.db.er_take_book, account.user_id, book["id"], self.per_week, since)
        if taken is None:
            raise NoBooksLeft
        try:
            item = await account.json(f"/api/items/{book['id']}", params={"expanded": 1})
            eb = ebook_file(item) if item else None
            if not eb or eb["format"] != "epub":
                raise AbsError(404, "ebook not found or not accessible")
            return await self.reader.download(account, eb["path"])
        except BaseException:   # also when the e-reader hangs up: a book that never came does not count
            if taken:
                self.db.er_return_book(account.user_id, book["id"])
            raise
