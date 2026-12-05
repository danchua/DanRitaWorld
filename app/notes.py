import html
import uuid
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from .auth import current_user
from .db import DATA_DIR, get_db
from .models import Note, User

router = APIRouter(prefix="/admin/notes")

NOTES_UPLOAD_DIR = DATA_DIR / "uploads" / "notes"
NOTES_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
MAX_NOTE_IMAGE_BYTES = 15 * 1024 * 1024  # 15 MB

ALLOWED_TAGS = {
    "p", "br", "div", "span", "b", "strong", "i", "em", "u",
    "ul", "ol", "li", "h2", "h3", "code", "pre", "blockquote", "img",
}
VOID_TAGS = {"br", "img"}


class _NoteHTMLSanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in ("script", "style", "iframe", "object"):
            self._skip_depth += 1
            return
        if self._skip_depth or tag not in ALLOWED_TAGS:
            return
        if tag == "img":
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            src = attr_map.get("src", "").strip()
            if not src.startswith("/uploads/notes/"):
                return
            alt = html.escape(attr_map.get("alt", "Pasted image")[:200], quote=True)
            safe_src = html.escape(src, quote=True)
            self.out.append(f'<img src="{safe_src}" alt="{alt}" class="note-img">')
            return
        self.out.append(f"<{tag}>")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("script", "style", "iframe", "object"):
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if self._skip_depth or tag not in ALLOWED_TAGS or tag in VOID_TAGS:
            return
        self.out.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        self.out.append(html.escape(data))


def sanitize_note_html(raw_html: str) -> str:
    parser = _NoteHTMLSanitizer()
    parser.feed(raw_html or "")
    parser.close()
    return "".join(parser.out).strip()


@router.post("/upload-image")
async def upload_note_image(
    file: UploadFile = File(...),
    user: User | None = Depends(current_user),
):
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")

    ext = Path(file.filename or "paste.png").suffix.lower()
    is_image_mime = (file.content_type or "").startswith("image/")
    if ext not in ALLOWED_EXTENSIONS and not is_image_mime:
        raise HTTPException(status_code=400, detail="Only image files are supported.")
    if ext not in ALLOWED_EXTENSIONS:
        ext = ".png"

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty image.")
    if len(content) > MAX_NOTE_IMAGE_BYTES:
        raise HTTPException(status_code=400, detail="Image exceeds 15 MB limit.")

    NOTES_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    stored_name = f"{uuid.uuid4().hex}{ext}"
    (NOTES_UPLOAD_DIR / stored_name).write_bytes(content)
    return {"url": f"/uploads/notes/{stored_name}"}


@router.post("")
def create_note(
    title: str = Form(""),
    content_html: str = Form(""),
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    clean_html = sanitize_note_html(content_html)
    clean_title = title.strip()[:200] or "Untitled Note"
    if not clean_html:
        return RedirectResponse(
            "/admin?error=Note+content+cannot+be+empty.#notes", status_code=303
        )
    now = datetime.now(timezone.utc)
    db.add(
        Note(
            title=clean_title,
            content_html=clean_html,
            created_by_id=user.id,
            created_at=now,
            updated_at=now,
        )
    )
    db.commit()
    return RedirectResponse("/admin?notice=Note+saved.#notes", status_code=303)


@router.post("/{note_id}/update")
def update_note(
    note_id: int,
    title: str = Form(""),
    content_html: str = Form(""),
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    note = db.get(Note, note_id)
    if not note:
        return RedirectResponse("/admin?error=Note+not+found.#notes", status_code=303)
    clean_html = sanitize_note_html(content_html)
    if not clean_html:
        return RedirectResponse(
            "/admin?error=Note+content+cannot+be+empty.#notes", status_code=303
        )
    note.title = title.strip()[:200] or "Untitled Note"
    note.content_html = clean_html
    note.updated_at = datetime.now(timezone.utc)
    db.commit()
    return RedirectResponse("/admin?notice=Note+updated.#notes", status_code=303)


@router.post("/{note_id}/delete")
def delete_note(
    note_id: int,
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    note = db.get(Note, note_id)
    if note:
        db.delete(note)
        db.commit()
    return RedirectResponse("/admin?notice=Note+deleted.#notes", status_code=303)
