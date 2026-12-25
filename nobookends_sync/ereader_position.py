"""Reading positions of e-readers, and what they are in the audiobook and in NoBookEnds.

KOReader and CrossPoint name a position with an XPath such as
``/body/DocFragment[7]/body/div[1]/p[12]/text()[1].34``: the 7th spine item, the
12th paragraph of its first div, the 34th character of that paragraph's first
text node. The rules (checked against CrossPoint's own resolver):

* sibling indices count elements of the same name, names are lowercase without
  their prefix, and a missing index means the first;
* ``text()[n]`` counts non-empty runs of text; elements, comments and processing
  instructions split a run;
* text in head, style, script, title and rp is invisible and not counted.

`BookMap` translates between those, EPUB CFIs, and offsets into a spine item's
``body.textContent``, which is what alignments are written in. `Narration`
translates between such an offset and a time in the audiobook.
"""

from __future__ import annotations

import bisect
import html
import io
import re
import zipfile
from dataclasses import dataclass, field

from lxml import etree

from .epub import SpineDoc, _build_doc, _local, iter_spine

HIDDEN_TAGS = {"head", "style", "script", "title", "rp"}

_FRAGMENT_RE = re.compile(r"^/body/DocFragment(?:\[(\d+)\])?(?:/body(?:\[\d+\])?)?(/.*|\.\d+)?$")
_STEP_RE = re.compile(r"^([A-Za-z_][\w.-]*)(?:\[(\d+)\])?$")
_TEXT_RE = re.compile(r"^text\(\)(?:\[(\d+)\])?$")
_CFI_BRACKETS_RE = re.compile(r"\[(?:\^.|[^\]^])*\]")

Steps = tuple[tuple[str, int], ...]


@dataclass
class Run:
    """A stretch of one text node (a node is more than one stretch when it holds an entity)."""

    doc_start: int      # code point offset into SpineDoc.text
    visible_start: int  # visible characters of the document before it
    steps: Steps        # element path below <body>
    node: int           # n of text()[n]
    node_start: int     # characters of that text node before this run
    text: str


