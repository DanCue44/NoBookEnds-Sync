"""Position conversion. The expected XPaths are the ones CrossPoint's own resolver tests expect."""

import io
import zipfile

import pytest

from nobookends_sync.ereader_position import BookMap, Narration, Position

NESTED = ("<div><section><p>Alpha bravo</p><p>Second <em>nested</em> tail</p></section></div>")
KINDLE = ('\n<p id="filepos1" class="calibre1"></p>\n'
          '<div class="calibre8"><span class="calibre9">3</span></div><div class="calibre10"> </div>\n'
          '<div class="calibre12"><span class="calibre6"><span class="bold">She drove</span> back to D.C.</span></div>\n'
          '<div class="calibre19"><span class="calibre6">\u201cWho?\u201d</span></div>\n')
DTD = '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" "http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">'
ROOT = "/body/DocFragment[1]/body"


def epub(*bodies: str, doctype: str = "") -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("META-INF/container.xml", '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="c.opf"/></rootfiles></container>')
        items = "".join(f'<item id="d{i}" href="d{i}.xhtml" media-type="application/xhtml+xml"/>'
                        for i in range(len(bodies)))
        refs = "".join(f'<itemref idref="d{i}"/>' for i in range(len(bodies)))
        z.writestr("c.opf", f'<package xmlns="http://www.idpf.org/2007/opf"><metadata/><manifest>{items}</manifest>'
                            f"<spine>{refs}</spine></package>")
        for i, body in enumerate(bodies):
            z.writestr(f"d{i}.xhtml", f'{doctype}<html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title>'
                                      f"</head><body>{body}</body></html>")
    return out.getvalue()


def one(body: str, **kw):
    book = BookMap(epub(body, **kw))
    return book, book.docs[0]


@pytest.mark.parametrize("body,visible,expected", [
    (NESTED, 6, "/div[1]/section[1]/p[1]/text()[1].6"),
    (NESTED, 26, "/div[1]/section[1]/p[2]/text()[2].2"),
    (NESTED, 0, "/div[1]/section[1]/p[1]/text()[1].0"),
    ("<p><RP><span>hidden</span></RP>Visible text</p>", 0, "/p[1]/text()[1].0"),
    ("<p>before<!--comment-->after</p>", 6, "/p[1]/text()[2].0"),
    ("<p>before<!--comment-->after</p>", 7, "/p[1]/text()[2].1"),
    ("<p>before<?marker?>after</p>", 7, "/p[1]/text()[2].1"),
    ("<p><!--comment-->text</p>", 0, "/p[1]/text()[1].0"),
    (KINDLE, 1, "/div[1]/span[1]/text()[1].0"),
    (KINDLE, 2, "/div[1]/span[1]/text()[1].0"),
    (KINDLE, 3, "/div[3]/span[1]/span[1]/text()[1].0"),
    (KINDLE, 5, "/div[3]/span[1]/span[1]/text()[1].0"),
    (KINDLE, 20, "/div[3]/span[1]/text()[1].6"),
    (KINDLE, 28, "/div[4]/span[1]/text()[1].0"),
    ("Hello world", 6, "/text()[1].6"),
    ("<p>a</p>\nHello", 2, "/text()[1].1"),
    ("<p>one</p><P>two</P><p>three</p>", 3, "/p[2]/text()[1].0"),
])
def test_writes_the_xpath_crosspoint_writes(body, visible, expected):
    book, doc = one(body)
    # by visible offset, as the reader counts
    pos = next(p for p in range(len(doc.doc.text) + 1) if doc.visible_at(p) >= visible
               and any(r.doc_start <= p < r.doc_start + len(r.text) for r in doc.runs))
    assert book.to_xpath(Position(0, pos)) == ROOT + expected


@pytest.mark.parametrize("body,xpath,visible", [
    ("<p>zero</p><ul><li>a</li><li>bb</li></ul>", "/ul[1]/li[2]/text()[1].1", 6),
    ("<p>zero</p><ul><li>a</li><li>bb</li></ul>", "/ul/li[2]/text().1", 6),
    ("<div><p>first</p><p>second</p></div>", "/p[2]/text()[1].3", 8),
    ("lead<p>one</p><p>two</p>", "/text()[1].2", 2),
    ("<div><p>one</p><p>two</p></div><div><p>three</p><p>four</p></div>", "/div[2]/p[2].0", 11),
    ("<div><p>one</p><p>two</p></div><div><p>three</p><p>four</p></div>", "/div[2]/p[2]", 11),
    ("<div><p>one</p><p>two</p></div><div><p>three</p><p>four</p></div>", "/p[3]", 6),
    ("<ul><li>one</li><li>two</li></ul>", "/ul[1]/li[2].0", 3),
    ("<p>only</p>", "", 0),
    ("<p>only</p>", ".0", 0),
])
def test_reads_xpaths_like_crosspoint(body, xpath, visible):
    book, doc = one(body)
    for root in ("/body/DocFragment[1]/body", "/body/DocFragment[1]/body[1]"):
        pos = book.from_xpath(root + xpath)
        assert pos and doc.visible_at(pos.offset) == visible


