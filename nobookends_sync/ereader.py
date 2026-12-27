"""E-reader sync: KOReader's progress sync protocol in front of Audiobookshelf.

An e-reader running KOReader or CrossPoint sends where the reader stopped. With
an alignment of the book that is an exact place in the audiobook, so the user's
Audiobookshelf position moves there, and the other way round when they listened
on. The ebook position NoBookEnds shows moves too.

Signing in. The user signs in once with Audiobookshelf on the page at /ereader
and gets a user name and a generated password for the reader. The reader sends
the MD5 of that password with every request. The Audiobookshelf session is
stored encrypted with a key made from it, and only a hash of it is stored, so
the database alone opens nobody's account.

Whose position wins:
* The reader asks first (GET): it gets the newest of its own last position, the
  audiobook and the app's reader. That answer counts as seen.
* The reader sends its position (PUT): the audiobook and the app follow, unless
  they moved on since the reader last looked and the reader is behind. Then
  nothing moves back, and the next GET offers the newer place.
* Without an exact match in the alignment the audiobook is never moved.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import time
from base64 import b64decode, b64encode
from collections import OrderedDict

import httpx

from .abs_client import AbsError, ebook_file
from .config import Settings
from .converted import cache_key
from .db import DB
from .discovery import author_surname, find_pairs, item_record, normalize_title
from .ereader_position import BookMap, Narration, Position
from .jobs import PRIORITY_USER, request_alignment
from .results import load_result

log = logging.getLogger("nbs.ereader")

DEVICE = "NoBookEnds"
PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"    # no look-alikes: it is typed on an e-reader
PASSWORD_LEN = 12
ANSWER_WITHIN_SEC = 8.0         # e-readers give up on slow answers; work goes on after that
INDEX_EVERY_SEC = 120.0         # how soon an unknown book may start another look at the library
INDEX_PARALLEL = 4
MAX_EPUB_BYTES = 256 << 20
SAME_PLACE_SEC = 3.0            # audio positions closer than this are the same place
MAX_FRACTION_GAP = 0.12         # a reader this far from where its XPath points has another edition


class SignInError(Exception):
    def __init__(self, status: int, reason: str, message: str):
        super().__init__(message)
        self.status, self.reason, self.message = status, reason, message


# ------------------------------------------------------------------ secrets


def reader_key(password: str) -> str:
    """What a reader sends for a password."""
    return hashlib.md5(password.encode()).hexdigest()


def key_hash(key: str) -> str:
    return hashlib.sha256(b"nbs-ereader-login:" + key.lower().encode()).hexdigest()


def _secret(key: str, purpose: bytes) -> bytes:
    return hashlib.sha256(b"nbs-ereader-" + purpose + b":" + key.lower().encode()).digest()


def _stream(secret: bytes, nonce: bytes, n: int) -> bytes:
    blocks = (hmac.digest(secret, nonce + i.to_bytes(8, "big"), "sha256") for i in range(math.ceil(n / 32)))
    return b"".join(blocks)[:n]


def seal(key: str, session: dict) -> str:
    """Encrypt then authenticate: HMAC-SHA256 in counter mode, HMAC-SHA256 tag, separate keys."""
    raw, nonce = json.dumps(session).encode(), secrets.token_bytes(16)
    body = nonce + bytes(a ^ b for a, b in zip(raw, _stream(_secret(key, b"encrypt"), nonce, len(raw))))
    return b64encode(body + hmac.digest(_secret(key, b"sign"), body, "sha256")).decode()


def unseal(key: str, sealed: str) -> dict:
    data = b64decode(sealed)
    body, tag = data[:-32], data[-32:]
    if not hmac.compare_digest(tag, hmac.digest(_secret(key, b"sign"), body, "sha256")):
        raise ValueError("sealed with another key")
    nonce, enc = body[:16], body[16:]
    return json.loads(bytes(a ^ b for a, b in zip(enc, _stream(_secret(key, b"encrypt"), nonce, len(enc)))))


# ------------------------------------------------------------------ hashes

_CHUNK = 1024
_OFFSETS = [0] + [_CHUNK << (2 * i) for i in range(11)]


def partial_md5(data: bytes) -> str:
    """KOReader's fingerprint of a file: 1 KB at 0, 1 KB, 4 KB, 16 KB and so on."""
    h = hashlib.md5()
    for off in _OFFSETS:
        h.update(data[off:off + _CHUNK])
    return h.hexdigest()


