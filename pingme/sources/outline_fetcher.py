"""Course outlines: find candidate files on a Moodle course page, download, extract text."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from pingme.sources.errors import SourceError

# Matched against the file name with spaces and punctuation removed. Includes
# misspellings seen on real course pages ("F26Ouline").
OUTLINE_NAME = re.compile(
    r"out?l[iy]?ne|ouline|otline|syll?ab|courseinfo|courseplan|coursedescription",
    re.IGNORECASE,
)
RESOURCE_LINK = 'a[href*="/mod/resource/view.php"], a[href*="/pluginfile.php"]'
MAX_CHARS = 60_000


@dataclass(frozen=True)
class OutlineCandidate:
    name: str
    url: str


def course_files(course_html: str, base_url: str) -> list[OutlineCandidate]:
    """Every file resource on a course page, in page order."""
    soup = BeautifulSoup(course_html, "html.parser")
    found: dict[str, OutlineCandidate] = {}
    for link in soup.select(RESOURCE_LINK):
        name = re.sub(r"\s+", " ", link.get_text(" ", strip=True))
        name = re.sub(r"\s+(File|PDF|Word document)$", "", name).strip()
        url = urljoin(base_url, link.get("href", ""))
        if name and url not in found:
            found[url] = OutlineCandidate(name, url)
    return list(found.values())


def looks_like_outline(name: str) -> bool:
    return bool(OUTLINE_NAME.search(re.sub(r"[\W_]+", "", name)))


def find_outline_candidates(course_html: str, base_url: str) -> list[OutlineCandidate]:
    return [f for f in course_files(course_html, base_url) if looks_like_outline(f.name)]


def safe_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "outline"


def download_outline(browser, candidate: OutlineCandidate, dest_dir: Path) -> Path:
    """Download through the logged-in browser context (shares the session cookies)."""
    response = browser.context.request.get(candidate.url)
    if not response.ok:
        raise SourceError(
            "moodle", f"could not download '{candidate.name}' (HTTP {response.status})"
        )
    ctype = response.headers.get("content-type", "")
    disposition = response.headers.get("content-disposition", "")
    match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', disposition)
    filename = match.group(1) if match else candidate.name
    if "." not in filename:
        filename += ".pdf" if "pdf" in ctype else ".docx" if "word" in ctype else ".html"
    dest_dir.mkdir(parents=True, exist_ok=True)
    path = dest_dir / safe_filename(filename)
    path.write_bytes(response.body())
    return path


def extract_text(path: Path) -> str:
    """Plain text from a PDF, DOCX, or text/HTML outline."""
    suffix = path.suffix.lower()
    try:
        if suffix == ".pdf":
            from pypdf import PdfReader

            text = "\n".join(page.extract_text() or "" for page in PdfReader(str(path)).pages)
        elif suffix == ".docx":
            import docx

            document = docx.Document(str(path))
            parts = [p.text for p in document.paragraphs]
            for table in document.tables:
                for row in table.rows:
                    parts.append(" | ".join(cell.text.strip() for cell in row.cells))
            text = "\n".join(parts)
        elif suffix in {".html", ".htm"}:
            text = BeautifulSoup(
                path.read_text(encoding="utf-8", errors="replace"), "html.parser"
            ).get_text("\n")
        else:
            text = path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        raise SourceError("moodle", f"could not read {path.name} ({type(exc).__name__})") from None
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        raise SourceError("moodle", f"{path.name} contains no extractable text (scanned PDF?)")
    return text[:MAX_CHARS]