@dataclass
class DocMap:
    doc: SpineDoc
    runs: list[Run] = field(default_factory=list)
    elements: dict[Steps, int] = field(default_factory=dict)    # path -> text offset where it starts
    paragraphs: list[int] = field(default_factory=list)         # text offset of every <p>
    visible: int = 0
    before: int = 0     # visible characters of the book before this document
    _starts: list[int] = field(default_factory=list)
    _nodes: dict[tuple[Steps, int], list[Run]] = field(default_factory=dict)
    _pos: int = 0

    def build(self, body):
        self._walk(body, (), False)
        self._starts = [r.doc_start for r in self.runs]
        for r in self.runs:
            self._nodes.setdefault((r.steps, r.node), []).append(r)

    def _walk(self, el, steps: Steps, hidden: bool):
        hidden = hidden or _local(el.tag) in HIDDEN_TAGS
        self.elements.setdefault(steps, self._pos)
        if steps and steps[-1][0] == "p" and not hidden:
            self.paragraphs.append(self._pos)
        counts: dict[str, int] = {}
        node, node_len, split = 0, 0, True

        def add(text: str | None, in_doc: bool = True):
            nonlocal node, node_len, split
            if not text:
                return
            if not hidden:
                if split:
                    node, node_len, split = node + 1, 0, False
                if in_doc:
                    self.runs.append(Run(self._pos, self.visible, steps, node, node_len, text))
                self.visible += len(text)
                node_len += len(text)
            if in_doc:
                self._pos += len(text)

        add(el.text)
        for child in el:
            if isinstance(child.tag, str):
                name = _local(child.tag)
                counts[name] = counts.get(name, 0) + 1
                self._walk(child, steps + ((name, counts[name]),), hidden)
                split = True
            elif child.tag is etree.Entity:
                # An entity the parser left alone: readers show its character, SpineDoc.text has none
                add(html.unescape(child.text or ""), in_doc=False)
            else:
                split = True
            add(child.tail)

    # ---------------------------------------------------------------- offsets

    def _run_at(self, pos: int) -> int:
        return max(0, bisect.bisect_right(self._starts, pos) - 1)

    def visible_at(self, pos: int) -> int:
        if not self.runs:
            return 0
        r = self.runs[self._run_at(pos)]
        return r.visible_start + min(max(pos - r.doc_start, 0), len(r.text))

    def xpath_at(self, pos: int) -> str:
        """The XPath of the first readable character at or after `pos`."""
        root = f"/body/DocFragment[{self.doc.index + 1}]/body"
        i = self._run_at(pos)
        for r in self.runs[i:]:
            off = max(0, pos - r.doc_start)
            if off >= len(r.text) or not r.text[off:].strip():
                continue
            path = "".join(f"/{name}[{n}]" for name, n in r.steps)
            return f"{root}{path}/text()[{r.node}].{r.node_start + off}"
        return root

    def offset_of(self, rest: str) -> int | None:
        """Text offset of the part of an XPath below the document's <body>."""
        m = re.search(r"\.(\d+)$", rest)
        char = int(m.group(1)) if m else 0
        parts = [p for p in (rest[: m.start()] if m else rest).split("/") if p]
        node = None
        if parts and (t := _TEXT_RE.match(parts[-1])):
            node = int(t.group(1) or 1)
            parts.pop()
        steps = []
        for p in parts:
            s = _STEP_RE.match(p)
            if not s:
                return None
            steps.append((s.group(1).lower(), int(s.group(2) or 1)))
        path = tuple(steps)
        if m is None and node is None and len(path) == 1 and path[0][0] == "p":
            # Older CrossPoint firmware counts paragraphs across the chapter here
            return self.paragraphs[path[0][1] - 1] if 0 < path[0][1] <= len(self.paragraphs) else None
        if path not in self.elements:
            # Some KOReader versions leave an outer wrapper out of the path
            path = next((p for p in self.elements if steps and p[-len(steps):] == tuple(steps)), None)
            if path is None:
                return None
        if node is None:
            return self.elements[path]
        runs = self._nodes.get((path, node))
        if not runs:
            return None
        for r in runs:
            if char <= r.node_start + len(r.text):
                return r.doc_start + max(0, char - r.node_start)
        return runs[-1].doc_start + len(runs[-1].text)

    def code_points(self, utf16: int) -> int:
        """The inverse of SpineDoc.utf16."""
        lo, hi = 0, len(self.doc.text)
        while lo < hi:
            mid = (lo + hi) // 2
            if self.doc.utf16(mid) < utf16:
                lo = mid + 1
            else:
                hi = mid
        return lo


@dataclass(frozen=True)
class Position:
    """A character: spine item (0-based) and code point offset into its body text."""

    spine: int
    offset: int


