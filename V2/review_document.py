"""Local extraction with stable page/line identifiers and explicit manual-review exits."""

import re
import threading
from collections import Counter

import pymupdf
from pydantic import BaseModel, ConfigDict


class ReviewPaused(Exception):
    """A fixed, candidate-free message that can be shown to the caller."""

    def __init__(self, message, status="human_review"):
        super().__init__(message)
        self.status = status


class Document(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    lines: dict[str, str]
    github: list[str]
    ocr_pages: int


PARSER_VERSION = f"lines-2-eng/pymupdf-{pymupdf.VersionBind}"
PDF_LOCK = threading.Lock()  # PyMuPDF documents cannot be accessed concurrently in threads.
MAX_BYTES = 10 * 1024 * 1024
GITHUB = re.compile(
    r"(?<![\w./@-])(?:https?://)?(?:www\.)?github\.com/([a-z\d-]{1,39}"
    r"(?:/[a-z\d_.~%/-]+)?)(?=[?#\s.,;)\]]|$)(?:[?#][^\s<>]*)?", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}")
PHONE = re.compile(r"(?i)\b(?:phone|mobile|tel(?:ephone)?)\s*[:.]?\s*\+?\d[\d ().-]{6,}\d")
BARE_PHONE = re.compile(r"^\s*\+?[\d ().-]{9,}\s*$")
UNRELIABLE = "Document extraction needs human review. Check the original file."


def pdf_pages(data):
    pages, links, ocr_pages = [], [], 0
    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        if pdf.needs_pass or not 0 < len(pdf) <= 60:
            raise ReviewPaused(UNRELIABLE)
        for page in pdf:
            if page.rect.get_area() > 2_000_000:
                raise ReviewPaused(UNRELIABLE)
            for link in page.get_links():
                uri = link.get("uri", "")
                match = GITHUB.fullmatch(uri)
                if match:
                    links.append(match[1].rstrip(".,/"))
            # Ignore-text rendering, transparent and white glyphs can expose
            # claims that a reviewer cannot see on the rendered page.
            spans = page.get_texttrace()
            hidden = any(s["type"] == 3 or s["opacity"] < 0.1 or
                         all(c > 0.96 for c in s["color"]) for s in spans)
            blocks = page.get_text("blocks", sort=True)
            rows = [line for block in blocks if block[6] == 0 for line in block[4].splitlines()]
            # A scanned page can have a selectable footer or heading.
            image_area = sum((pymupdf.Rect(i["bbox"]) & page.rect).get_area()
                             for i in page.get_image_info())
            scanned = image_area > 0.4 * page.rect.get_area()
            if hidden and not scanned:
                raise ReviewPaused(UNRELIABLE)
            if not any(line.strip() for line in rows) or image_area > 0:
                tp = page.get_textpage_ocr(language="eng", dpi=200, full=True)
                visible = page.get_text("blocks", textpage=tp, sort=True)
                rendered = [line for b in visible if b[6] == 0 for line in b[4].splitlines()]
                native_words = Counter(re.findall(r"\w+", " ".join(rows).casefold()))
                visible_words = Counter(re.findall(r"\w+", " ".join(rendered).casefold()))
                if native_words - visible_words:
                    raise ReviewPaused(UNRELIABLE)
                rows = rendered
                ocr_pages += 1
            if not any(re.search(r"\w", line) for line in rows):
                raise ReviewPaused(UNRELIABLE)
            pages.append(rows)
    return pages, links, ocr_pages


def parse_document(data: bytes, mime: str) -> Document:
    if not data or len(data) > MAX_BYTES:
        raise ReviewPaused("Supply one non-empty document of at most 10 MiB.")
    try:
        if mime == "application/pdf":
            with PDF_LOCK:
                pages, github, ocr_pages = pdf_pages(data)
        elif mime == "text/plain":
            pages, github, ocr_pages = [data.decode("utf-8-sig").splitlines()], [], 0
        else:
            raise ReviewPaused("Supply a PDF or UTF-8 plain text résumé.")
    except (ValueError, RuntimeError, OSError, pymupdf.FileDataError) as error:
        raise ReviewPaused(UNRELIABLE) from error

    if sum(len(line) for page in pages for line in page) > 100_000:
        raise ReviewPaused("The complete document exceeds the review length limit.")
    headers = Counter(page[0].strip() for page in pages if page)
    lines = {}
    for page_number, page in enumerate(pages, 1):
        for number, original in enumerate(page, 1):
            if len(original) > 8192 or "\ufffd" in original or any(ord(c) < 32 and c != "\t" for c in original):
                raise ReviewPaused(UNRELIABLE)
            github.extend(m[1].rstrip(".,/") for m in GITHUB.finditer(original))
            if page_number > 1 and number == 1 and headers[original.strip()] > 1:
                continue
            line = PHONE.sub("", GITHUB.sub("", original)).strip()
            if "@" in line:
                line = EMAIL.sub("", line).strip()
            if line and not (BARE_PHONE.fullmatch(line) and sum(c.isdigit() for c in line) >= 10
                             and not re.search(r"\b(?:19|20)\d{2}\b", line)):
                lines[f"p{page_number}-l{number}"] = line
    if not lines or sum(len(k) + len(v) for k, v in lines.items()) > 90000:
        raise ReviewPaused("The complete document needs manual review due to its length or extraction quality.")
    return Document(lines=lines, github=sorted(set(github)), ocr_pages=ocr_pages)
