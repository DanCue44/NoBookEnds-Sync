"""The e-reader's book catalog and its weekly limit, on the stand-in Audiobookshelf of test_ereader."""

import hashlib
import xml.etree.ElementTree as ET

import pytest

from nobookends_sync import ereader_books as eb
from tests.test_ereader import EPUB, OTHER_EPUB, FakeAbs, env, make  # noqa: F401  fixtures

ATOM = "{http://www.w3.org/2005/Atom}"
DAY = 86_400_000


@pytest.fixture
def shop(make):  # noqa: F811
    client, s, fake = make
    fake.epubs["third"] = b"PK\x03\x04third"
    names = {"ebook": ("The Story", "A. Writer"), "other": ("Émile & Co", "Zoe Ng"), "third": ("A Third One", "Bo Li")}
    plain_item = fake.item

    def item(item_id, expanded):
        d = plain_item(item_id, expanded)
        if item_id in names:
            d["media"]["metadata"] = {"title": names[item_id][0], "authorName": names[item_id][1]}
        d["addedAt"] = {"ebook": 1, "other": 2, "third": 3}.get(item_id, 0)
        return d

    fake.item = item
    call = FakeAbs.__call__

    def serve(req):
        r = call(fake, req)
        if req.url.path == "/api/libraries/lib/items" and r.status_code == 200:
            ids = [i for i in ("audio", "ebook", "other", "third") if i not in fake.hidden]
            return type(r)(200, json={"results": [item(i, False) for i in ids]})
        return r

    fake.serve = serve
    with client(ereader_books_per_week=2) as c:
        yield c, s, fake


@pytest.fixture(autouse=True)
def through_serve(monkeypatch):
    original = FakeAbs.__call__

    def routed(self, req):
        serve = self.__dict__.get("serve")
        if serve and not self.__dict__.get("inside"):
            self.inside = True
            try:
                return serve(req)
            finally:
                self.inside = False
        return original(self, req)

    monkeypatch.setattr(FakeAbs, "__call__", routed)


def login(c):
    r = c.post("/api/v1/ereader/connect", json={"username": "alice", "password": "right"}).json()
    return r["username"], r["password"]


def feed(c, auth, query=""):
    r = c.get(f"/opds{query}", auth=auth)
    assert r.status_code == 200, r.text
    root = ET.fromstring(r.text)
    return root.findtext(f"{ATOM}title"), {
        e.findtext(f"{ATOM}title"): e.find(f"{ATOM}link").get("href") for e in root.findall(f"{ATOM}entry")}


def test_off_unless_a_number_is_set(env):  # noqa: F811
    c, *_ = env
    assert c.get("/opds").status_code == 404
    assert c.get("/api/v1/capabilities").json()["ereaderBooksPerWeek"] == 0


def test_needs_the_readers_sign_in(shop):
    c, _, _ = shop
    r = c.get("/opds")
    assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Basic ")
    name, password = login(c)
    assert c.get("/opds", auth=(name, "wrong")).status_code == 401
    assert c.get("/opds", headers={"Authorization": "Basic %%%"}).status_code == 401
    assert c.get("/opds?book=ebook", auth=("alice", "right")).status_code == 401   # not the Audiobookshelf password
    assert c.get("/opds/", auth=(name.capitalize(), password.capitalize())).status_code == 200


def test_browse_and_search(shop):
    c, _, fake = shop
    auth = login(c)
    _, start = feed(c, auth)
    assert list(start) == ["Newest (2 left this week)", "By title", "By author"]
    title, newest = feed(c, auth, start["Newest (2 left this week)"])
    assert title == "Newest: 2 new books left this week"
    assert list(newest) == ["A Third One", "Émile & Co", "The Story"]    # no audiobook
    assert list(feed(c, auth, "?list=title")[1]) == ["E (1)", "S (1)", "T (1)"]
    by_author = feed(c, auth, "?list=author")[1]
    assert list(by_author) == ["L (1)", "N (1)", "W (1)"]
    assert list(feed(c, auth, by_author["N (1)"])[1]) == ["Émile & Co"]
    assert list(feed(c, auth, "?q=emile%20NG")[1]) == ["Émile & Co"]
    fake.listen(100)    # the audiobook of The Story
    assert "In progress" in feed(c, auth)[1]
    assert "The Story" in feed(c, auth, "?list=reading")[1]