class BookMap:
    def __init__(self, epub: bytes):
        self.docs: dict[int, DocMap] = {}
        self.total = 0
        self.by_href: dict[str, int] = {}
        with zipfile.ZipFile(io.BytesIO(epub)) as z:
            for doc, data in iter_spine(z):
                body = _build_doc(doc, data)
                doc.finalize()
                m = DocMap(doc, before=self.total)
                if body is not None:
                    m.build(body)
                self.docs[doc.index] = m
                self.by_href.setdefault(doc.href, doc.index)
                self.total += m.visible

    def fraction(self, pos: Position) -> float:
        m = self.docs[pos.spine]
        return (m.before + m.visible_at(pos.offset)) / self.total if self.total else 0.0

    # -------------------------------------------------------------- e-reader

    def from_xpath(self, xpath: str) -> Position | None:
        m = _FRAGMENT_RE.match(xpath or "")
        if not m:
            return None
        doc = self.docs.get(int(m.group(1) or 1) - 1)
        if doc is None:
            return None
        off = doc.offset_of(m.group(2) or "")
        return None if off is None else Position(doc.doc.index, off)

    def to_xpath(self, pos: Position) -> str:
        return self.docs[pos.spine].xpath_at(pos.offset)

    # ------------------------------------------------------------------ CFI

    def to_cfi(self, pos: Position) -> str | None:
        doc = self.docs[pos.spine].doc
        return doc.cfi(pos.offset) if doc.pieces else None

    def from_cfi(self, cfi: str) -> Position | None:
        """The start of a CFI, a point or a range, as epub.js writes them."""
        m = re.match(r"^epubcfi\((.*)\)$", cfi or "")
        if not m:
            return None
        parts = _CFI_BRACKETS_RE.sub("", m.group(1)).split(",")
        path = parts[0] + (parts[1] if len(parts) == 3 else "")
        spine_path, bang, local = path.partition("!")
        steps = re.findall(r"/(\d+)", spine_path)
        if not bang or len(steps) != 2:
            return None
        doc = self.docs.get(int(steps[1]) // 2 - 1)
        if doc is None:
            return None
        local, _, char = local.partition(":")
        local = local.rstrip("/")
        want = int(char) if char.isdigit() else 0
        found = None
        for p in doc.doc.pieces:
            element = _CFI_BRACKETS_RE.sub("", p.path)
            if f"{element}/{p.chunk}" == local:
                size = doc.doc.utf16(p.start + len(p.text)) - doc.doc.utf16(p.start)
                found = doc.code_points(doc.doc.utf16(p.start) + min(max(want - p.chunk_off, 0), size))
                if want <= p.chunk_off + size:
                    break
            elif found is None and (element + "/").startswith(local + "/"):
                found = p.start
                break
        return None if found is None else Position(doc.doc.index, found)


# ------------------------------------------------------------------ audio

# Text this far from any narrated sentence was not narrated (notes, an excerpt
# of another book): it has no time in the audiobook.
MAX_TEXT_GAP = 2000
# Audio this long after the last matched sentence is not that sentence any more
MAX_AUDIO_GAP_SEC = 300.0


class Narration:
    """An alignment as a two-way map between text and time."""

    def __init__(self, segments: list[dict], book: BookMap):
        self.book = book
        self.by_time = [s for s in segments if s.get("href") in book.by_href]
        self._t0 = [s["t0"] for s in self.by_time]
        self.by_text = sorted(self.by_time, key=self._key)
        self._keys = [self._key(s) for s in self.by_text]

    def _key(self, s: dict) -> tuple[int, int]:
        return self.book.by_href[s["href"]], s["textStart"]

    def time_at(self, pos: Position) -> float | None:
        """When the word at `pos` is spoken, or None where nothing is narrated."""
        off = self.book.docs[pos.spine].doc.utf16(pos.offset)
        i = bisect.bisect_right(self._keys, (pos.spine, off)) - 1
        prev = self.by_text[i] if i >= 0 else None
        if prev and self._keys[i][0] == pos.spine and off < prev["textEnd"]:
            words = [w for w in prev.get("words") or [] if prev["textStart"] + w["start"] <= off]
            return words[-1]["t0"] if words else prev["t0"]
        following = self.by_text[i + 1] if i + 1 < len(self.by_text) else None
        if following and self._keys[i + 1][0] == pos.spine and following["textStart"] - off <= MAX_TEXT_GAP:
            return following["t0"]
        if prev and self._keys[i][0] == pos.spine and off - prev["textEnd"] <= MAX_TEXT_GAP:
            return prev["t1"]
        return None

    def position_at(self, seconds: float) -> Position | None:
        """The word being read out at `seconds`, or None before the narration starts and in long gaps."""
        i = bisect.bisect_right(self._t0, seconds) - 1
        if i < 0 or seconds - self.by_time[i]["t1"] > MAX_AUDIO_GAP_SEC:
            return None
        s = self.by_time[i]
        words = [w for w in s.get("words") or [] if w["t0"] <= seconds]
        off = s["textStart"] + (words[-1]["start"] if words else 0)
        spine = self.book.by_href[s["href"]]
        return Position(spine, self.book.docs[spine].code_points(off))
