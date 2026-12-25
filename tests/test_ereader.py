"""E-reader sync against a stand-in Audiobookshelf that keeps sessions and progress like the real one."""

import hashlib
import json
import re
import sqlite3
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from nobookends_sync import ereader as er
from nobookends_sync.api import create_app
from nobookends_sync.config import Settings
from nobookends_sync.db import DB
from nobookends_sync.ereader_position import BookMap, Position
from nobookends_sync.results import save_result
from tests.test_ereader_position import _segment, epub

SENTENCES = [f"Sentence number {i} of the story goes here." for i in range(200)]
EPUB = epub("<h1>Front matter</h1><p>Not narrated.</p>", "".join(f"<p>{s}</p>" for s in SENTENCES))
OTHER_EPUB = epub("<p>Another book entirely.</p>")
BOOK = BookMap(EPUB)
CH = BOOK.docs[1]
NOW = 1_800_000_000_000


def place(i: int) -> Position:
    return Position(1, CH.doc.text.index(SENTENCES[i]))


class FakeAbs:
    def __init__(self):
        self.epubs = {"ebook": EPUB, "other": OTHER_EPUB}
        self.progress: dict[str, dict] = {}
        self.access, self.refresh, self.n = {"a0"}, "r0", 0
        self.clock = NOW
        self.down = False
        self.whole_downloads = self.ranges = self.logins = 0
        self.patches: list[tuple[str, dict]] = []
        self.hidden: set[str] = set()

    def listen(self, seconds, item="audio", **kw):
        self.clock += 60_000
        self.progress.setdefault(item, {}).update({"libraryItemId": item, "currentTime": seconds,
                                                   "lastUpdate": self.clock, **kw})

    def read(self, i, item="ebook"):
        self.clock += 60_000
        self.progress.setdefault(item, {}).update({"libraryItemId": item, "lastUpdate": self.clock,
                                                   "ebookLocation": BOOK.to_cfi(place(i))})

    def item(self, item_id, expanded):
        audio = item_id == "audio"
        md = {"title": "The Other" if item_id == "other" else "The Story", "authorName": "A. Writer"}
        d = {"id": item_id, "updatedAt": 5, "media": {"metadata": md, "duration": 1000.0 if audio else None,
                                                      "numTracks": 1 if audio else 0}}
        if not audio:
            d["media"]["ebookFormat"] = "epub"
            if expanded:
                d["media"]["ebookFile"] = {"ino": f"i-{item_id}", "ebookFormat": "epub", "metadata": {
                    "filename": f"{item_id}.epub", "size": len(self.epubs[item_id]), "mtimeMs": 7}}
        return d

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("down")
        path, auth = req.url.path, req.headers.get("authorization", "").removeprefix("Bearer ")
        if path == "/login":
            self.logins += 1
            if json.loads(req.content) != {"username": "alice", "password": "right"}:
                return httpx.Response(401, text="Unauthorized")
            assert req.headers["x-return-tokens"] == "true"
            return httpx.Response(200, json={"user": {"id": "u1", "username": "alice", "accessToken": "a0",
                                                      "refreshToken": self.refresh}})
        if path == "/auth/refresh":
            if req.headers.get("x-refresh-token") != self.refresh:
                return httpx.Response(401, json={"error": "Invalid refresh token"})
            self.n += 1
            self.access, self.refresh = {f"a{self.n}"}, f"r{self.n}"
            return httpx.Response(200, json={"user": {"id": "u1", "accessToken": f"a{self.n}",
                                                      "refreshToken": self.refresh}})
        if path == "/logout":
            self.refresh = None
            return httpx.Response(200)
        if auth not in self.access and auth != "api.key-1":
            return httpx.Response(401, text="Unauthorized")
        if path == "/api/me":
            return httpx.Response(200, json={"id": "u1", "username": "alice",
                                             "mediaProgress": list(self.progress.values())})
        if path == "/api/libraries":
            return httpx.Response(200, json={"libraries": [{"id": "lib", "mediaType": "book"},
                                                           {"id": "pod", "mediaType": "podcast"}]})
        if path == "/api/libraries/lib/items":
            ids = [i for i in ("audio", "ebook", "other") if i not in self.hidden]
            return httpx.Response(200, json={"results": [self.item(i, False) for i in ids]})
        m = re.fullmatch(r"/api/me/progress/(\w+)", path)
        if m:
            if req.method == "GET":
                p = self.progress.get(m[1])
                return httpx.Response(200, json=p) if p else httpx.Response(404)
            update = json.loads(req.content)
            self.patches.append((m[1], update))
            self.clock += 1000
            self.progress.setdefault(m[1], {"libraryItemId": m[1]}).update({**update, "lastUpdate": self.clock})
            return httpx.Response(200)
        m = re.fullmatch(r"/api/items/(\w+)(/ebook)?", path)
        if m and m[1] not in self.hidden:
            if not m[2]:
                return httpx.Response(200, json=self.item(m[1], True))
            data = self.epubs[m[1]]
            if r := re.fullmatch(r"bytes=(\d+)-(\d+)", req.headers.get("range", "")):
                self.ranges += 1
                return httpx.Response(206, content=data[int(r[1]):int(r[2]) + 1])
            self.whole_downloads += 1
            return httpx.Response(200, content=data)
        return httpx.Response(404)