@pytest.mark.parametrize("xpath", [
    "/body/DocFragment[1]/body/p[3]/text()[1].0", "/body/DocFragment[9]/body/p[1].0", "/body/p[1]", "", "12",
    "/body/DocFragment[1]/body/p[1]/text()[4].0", "/body/DocFragment[0]/body", "/body/DocFragment[1]/body/../x",
])
def test_unknown_places_are_not_guessed(xpath):
    assert one("<p>only</p>")[0].from_xpath(xpath) is None


@pytest.mark.parametrize("body,doctype", [
    (NESTED, ""), (KINDLE, ""),
    ("<p><rp>(</rp>Base<rp>)</rp> after</p>", ""),
    ("<ul><li>one</li><li>two <b>bold</b> end</li></ul><p>tail</p>", ""),
    ("<p>a&nbsp;b &#233; &amp;\r\nc&zzz;d</p>", DTD),
    ('<p><a id="start"/>Hello <a id="mid"/>world</p>', ""),
    ("<p>a<!-- x > y -->b e<?pi > ?>f \U0001F407 rabbit</p>", ""),
])
def test_every_character_round_trips(body, doctype):
    book, doc = one(body, doctype=doctype)
    for p, ch in enumerate(doc.doc.text):
        if ch.isspace() or not any(r.doc_start <= p < r.doc_start + len(r.text) for r in doc.runs):
            continue
        assert book.from_xpath(book.to_xpath(Position(0, p))) == Position(0, p)
        assert book.from_cfi(book.to_cfi(Position(0, p))) == Position(0, p)


def test_entities_count_for_the_reader_but_not_for_the_alignment():
    book, doc = one("<p>a&nbsp;b&zzz;c</p>", doctype=DTD)
    assert doc.doc.text.replace("\u00a0", "") == "abc"
    c = doc.doc.text.index("c")
    assert book.to_xpath(Position(0, c)) == ROOT + "/p[1]/text()[1].8"


def test_whole_book_round_trip(epub_path):
    book = BookMap(epub_path.read_bytes())
    last = 0.0
    for i, m in sorted(book.docs.items()):
        for r in m.runs:
            p = r.doc_start + len(r.text) - len(r.text.lstrip())
            if not r.text.strip():
                continue
            pos = Position(i, p)
            assert book.from_xpath(book.to_xpath(pos)) == pos
            assert book.from_cfi(book.to_cfi(pos)) == pos
            assert last <= book.fraction(pos) <= 1
            last = book.fraction(pos)
    # the nav document is spine item 0 and has no place of its own, but it counts
    assert min(book.docs) == 1 and book.to_xpath(Position(1, 0)).startswith("/body/DocFragment[2]/")


def test_range_and_element_cfis():
    book, doc = one("<h1>Title</h1><p>Alpha <em>bravo</em></p>")
    bravo = doc.doc.text.index("bravo")
    base = book.docs[0].doc.spine_path
    assert book.from_cfi(f"epubcfi({base}!/4/4/2,/1:0,/1:5)") == Position(0, bravo)
    assert book.from_cfi(f"epubcfi({base}!/4/4[p^]1]/1:3)") == Position(0, doc.doc.text.index("Alpha") + 3)
    assert book.from_cfi(f"epubcfi({base}!/4/4)") == Position(0, doc.doc.text.index("Alpha"))
    for bad in ("", "12", "epubcfi(/6/2)", "epubcfi(/6/99!/4/2/1:0)", "epubcfi(garbage"):
        assert book.from_cfi(bad) is None


def _segment(doc, sentence, t0, t1):
    start = doc.doc.text.index(sentence)
    words, at = [], 0
    parts = sentence.split(" ")
    step = (t1 - t0) / len(parts)
    for i, w in enumerate(parts):
        words.append({"t0": t0 + i * step, "t1": t0 + (i + 1) * step, "start": at, "end": at + len(w)})
        at += len(w) + 1
    u = doc.doc.utf16
    return {"t0": t0, "t1": t1, "href": doc.doc.href, "text": sentence, "words": words,
            "textStart": u(start), "textEnd": u(start + len(sentence))}


def test_narration_maps_words_to_time_and_back():
    book = BookMap(epub("<p>Front matter</p>", "<p>\U0001F407 One two three.</p><p>Skipped.</p><p>Four five six.</p>",
                        "<p>" + "x " * 3000 + "</p>"))
    doc = book.docs[1]
    n = Narration([_segment(doc, "One two three.", 10, 13), _segment(doc, "Four five six.", 20, 23)], book)
    at = lambda word: Position(1, doc.doc.text.index(word))  # noqa: E731
    assert n.time_at(at("two")) == 11
    assert n.time_at(at("Skipped")) == 20       # the next narrated sentence
    assert n.time_at(at("six")) == 22
    assert n.time_at(Position(0, 0)) is None and n.time_at(Position(2, 4000)) is None
    assert n.position_at(12.5) == at("three")
    assert n.position_at(15) == at("three") and n.position_at(21.1) == at("five")
    assert n.position_at(5) is None and n.position_at(5000) is None