# ------------------------------------------------------------------ service


class Account:
    """A signed in reader: calls Audiobookshelf as its user."""

    def __init__(self, service: "EReader", row: dict, key: str):
        self.service, self.key = service, key
        self.user_id, self.name, self.key_hash = row["user_id"], row["name"], row["key_hash"]
        self.session = unseal(key, row["sealed"])
        self.lock = asyncio.Lock()

    async def request(self, method: str, path: str, **kw) -> httpx.Response:
        for attempt in (0, 1):
            token = self.session.get("apiKey") or self.session.get("access")
            headers = {**kw.pop("headers", {}), "Authorization": f"Bearer {token}"}
            try:
                r = await self.service.http.request(method, path, headers=headers, **kw)
            except httpx.HTTPError as e:
                raise AbsError(502, f"ABS unreachable: {e}") from e
            if r.status_code != 401:
                return r
            if attempt or not await self._renew(token):
                break
            kw["headers"] = {k: v for k, v in headers.items() if k != "Authorization"}
        raise AbsError(401, "the Audiobookshelf session has ended")

    async def _renew(self, stale: str) -> bool:
        async with self.lock:
            if self.session.get("access") != stale:
                return True     # another request already did
            refresh = self.session.get("refresh")
            if not refresh:
                return False
            try:
                r = await self.service.http.post("/auth/refresh", headers={"x-refresh-token": refresh})
            except httpx.HTTPError as e:
                raise AbsError(502, f"ABS unreachable: {e}") from e
            if r.status_code >= 500:
                raise AbsError(502, f"ABS /auth/refresh returned {r.status_code}")
            user = r.json().get("user") or {} if r.status_code == 200 else {}
            if not user.get("accessToken"):
                return False
            self.session = {"access": user["accessToken"], "refresh": user.get("refreshToken") or refresh}
            await asyncio.to_thread(self.service.db.er_reseal, self.user_id, self.key_hash,
                                    seal(self.key, self.session))
            return True

    async def json(self, path: str, **kw):
        """The JSON at `path`, or None when it does not exist or is not this user's to see."""
        r = await self.request("GET", path, **kw)
        if r.status_code in (403, 404):
            return None
        if r.status_code >= 400:
            raise AbsError(502, f"ABS returned {r.status_code}")
        return r.json()