def align(s: Settings):
    segs = [_segment(CH, t, 10 + 4 * i, 13 + 4 * i) for i, t in enumerate(SENTENCES)]
    save_result(s.results_dir, "audio", "ebook", {"version": 1, "segments": segs})
    DB(s.db_path).update_job("audio", "ebook", status="ready")


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setattr(er.time, "time", lambda: fake.clock / 1000)
    fake = FakeAbs()
    s = Settings()
    s.data_dir, s.abs_url, s.ereader_sync, s.alignment_enabled = tmp_path, "http://abs.test", True, False
    s.auth_cache_sec = 0
    s.cors_origins = []

    def client(**kw):
        for k, v in kw.items():
            setattr(s, k, v)
        c = TestClient(create_app(s, user_transport=httpx.MockTransport(fake), start_background=False, gpu=False))
        c.fake = fake
        return c

    return client, s, fake


@pytest.fixture
def env(make):
    client, s, fake = make
    with client() as c:
        align(s)
        yield c, s, fake


def connect(c, **body):
    r = c.post("/api/v1/ereader/connect", json=body or {"username": "alice", "password": "right"})
    assert r.status_code == 200, r.text
    d = r.json()
    return {"x-auth-user": d["username"], "x-auth-key": hashlib.md5(d["password"].encode()).hexdigest()}


DOC = er.partial_md5(EPUB)


def put(c, h, i, document=DOC, **kw):
    c.fake.clock += 60_000
    pos = place(i)
    body = {"document": document, "progress": BOOK.to_xpath(pos), "percentage": BOOK.fraction(pos),
            "device": "CrossPoint", "device_id": "x4", **kw}
    r = c.put("/kosync/syncs/progress", json=body, headers=h)
    assert r.status_code == 200, r.text
    return body