def test_pages(shop, monkeypatch):
    c, _, _ = shop
    monkeypatch.setattr(eb, "PAGE_SIZE", 2)
    auth = login(c)
    root = ET.fromstring(c.get("/opds?list=new", auth=auth).text)
    links = {link.get("rel"): link.get("href") for link in root.findall(f"{ATOM}link")}
    assert "previous" not in links
    assert list(feed(c, auth, links["next"])[1]) == ["The Story"]
    assert list(feed(c, auth, "?list=new&page=99")[1]) == ["The Story"]
    assert len(feed(c, auth, "?list=new&page=x")[1]) == 2


def test_two_new_books_a_week_and_the_same_book_again_is_free(shop):
    c, _, fake = shop
    auth = login(c)
    href = feed(c, auth, "?list=new")[1]["The Story"]
    assert c.head(f"/opds{href}", auth=auth).status_code == 200     # asking for the name takes nothing
    r = c.get(f"/opds{href}", auth=auth)
    assert r.content == EPUB and r.headers["content-type"] == "application/epub+zip"
    assert 'filename="A. Writer - The Story.epub"' in r.headers["content-disposition"]
    assert "Newest (1 left this week)" in feed(c, auth)[1]
    for _ in range(3):
        assert c.get("/opds?book=ebook", auth=auth).status_code == 200
    fake.clock += DAY
    assert c.get("/opds?book=other", auth=auth).content == OTHER_EPUB
    assert c.get("/opds?book=third", auth=auth).status_code == 403

    # The lists say when the next one is, and only offer what is theirs
    _, start = feed(c, auth)
    assert len(start) == 2 and "Your books (2)" in start and next(iter(start)).startswith("No new books until ")
    assert feed(c, auth, "?q=third")[1].keys() == start.keys()
    assert list(feed(c, auth, start["Your books (2)"])[1]) == ["Émile & Co", "The Story"]
    assert c.get("/opds?book=ebook", auth=auth).content == EPUB

    # Connecting again is no way around it
    auth = login(c)
    assert c.get("/opds?book=third", auth=auth).status_code == 403
    c.post("/api/v1/ereader/disconnect", json={"username": "alice", "password": "right"})
    fake.refresh = "r0"
    auth = login(c)
    assert c.get("/opds?book=third", auth=auth).status_code == 403

    fake.clock += 6 * DAY + 60_000      # a week after the first one
    assert "Newest (1 left this week)" in feed(c, auth)[1]
    assert c.get("/opds?book=third", auth=auth).status_code == 200


def test_a_book_that_did_not_come_does_not_count(shop):
    c, _, fake = shop
    auth = login(c)
    feed(c, auth)
    serve = fake.serve
    fake.serve = lambda req: type(serve(req))(500) if req.url.path.endswith("/ebook") else serve(req)
    assert c.get("/opds?book=ebook", auth=auth).status_code == 502
    fake.serve = serve
    assert "Newest (2 left this week)" in feed(c, auth)[1]


def test_only_books_the_user_may_see(shop):
    c, _, fake = shop
    fake.hidden = {"other"}
    auth = login(c)
    assert "Émile & Co" not in feed(c, auth, "?list=new")[1]
    assert c.get("/opds?book=other", auth=auth).status_code == 404
    assert c.get("/opds?book=audio", auth=auth).status_code == 404


def test_two_at_once_cannot_both_take_the_last_one(shop):
    from concurrent.futures import ThreadPoolExecutor

    from nobookends_sync.db import DB
    _, s, _ = shop
    db = DB(s.db_path)
    with ThreadPoolExecutor(8) as pool:
        got = list(pool.map(lambda i: db.er_take_book("u9", f"b{i}", 2, 0), range(16)))
    assert got.count(True) == 2 and got.count(None) == 14


def test_the_downloaded_file_syncs(shop):
    c, _, _ = shop
    name, password = login(c)
    data = c.get("/opds?book=ebook", auth=(name, password)).content
    from nobookends_sync.ereader import partial_md5
    h = {"x-auth-user": name, "x-auth-key": hashlib.md5(password.encode()).hexdigest()}
    assert c.get(f"/kosync/syncs/progress/{partial_md5(data)}", headers=h).status_code == 200