class EReader:
    def __init__(self, settings: Settings, db: DB, transport: httpx.AsyncBaseTransport | None = None,
                 on_queued=None):
        self.s, self.db, self.on_queued = settings, db, on_queued
        self.http = httpx.AsyncClient(base_url=settings.abs_url, timeout=httpx.Timeout(30.0), transport=transport)
        self.accounts: dict[str, Account] = {}
        self.indexing: dict[str, asyncio.Task] = {}
        self.indexed_at: dict[str, float] = {}
        self.maps: OrderedDict[str, BookMap] = OrderedDict()
        self.map_lock = asyncio.Lock()
        self.user_locks: dict[str, asyncio.Lock] = {}
        self.failures: dict[str, list[float]] = {}
        self.tasks: set[asyncio.Task] = set()

    async def aclose(self):
        running = [t for t in (*self.tasks, *self.indexing.values()) if not t.done()]
        for t in running:
            t.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        await self.http.aclose()

    # ------------------------------------------------------------ sign in

    def _check_rate(self, who: str):
        """Wrong passwords from this page all reach Audiobookshelf from one address: stop before it blocks us."""
        now = time.monotonic()
        self.failures = {k: v for k, v in ((k, [t for t in ts if now - t < 600]) for k, ts in self.failures.items()) if v}
        if len(self.failures.get(who, [])) >= 5 or sum(map(len, self.failures.values())) >= 25:
            raise SignInError(429, "too_many_tries", "Too many wrong tries. Wait ten minutes, then try again.")

    async def _sign_in(self, username: str, password: str, api_key: str) -> tuple[dict, dict]:
        """(ABS user, session)"""
        who = username.lower() if not api_key else "api key"
        self._check_rate(who)
        try:
            if api_key:
                r = await self.http.get("/api/me", headers={"Authorization": f"Bearer {api_key}"})
            else:
                r = await self.http.post("/login", json={"username": username, "password": password},
                                         headers={"x-return-tokens": "true"})
        except httpx.HTTPError as e:
            raise SignInError(502, "abs_unavailable", "Audiobookshelf did not answer. Try again in a moment.") from e
        if r.status_code in (400, 401, 403):
            self.failures.setdefault(who, []).append(time.monotonic())
            raise SignInError(401, "wrong_sign_in", "Audiobookshelf did not accept that API key." if api_key else
                              "Audiobookshelf did not accept that user name and password.")
        if r.status_code == 429:
            raise SignInError(429, "too_many_tries", "Audiobookshelf asks to wait before trying again.")
        if r.status_code >= 400:
            raise SignInError(502, "abs_unavailable", "Audiobookshelf could not sign you in. Try again in a moment.")
        body = r.json()
        user = body if api_key else body.get("user") or {}
        session = {"apiKey": api_key} if api_key else {"access": user.get("accessToken"),
                                                       "refresh": user.get("refreshToken")}
        if not user.get("id") or not (api_key or session["access"]):
            raise SignInError(502, "abs_too_old", "This needs Audiobookshelf 2.26 or newer.")
        return user, session

    async def connect(self, username: str = "", password: str = "", api_key: str = "") -> dict:
        user, session = await self._sign_in(username, password, api_key)
        user_id = str(user["id"])
        name = str(user.get("username") or "")
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", name):     # it travels in a header
            name = "reader-" + hashlib.sha256(user_id.encode()).hexdigest()[:8]
        taken = await asyncio.to_thread(self.db.er_account, name)
        if taken and taken["user_id"] != user_id:   # a renamed or deleted account had this name
            name = f"{name[:50]}-{hashlib.sha256(user_id.encode()).hexdigest()[:6]}"
        reader_password = "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(PASSWORD_LEN))
        key = reader_key(reader_password)
        sealed = seal(key, session)
        await asyncio.to_thread(self.db.er_save_account, user_id, name, key_hash(key), sealed)
        self.accounts.pop(user_id, None)
        account = self._account({"user_id": user_id, "name": name.lower(), "key_hash": key_hash(key),
                                 "sealed": sealed}, key)
        self.indexed_at.pop(user_id, None)
        self.start_index(account)
        return {"username": name, "password": reader_password}

    async def disconnect(self, username: str = "", password: str = "", api_key: str = "") -> bool:
        user, session = await self._sign_in(username, password, api_key)
        user_id = str(user["id"])
        removed = await asyncio.to_thread(self.db.er_remove_account, user_id)
        account = self.accounts.pop(user_id, None)
        # End the sessions in Audiobookshelf too: this one, and the reader's when we can open it
        for refresh in (session.get("refresh"), account.session.get("refresh") if account else None):
            if refresh:
                try:
                    await self.http.post("/logout", headers={"x-refresh-token": refresh})
                except httpx.HTTPError:
                    pass
        return removed

    def _account(self, row: dict, key: str) -> Account:
        account = self.accounts.get(row["user_id"])
        if account is None or account.key_hash != row["key_hash"]:
            account = self.accounts[row["user_id"]] = Account(self, row, key)
        return account

    async def authorize(self, name: str | None, key: str | None) -> Account | None:
        """The account of a reader's x-auth-user and x-auth-key headers."""
        if not name or not key:
            return None
        row = await asyncio.to_thread(self.db.er_account, name)
        if not row or not hmac.compare_digest(row["key_hash"], key_hash(key)):
            return None
        account = self._account(row, key)
        if time.time() - (row["used_at"] or 0) > 3600:
            await asyncio.to_thread(self.db.er_touch, account.user_id)
        return account

    # ------------------------------------------------------ which book is it

    def start_index(self, account: Account) -> asyncio.Task | None:
        """Look through the user's library for new EPUBs, in the background."""
        task = self.indexing.get(account.user_id)
        if task and not task.done():
            return task
        if time.monotonic() - self.indexed_at.get(account.user_id, -1e9) < INDEX_EVERY_SEC:
            return None
        task = self.indexing[account.user_id] = asyncio.create_task(self._index(account))
        return task

    async def _index(self, account: Account):
        started = time.monotonic()
        try:
            n = await self._index_library(account)
            log.info("e-reader index: %d ebook file(s) read in %.0f s", n, time.monotonic() - started)
        except AbsError as e:
            log.warning("e-reader index stopped: %s", e)
        except Exception:  # noqa: BLE001
            log.exception("e-reader index failed")
        finally:
            self.indexed_at[account.user_id] = time.monotonic()

    async def library(self, account: Account) -> list[dict]:
        """Every book the user can see, as catalog rows."""
        records = []
        for lib in (await account.json("/api/libraries") or {}).get("libraries") or []:
            if lib.get("mediaType") != "book":
                continue
            page = 0
            while True:
                d = await account.json(f"/api/libraries/{lib['id']}/items", params={"limit": 500, "page": page})
                results = (d or {}).get("results") or []
                records += [item_record(i, lib["id"]) for i in results]
                if len(results) < 500:
                    break
                page += 1
        return records

    async def _index_library(self, account: Account) -> int:
        records = await self.library(account)
        audio: dict[str, list[str]] = {}
        for audio_id, ebook_id, _ in find_pairs(records, self.s.auto_max_ebooks_per_audio, self.s.kindle_ebooks):
            audio.setdefault(ebook_id, []).append(audio_id)
        known = await asyncio.to_thread(self.db.er_files)

        # Books in progress first: one of them is on the reader
        me = await account.json("/api/me") or {}
        recent = {p.get("libraryItemId"): p.get("lastUpdate") or 0 for p in me.get("mediaProgress") or []}
        todo = []
        for r in records:
            if not r["has_ebook"]:
                continue
            row = known.get(r["id"])
            ids = audio.get(r["id"], [])
            if row and row["updated_at"] == r["updated_at"]:
                if ids and json.loads(row["audio_ids"]) != ids:
                    await asyncio.to_thread(self.db.er_save_file, {**row, "audio_ids": ids})
                continue
            todo.append((-max(recent.get(i, 0) for i in (r["id"], *ids)), len(todo), r, ids, row))
        todo.sort(key=lambda t: t[:2])
        gate = asyncio.Semaphore(INDEX_PARALLEL)

        async def one(r: dict, ids: list[str], row: dict | None):
            async with gate:
                try:
                    await self._index_file(account, r, ids, row)
                except AbsError as e:
                    if e.status == 401:
                        raise
                    log.warning("e-reader index: skipped ebook %s: %s", r["id"], e)

        await asyncio.gather(*(one(r, ids, row) for _, _, r, ids, row in todo))
        return len(todo)

    async def _index_file(self, account: Account, r: dict, audio_ids: list[str], row: dict | None):
        item = await account.json(f"/api/items/{r['id']}", params={"expanded": 1})
        eb = ebook_file(item) if item else None
        out = {"ebook_id": r["id"], "updated_at": r["updated_at"], "match_key": r["match_key"], "audio_ids": audio_ids}
        if eb and eb["format"] == "epub":
            out |= {"ino": eb["ino"], "size": eb["size"], "mtime": eb["mtime"]}
            if row and row["file_hash"] and all(row[k] == out[k] for k in ("ino", "size", "mtime")):
                out["file_hash"] = row["file_hash"]
            else:
                out["file_hash"] = await self._fingerprint(account, eb)
            if eb.get("filename"):
                out["name_hash"] = hashlib.md5(eb["filename"].encode()).hexdigest()
        await asyncio.to_thread(self.db.er_save_file, out)

    async def _fingerprint(self, account: Account, eb: dict) -> str:
        """partial_md5 of a file on the server, reading only the parts it needs."""
        size = eb.get("size")
        if not size:
            return partial_md5(await self.download(account, eb["path"]))
        h = hashlib.md5()
        for off in _OFFSETS:
            if off >= size:
                break
            want = min(_CHUNK, size - off)
            data = await self.download(account, eb["path"], off, want)
            if data is None:
                return partial_md5(await self.download(account, eb["path"]))
            h.update(data)
        return h.hexdigest()

    async def download(self, account: Account, path: str, start: int | None = None, length: int = 0) -> bytes | None:
        """A file, or one range of it (None when the server does not serve ranges)."""
        headers = {} if start is None else {"Range": f"bytes={start}-{start + length - 1}"}
        r = await account.request("GET", path, headers=headers, timeout=httpx.Timeout(60.0))
        if start is not None:
            return r.content if r.status_code == 206 and len(r.content) == length else None
        if r.status_code in (403, 404):
            raise AbsError(r.status_code, "ebook not found or not accessible")
        if r.status_code != 200 or not r.content:
            raise AbsError(502, f"ABS ebook download returned {r.status_code}")
        if len(r.content) > MAX_EPUB_BYTES:
            raise AbsError(413, "ebook file is too large")
        return r.content

    async def _find(self, document: str, metadata: dict, known_id: str | None) -> dict | None:
        def look():
            for column, value in (("file_hash", document), ("ebook_id", known_id), ("name_hash", document)):
                rows = self.db.er_find_files(column, value) if value else []
                if rows:
                    # Two copies of one file: the one with an audiobook
                    return max(rows, key=lambda r: len(r["audio_ids"]))
            title, author = normalize_title(str(metadata.get("title") or "")), metadata.get("authors") or ""
            if isinstance(author, list):
                author = ", ".join(map(str, author))
            if title and author:
                rows = self.db.er_find_files("match_key", f"{title}|{author_surname(str(author))}")
                if len(rows) == 1:
                    return rows[0]
            return None

        return await asyncio.to_thread(look)

    async def _book(self, account: Account, document: str, metadata: dict, known_id: str | None) -> dict | None:
        """The ebook a document is, looking through the library for it when it is new."""
        found = await self._find(document, metadata, known_id)
        task = None if found else self.start_index(account)
        while found is None and task is not None:
            done, _ = await asyncio.wait({task}, timeout=0.5)
            found = await self._find(document, metadata, known_id)
            if done:
                break
        return found

    # ------------------------------------------------------- where in the book

    async def _map(self, account: Account, ebook_id: str) -> tuple[BookMap, dict] | None:
        item = await account.json(f"/api/items/{ebook_id}", params={"expanded": 1})
        eb = ebook_file(item) if item else None
        if not eb or eb["format"] != "epub":
            return None
        key = cache_key(ebook_id, eb)
        async with self.map_lock:
            book = self.maps.get(key)
            if book is None:
                data = await self.download(account, eb["path"])
                try:
                    book = await asyncio.to_thread(BookMap, data)
                except Exception:  # noqa: BLE001  any broken EPUB
                    log.warning("e-reader sync: ebook %s cannot be read", ebook_id, exc_info=True)
                    return None
            self.maps[key] = book
            self.maps.move_to_end(key)
            while len(self.maps) > 4:
                self.maps.popitem(last=False)
        return book, item

    async def _progress(self, account: Account, item_id: str) -> dict | None:
        return await account.json(f"/api/me/progress/{item_id}")

    async def _audiobook(self, account: Account, row: dict, book: BookMap) -> dict | None:
        """The audiobook of this ebook the user listens to: {id, duration, progress, narration}."""
        best = None
        for audio_id in row["audio_ids"]:
            item = await account.json(f"/api/items/{audio_id}", params={"expanded": 1})
            if not item:
                continue
            progress = await self._progress(account, audio_id)
            if best is None or ((progress or {}).get("lastUpdate") or 0) > ((best["progress"] or {}).get("lastUpdate") or 0):
                best = {"id": audio_id, "duration": (item.get("media") or {}).get("duration"), "progress": progress}
        if best is None:
            return None

        def narration():
            job = self.db.get_job(best["id"], row["ebook_id"])
            if job and job["status"] in ("queued", "processing") and not job["keep_result"]:
                return None
            result = load_result(self.s.results_dir, best["id"], row["ebook_id"])
            if result:
                if getattr(result, "narration", None) is None or result.narration.book is not book:
                    result.narration = Narration(result.segments, book)
                return result.narration
            if self.s.alignment_enabled:
                # The next sync can be exact
                request_alignment(self.db, self.s, best["id"], row["ebook_id"], source="ereader",
                                  priority=PRIORITY_USER)
                if self.on_queued:
                    self.on_queued()
            return None

        best["narration"] = await asyncio.to_thread(narration)
        return best

    # ------------------------------------------------------------- protocol

    async def _bounded(self, account: Account, work, fallback):
        """The result of `work`, or `fallback` when it takes too long (the work still finishes)."""
        async def in_turn():
            async with self.user_locks.setdefault(account.user_id, asyncio.Lock()):
                return await work

        task = asyncio.create_task(in_turn())
        self.tasks.add(task)
        task.add_done_callback(self._done)
        done, _ = await asyncio.wait({task}, timeout=ANSWER_WITHIN_SEC)
        if not done:
            return fallback
        try:
            return task.result()
        except AbsError as e:
            if e.status == 401:
                raise
            log.warning("e-reader sync: Audiobookshelf: %s", e)
            return fallback

    def _done(self, task: asyncio.Task):
        self.tasks.discard(task)
        if not task.cancelled() and (e := task.exception()) and not isinstance(e, AbsError):
            log.error("e-reader sync failed", exc_info=e)

    async def put(self, account: Account, body: dict) -> dict:
        document = body["document"]
        record = await asyncio.to_thread(self.db.er_position, account.user_id, document) or {}
        record["reader"] = {k: body[k] for k in ("progress", "percentage", "device", "device_id", "position")
                            if body.get(k) is not None} | {"timestamp": int(time.time())}
        if isinstance(body.get("metadata"), dict):
            record["metadata"] = {k: body["metadata"][k] for k in ("title", "authors") if body["metadata"].get(k)}
        await asyncio.to_thread(self.db.er_save_position, account.user_id, document, record)
        await self._bounded(account, self._follow_reader(account, document, record), None)
        return {"document": document, "timestamp": record["reader"]["timestamp"]}

    async def _follow_reader(self, account: Account, document: str, record: dict):
        """Move the app's reader and the audiobook to where the e-reader is."""
        reader = record["reader"]
        row = await self._book(account, document, record.get("metadata") or {}, record.get("ebook"))
        if not row:
            return
        loaded = await self._map(account, row["ebook_id"])
        if not loaded:
            return
        book, _ = loaded
        record["ebook"] = row["ebook_id"]
        pos = book.from_xpath(reader.get("progress") or "")
        fraction = book.fraction(pos) if pos else None
        if pos is None or abs(fraction - reader["percentage"]) > MAX_FRACTION_GAP:
            await asyncio.to_thread(self.db.er_save_position, account.user_id, document, record)
            return
        audio = await self._audiobook(account, row, book)
        seen = record.get("seen") or {}
        updates: dict[str, dict] = {}

        text = audio["progress"] if audio and audio["id"] == row["ebook_id"] else \
            await self._progress(account, row["ebook_id"])
        text_loc = (text or {}).get("ebookLocation")
        text_pos = book.from_cfi(text_loc) if text_loc else None
        behind_text = (text_loc and text_loc != seen.get("cfi") and text_pos is not None
                       and book.fraction(pos) < book.fraction(text_pos))

        now = seconds = None
        behind_audio = False
        if audio:
            now = (audio["progress"] or {}).get("currentTime") or 0.0
            seconds = audio["narration"].time_at(pos) if audio["narration"] else None
            moved = abs(now - (seen.get("audio") or 0.0)) > SAME_PLACE_SEC
            finished = bool((audio["progress"] or {}).get("isFinished"))
            behind_audio = seconds is not None and (finished or (moved and seconds < now - SAME_PLACE_SEC))

        if not behind_text and not behind_audio:
            if (text or {}).get("isFinished"):
                pass    # a finished book stays finished
            else:
                cfi = book.to_cfi(pos)
                updates[row["ebook_id"]] = {"ebookLocation": cfi, "ebookProgress": round(fraction, 4)}
                seen["cfi"] = cfi
            if seconds is not None and abs(seconds - now) > SAME_PLACE_SEC:
                updates.setdefault(audio["id"], {}).update(
                    {"currentTime": round(seconds, 2), "duration": audio["duration"],
                     "progress": round(seconds / audio["duration"], 6) if audio["duration"] else 0})
                seen["audio"] = round(seconds, 2)
            elif seconds is not None:
                seen["audio"] = now
            for item_id, update in updates.items():
                r = await account.request("PATCH", f"/api/me/progress/{item_id}", json=update)
                if r.status_code >= 400:
                    raise AbsError(502, f"ABS progress update returned {r.status_code}")
        record["seen"] = seen
        await asyncio.to_thread(self.db.er_save_position, account.user_id, document, record)

    async def get(self, account: Account, document: str) -> dict:
        record = await asyncio.to_thread(self.db.er_position, account.user_id, document) or {}
        await self._bounded(account, self._catch_up(account, document, record), None)
        record = await asyncio.to_thread(self.db.er_position, account.user_id, document) or {}
        return {"document": document, **record["reader"]} if record.get("reader") else {}

    async def _catch_up(self, account: Account, document: str, record: dict):
        """Take over the audiobook's or the app's position when it changed since the e-reader last looked."""
        row = await self._book(account, document, record.get("metadata") or {}, record.get("ebook"))
        if not row:
            return
        loaded = await self._map(account, row["ebook_id"])
        if not loaded:
            return
        book, _ = loaded
        audio = await self._audiobook(account, row, book)
        seen = dict(record.get("seen") or {})
        newest: tuple[float, Position] | None = None
        reader = record.get("reader") or {}
        own = book.from_xpath(reader.get("progress") or "")

        def counts(when: float, pos: Position) -> bool:
            """Newer than what the e-reader sent, or further along (it was behind and moved nothing)."""
            return (not reader or when / 1000 >= reader["timestamp"] or own is None
                    or book.fraction(pos) > book.fraction(own))

        text = audio["progress"] if audio and audio["id"] == row["ebook_id"] else \
            await self._progress(account, row["ebook_id"])
        if text and text.get("ebookLocation") and text["ebookLocation"] != seen.get("cfi"):
            pos = book.from_cfi(text["ebookLocation"])
            if pos and counts(text.get("lastUpdate") or 0, pos):
                newest = (text.get("lastUpdate") or 0, pos)
                seen["cfi"] = text["ebookLocation"]
        if audio and audio["progress"] and audio["narration"]:
            now = audio["progress"].get("currentTime") or 0.0
            if now > 0 and abs(now - (seen.get("audio") or 0.0)) > SAME_PLACE_SEC:
                pos = audio["narration"].position_at(now)
                if pos and counts(audio["progress"].get("lastUpdate") or 0, pos):
                    if newest is None or (audio["progress"].get("lastUpdate") or 0) >= newest[0]:
                        newest = (audio["progress"].get("lastUpdate") or 0, pos)
                    seen["audio"] = now
        if newest is None:
            return
        when, pos = newest
        record |= {"ebook": row["ebook_id"], "seen": seen,
                   "reader": {"progress": book.to_xpath(pos), "percentage": round(book.fraction(pos), 6),
                              "device": DEVICE, "device_id": "nobookends", "timestamp": int(when / 1000)}}
        await asyncio.to_thread(self.db.er_save_position, account.user_id, document, record)