def get(c, h, document=DOC):
    r = c.get(f"/kosync/syncs/progress/{document}", params={"position_kinds": "locator,percentage"}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def test_off_by_default(make):
    client, _, _ = make
    assert Settings().ereader_sync is False
    with client(ereader_sync=False) as c:
        assert c.get("/ereader").status_code == 404
        assert c.get("/kosync/users/auth").status_code == 404
        assert c.get("/api/v1/capabilities").json()["ereaderSync"] is False


def test_partial_md5_is_koreaders(tmp_path):
    data = bytes(range(256)) * 300      # 76,800 bytes: samples at 0, 1K, 4K, 16K, 64K
    want = hashlib.md5(b"".join(data[o:o + 1024] for o in (0, 1024, 4096, 16384, 65536)))
    assert er.partial_md5(data) == want.hexdigest()


def test_sign_in_and_reader_login(env):
    c, s, fake = env
    page = c.get("/ereader")
    assert page.status_code == 200 and "unsafe" not in page.headers["content-security-policy"]
    assert c.get("/api/v1/capabilities").json()["ereaderSync"] is True
    h = connect(c)
    assert c.get("/kosync/users/auth", headers=h).json() == {"authorized": "OK"}
    assert c.get("/kosync/users/auth", headers={**h, "x-auth-user": "ALICE"}).status_code == 200
    for bad in ({}, {**h, "x-auth-key": "0" * 32}, {**h, "x-auth-user": "bob"}):
        assert c.get("/kosync/users/auth", headers=bad).status_code == 401
        assert c.get(f"/kosync/syncs/progress/{DOC}", headers=bad).status_code == 401
        assert c.put("/kosync/syncs/progress", headers=bad, json={"document": "a", "percentage": 0}).status_code == 401
    assert c.post("/kosync/users/create", json={"username": "x", "password": "y"}).status_code == 402
    # a new password replaces the old one
    h2 = connect(c)
    assert c.get("/kosync/users/auth", headers=h).status_code == 401
    assert c.get("/kosync/users/auth", headers=h2).status_code == 200


def test_nothing_secret_is_stored_readable(env):
    c, s, _ = env
    h = connect(c)
    dump = "\n".join(sqlite3.connect(s.db_path).iterdump())
    assert "ereader_accounts" in dump
    for secret in ("right", "a0", "r0", h["x-auth-key"]):
        assert not re.search(rf"\b{secret}\b", dump)
    row = DB(s.db_path).er_account("alice")
    assert er.unseal(h["x-auth-key"], row["sealed"]) == {"access": "a0", "refresh": "r0"}
    with pytest.raises(ValueError):
        er.unseal("0" * 32, row["sealed"])


def test_wrong_passwords_are_limited(env):
    c, _, fake = env
    bad = {"username": "alice", "password": "wrong"}
    assert [c.post("/api/v1/ereader/connect", json=bad).status_code for _ in range(7)] == [401] * 5 + [429] * 2
    assert fake.logins == 5
    assert c.post("/api/v1/ereader/connect", json={"username": "", "password": ""}).status_code == 400


def test_api_key_sign_in_and_disconnect(env):
    c, _, _ = env
    h = connect(c, apiKey="api.key-1")
    put(c, h, 10)
    assert c.post("/api/v1/ereader/disconnect", json={"apiKey": "api.key-1"}).json() == {"removed": True}
    assert c.get("/kosync/users/auth", headers=h).status_code == 401
    assert c.post("/api/v1/ereader/disconnect", json={"apiKey": "api.key-1"}).json() == {"removed": False}


def test_reading_moves_the_audiobook_and_the_app(env):
    c, _, fake = env
    fake.listen(30)
    h = connect(c)
    get(c, h)
    body = put(c, h, 50)
    assert fake.progress["audio"]["currentTime"] == 210          # sentence 50 starts at 10 + 4 * 50
    assert fake.progress["audio"]["progress"] == 0.21
    assert fake.progress["ebook"]["ebookLocation"] == BOOK.to_cfi(place(50))
    assert fake.progress["ebook"]["ebookProgress"] == pytest.approx(BOOK.fraction(place(50)), abs=1e-4)
    # what we wrote ourselves is not news to the reader
    back = get(c, h)
    assert back["progress"] == body["progress"] and back["device"] == "CrossPoint"
    assert fake.ranges and fake.whole_downloads == 1            # found by samples, downloaded once


def test_listening_moves_the_reader(env):
    c, _, fake = env
    h = connect(c)
    put(c, h, 10)
    fake.listen(10 + 4 * 80 + 0.1)
    for _ in range(2):      # the same answer until the reader sends its own
        got = get(c, h)
        assert BOOK.from_xpath(got["progress"]) == place(80)
        assert got["device"] == "NoBookEnds" and got["percentage"] == pytest.approx(BOOK.fraction(place(80)), abs=1e-5)
        assert got["timestamp"] == fake.progress["audio"]["lastUpdate"] // 1000
    # the reader went there and read on
    put(c, h, 82)
    assert fake.progress["audio"]["currentTime"] == 338


def test_reading_in_the_app_moves_the_reader(env):
    c, _, fake = env
    h = connect(c)
    put(c, h, 10)
    fake.read(33)
    assert BOOK.from_xpath(get(c, h)["progress"]) == place(33)


def test_an_unseen_newer_position_is_never_moved_back(env):
    c, _, fake = env
    h = connect(c)
    put(c, h, 10)
    fake.listen(500)
    before = len(fake.patches)
    put(c, h, 12)       # sent on sleep, without looking first
    assert fake.progress["audio"]["currentTime"] == 500 and len(fake.patches) == before
    assert BOOK.from_xpath(get(c, h)["progress"]).offset > place(100).offset    # offered now
    put(c, h, 12)       # the reader saw it and chose its own page
    assert fake.progress["audio"]["currentTime"] == 58


def test_first_contact_does_not_rewind(env):
    c, _, fake = env
    fake.listen(500)
    h = connect(c)
    put(c, h, 2)
    assert fake.progress["audio"]["currentTime"] == 500


def test_a_finished_audiobook_stays_finished(env):
    c, _, fake = env
    fake.listen(1000, isFinished=True)
    h = connect(c)
    get(c, h)
    put(c, h, 20)
    assert fake.progress["audio"]["currentTime"] == 1000


def test_older_audio_does_not_override_a_newer_reader(make):
    client, s, fake = make
    with client() as c:     # not aligned yet
        fake.listen(100)
        h = connect(c)
        put(c, h, 60)
        assert fake.progress["audio"]["currentTime"] == 100
        align(s)
        assert BOOK.from_xpath(get(c, h)["progress"]) == place(60)
        put(c, h, 60)
        assert fake.progress["audio"]["currentTime"] == 250


def test_without_an_alignment_the_audiobook_waits(make):
    client, s, fake = make
    with client(alignment_enabled=True) as c:
        h = connect(c)
        put(c, h, 50)
        assert "audio" not in fake.progress and fake.progress["ebook"]["ebookLocation"]
        job = DB(s.db_path).get_job("audio", "ebook")
        assert job["status"] == "queued" and job["source"] == "ereader"


def test_places_that_are_not_sure_move_nothing(env):
    c, _, fake = env
    h = connect(c)
    put(c, h, 50, progress="/body/DocFragment[2]/body/section[4]/p[1].0")
    put(c, h, 50, percentage=0.9)       # another edition
    put(c, h, 50, progress="")
    assert fake.patches == []
    pos = Position(0, 2)                # front matter: the ebook moves, the audiobook has no such place
    put(c, h, 0, progress=BOOK.to_xpath(pos), percentage=0)
    assert [p[0] for p in fake.patches] == ["ebook"]


def test_finds_the_book_by_file_name_or_title(env):
    c, _, fake = env
    h = connect(c)
    get(c, h)
    put(c, h, 20, document=hashlib.md5(b"ebook.epub").hexdigest())
    assert fake.progress["audio"]["currentTime"] == 90
    put(c, h, 30, document="f" * 32, metadata={"title": "The Story", "authors": "A. Writer"})
    assert fake.progress["audio"]["currentTime"] == 130


def test_unknown_books_still_sync_between_readers(env):
    c, _, fake = env
    h = connect(c)
    assert get(c, h, "e" * 32) == {}
    body = put(c, h, 5, document="e" * 32)
    got = get(c, h, "e" * 32)
    assert got["progress"] == body["progress"] and fake.patches == []


def test_books_the_user_may_not_see(env):
    c, _, fake = env
    h = connect(c)
    get(c, h)
    fake.hidden |= {"ebook"}
    put(c, h, 50)
    assert fake.patches == []


def test_an_expired_session_renews_and_survives_a_restart(make):
    client, s, fake = make
    with client() as c:
        align(s)
        h = connect(c)
        get(c, h)
        fake.access = set()
        put(c, h, 50)
        assert fake.progress["audio"]["currentTime"] == 210 and fake.n == 1
    with client() as c:
        fake.access = set()
        put(c, h, 51)
        assert fake.progress["audio"]["currentTime"] == 214 and fake.n == 2
        fake.access, fake.refresh = set(), None     # signed out in Audiobookshelf
        assert c.get(f"/kosync/syncs/progress/{DOC}", headers=h).status_code == 401


def test_keeps_the_readers_position_when_audiobookshelf_is_down(env):
    c, _, fake = env
    h = connect(c)
    get(c, h)
    fake.down = True
    body = put(c, h, 50)
    assert get(c, h)["progress"] == body["progress"]
    fake.down = False
    assert get(c, h)["progress"] == body["progress"]


@pytest.mark.parametrize("change", [{"document": "../x"}, {"document": ""}, {"percentage": 2}, {"percentage": None},
                                    {"progress": "x" * 3000}])
def test_bad_updates_are_refused(env, change):
    c, _, _ = env
    h = connect(c)
    body = {"document": DOC, "progress": "", "percentage": 0.5, **change}
    assert c.put("/kosync/syncs/progress", json=body, headers=h).status_code == 422


def test_slow_work_does_not_hold_up_the_reader(env, monkeypatch):
    c, _, fake = env
    h = connect(c)
    get(c, h)
    monkeypatch.setattr(er, "ANSWER_WITHIN_SEC", 0.0)
    put(c, h, 50)
    for _ in range(100):
        if fake.progress.get("audio", {}).get("currentTime") == 210:
            break
        time.sleep(0.02)
        c.get("/api/v1/health")
    assert fake.progress["audio"]["currentTime"] == 210
