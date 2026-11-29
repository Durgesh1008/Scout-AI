import logging
import re
from pathlib import Path
from typing import Optional
import pymupdf
import requests
from docx import Document

from app.config import settings, ROOT

logger = logging.getLogger(__name__)

SUPPORTED = {".pdf", ".docx", ".txt"}


def extract_google_drive_file_id(url: str) -> Optional[str]:
    """Extract file ID from various Google Drive URL formats."""
    if not url:
        return None
    patterns = [
        r"/file/d/([a-zA-Z0-9_-]+)",
        r"id=([a-zA-Z0-9_-]+)",
        r"/d/([a-zA-Z0-9_-]+)"
    ]
    for pat in patterns:
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return None


def download_google_drive_resume(drive_url: Optional[str] = None, destination: Optional[Path] = None) -> Optional[Path]:
    """
    Download or sync resume PDF directly from a shareable Google Drive link in real-time.
    Supports standard shareable links and handles virus scan confirmations.
    """
    url = drive_url or getattr(settings, "resume_drive_url", "")
    if not url:
        logger.warning("No Google Drive resume URL provided or configured.")
        return None

    file_id = extract_google_drive_file_id(url)
    if not file_id:
        logger.warning(f"Could not extract Google Drive file ID from URL: {url}")
        return None

    dest = destination or (ROOT / "data" / "resume.pdf")
    dest.parent.mkdir(parents=True, exist_ok=True)

    download_url = f"https://drive.google.com/uc?export=download&id={file_id}"
    try:
        session = requests.Session()
        res = session.get(download_url, allow_redirects=True, timeout=25)
        res.raise_for_status()

        # Handle virus scan warning page if triggered for larger files
        if "confirm=" in res.text:
            token_match = re.search(r"confirm=([0-9A-Za-z_]+)", res.text)
            if token_match:
                confirm_url = f"{download_url}&confirm={token_match.group(1)}"
                res = session.get(confirm_url, allow_redirects=True, timeout=25)
                res.raise_for_status()

        content = res.content
        if not content:
            logger.warning("Downloaded empty content from Google Drive link.")
            return None

        # Verify PDF or DOCX binary signature
        if content.startswith(b"%PDF") or content.startswith(b"PK"):
            dest.write_bytes(content)
            logger.info(f"Successfully downloaded Google Drive resume ({len(content)} bytes) to {dest}")

            # Also mirror to app/Resume/CV-Durgesh.pdf if directory exists
            mirror = ROOT / "app" / "Resume" / "CV-Durgesh.pdf"
            try:
                mirror.parent.mkdir(parents=True, exist_ok=True)
                mirror.write_bytes(content)
            except Exception:
                pass

            return dest
        else:
            logger.warning(f"Google Drive response did not match PDF/DOCX header. Content start: {content[:100]}")
            return None

    except Exception as e:
        logger.error(f"Failed to download resume from Google Drive ({url}): {e}")
        return None


def extract_resume_text(path: str) -> str:
    """
    Extract readable text from PDF, DOCX, or TXT.
    Automatically downloads and syncs from Google Drive if path is a URL
    or if local file is missing and RESUME_DRIVE_URL is configured.
    """
    # 1. If path is a remote URL or Google Drive link, download first
    if path and (path.startswith("http://") or path.startswith("https://")):
        downloaded = download_google_drive_resume(drive_url=path)
        if downloaded and downloaded.exists():
            file = downloaded
        else:
            raise FileNotFoundError(f"Could not download resume from URL: {path}")
    else:
        file = Path(path) if path else (ROOT / "data" / "resume.pdf")

        # 2. If file missing locally, attempt auto-download via configured Google Drive URL
        if not file.exists():
            drive_url = getattr(settings, "resume_drive_url", "")
            if drive_url:
                logger.info(f"Local resume missing at {file}. Attempting sync from Google Drive: {drive_url}")
                downloaded = download_google_drive_resume(drive_url)
                if downloaded and downloaded.exists():
                    file = downloaded

    if not file.exists():
        raise FileNotFoundError(f"Resume not found: {file}. Configure RESUME_DRIVE_URL or upload a PDF, DOCX, or TXT.")

    suffix = file.suffix.lower()
    if suffix == ".pdf":
        with pymupdf.open(file) as pdf:
            text = "\n".join(page.get_text() for page in pdf)
    elif suffix == ".docx":
        doc = Document(file)
        text = "\n".join(p.text for p in doc.paragraphs)
    elif suffix == ".txt":
        text = file.read_text(encoding="utf-8", errors="ignore")
    else:
        raise ValueError("Only PDF, DOCX, and TXT resumes are supported.")

    if not text.strip():
        raise ValueError("No readable text found. If this is a scanned PDF, run OCR before uploading.")

    return text[:30000]
