import hashlib
import html
import json
import uuid
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from .auth import current_slideshow_user, current_user
from .db import DATA_DIR, get_db
from .models import Slide, User
from .templating import templates

router = APIRouter()

SLIDES_UPLOAD_DIR = DATA_DIR / "uploads" / "slides"
SLIDES_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg"}
MAX_SLIDE_IMAGE_BYTES = 20 * 1024 * 1024  # 20 MB

ALLOWED_BG_COLORS = {
    "#0f1021",  # Midnight Dark
    "#0b1e38",  # Deep Navy
    "#1e1030",  # Royal Plum
    "#0d261f",  # Deep Forest
    "#1c1917",  # Warm Charcoal
    "#f8fafc",  # Clean Light
}

ALLOWED_TAGS = {
    "p", "br", "div", "span", "b", "strong", "i", "em", "u",
    "ul", "ol", "li", "h1", "h2", "h3", "code", "pre", "blockquote", "img",
}
VOID_TAGS = {"br", "img"}

ALLOWED_FONT_FAMILIES = {
    "inter": "'Inter', sans-serif",
    "arial": "Arial, Helvetica, sans-serif",
    "verdana": "Verdana, Geneva, sans-serif",
    "georgia": "Georgia, serif",
    "times new roman": "'Times New Roman', Times, serif",
    "merriweather": "'Merriweather', Georgia, serif",
    "playfair display": "'Playfair Display', Georgia, serif",
    "courier new": "'Courier New', Courier, monospace",
}


def _sanitize_style(raw_style: str) -> str:
    kept: list[str] = []
    for part in (raw_style or "").split(";"):
        k, sep, v = part.partition(":")
        if not sep:
            continue
        prop = k.strip().lower()
        val = v.strip()
        if prop == "text-align" and val.lower() in ("left", "center", "right"):
            kept.append(f"text-align:{val.lower()}")
        elif prop == "font-family":
            primary = val.split(",")[0].strip().strip("'\"").lower()
            if primary in ALLOWED_FONT_FAMILIES:
                kept.append(f"font-family:{ALLOWED_FONT_FAMILIES[primary]}")
        elif prop == "font-size":
            low = val.lower()
            if low.endswith("px"):
                try:
                    px = int(round(float(low[:-2].strip())))
                    if 12 <= px <= 120:
                        kept.append(f"font-size:{px}px")
                except ValueError:
                    pass
    return ";".join(kept)


class _SlideHTMLSanitizer(HTMLParser):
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
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag == "img":
            src = attr_map.get("src", "").strip()
            if not src.startswith("/uploads/slides/"):
                return
            alt = html.escape(attr_map.get("alt", "Slide graphic")[:200], quote=True)
            safe_src = html.escape(src, quote=True)
            self.out.append(f'<img src="{safe_src}" alt="{alt}" class="slide-graphic">')
            return
        safe_style = _sanitize_style(attr_map.get("style", ""))
        raw_align = attr_map.get("align", "").strip().lower()
        if raw_align in ("left", "center", "right") and "text-align:" not in safe_style:
            safe_style = f"{safe_style};text-align:{raw_align}" if safe_style else f"text-align:{raw_align}"
        style_attr = f' style="{html.escape(safe_style, quote=True)}"' if safe_style else ""
        self.out.append(f"<{tag}{style_attr}>")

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


def sanitize_slide_html(raw_html: str) -> str:
    parser = _SlideHTMLSanitizer()
    parser.feed(raw_html or "")
    parser.close()
    return "".join(parser.out).strip()


def _normalize_positions(db: Session) -> None:
    slides = db.scalars(
        select(Slide).order_by(Slide.position.asc(), Slide.id.asc())
    ).all()
    for idx, slide in enumerate(slides, start=1):
        slide.position = idx


def _clean_bg(bg_color: str) -> str:
    val = (bg_color or "").strip().lower()
    return val if val in ALLOWED_BG_COLORS else "#0f1021"


def _clean_duration(duration: int) -> int:
    try:
        return max(1, min(300, int(duration)))
    except (TypeError, ValueError):
        return 8


@router.get("/api/slides")
def list_slides_api(
    user: User | None = Depends(current_slideshow_user),
    db: Session = Depends(get_db),
):
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")
    slides = db.scalars(
        select(Slide).order_by(Slide.position.asc(), Slide.id.asc())
    ).all()
    items = [
        {
            "id": s.id,
            "position": s.position,
            "bg_color": s.bg_color,
            "duration_seconds": s.duration_seconds,
            "content_html": s.content_html,
            "updated_at": s.updated_at.isoformat() if s.updated_at else "",
        }
        for s in slides
    ]
    version = hashlib.sha256(
        json.dumps(items, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    return JSONResponse(
        {"version": version, "slides": items},
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


@router.get("/slideshow")
def slideshow_page(
    request: Request,
    user: User | None = Depends(current_slideshow_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login?next=/slideshow", status_code=303)
    # Lock Admin on this browser once entering Slide Show so navigating to /admin requires logging in again
    request.session.pop("user_id", None)
    request.session.pop("last_active", None)
    slides = db.scalars(
        select(Slide).order_by(Slide.position.asc(), Slide.id.asc())
    ).all()
    return templates.TemplateResponse(
        request,
        "slideshow.html",
        {
            "user": None,
            "slides": slides,
        },
    )


@router.post("/admin/slides/upload-image")
async def upload_slide_image(
    file: UploadFile = File(...),
    user: User | None = Depends(current_user),
):
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")

    ext = Path(file.filename or "graphic.png").suffix.lower()
    mime = (file.content_type or "").lower()
    is_image_mime = mime.startswith("image/")
    if ext not in ALLOWED_EXTENSIONS and not is_image_mime:
        raise HTTPException(status_code=400, detail="Only image/graphic files are supported.")
    if ext not in ALLOWED_EXTENSIONS:
        ext = ".png"

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty file.")
    if len(content) > MAX_SLIDE_IMAGE_BYTES:
        raise HTTPException(status_code=400, detail="File exceeds 20 MB limit.")

    SLIDES_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    stored_name = f"{uuid.uuid4().hex}{ext}"
    (SLIDES_UPLOAD_DIR / stored_name).write_bytes(content)
    return {"url": f"/uploads/slides/{stored_name}"}


@router.post("/admin/slides")
def create_slide(
    title: str = Form(""),
    content_html: str = Form(""),
    position: int = Form(0),
    bg_color: str = Form("#0f1021"),
    duration_seconds: int = Form(8),
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    clean_title = title.strip()[:200]
    clean_html = sanitize_slide_html(content_html)
    if not clean_title and not clean_html:
        return RedirectResponse(
            "/admin?error=Please+enter+a+slide+title+or+content.#slides", status_code=303
        )

    existing = db.scalars(
        select(Slide).order_by(Slide.position.asc(), Slide.id.asc())
    ).all()
    target_pos = position if 1 <= position <= len(existing) + 1 else len(existing) + 1

    now = datetime.now(timezone.utc)
    slide = Slide(
        title=clean_title or "Untitled Slide",
        content_html=clean_html,
        position=target_pos,
        bg_color=_clean_bg(bg_color),
        duration_seconds=_clean_duration(duration_seconds),
        created_at=now,
        updated_at=now,
    )
    # Shift existing slides at or after target_pos down by 1
    for s in existing:
        if s.position >= target_pos:
            s.position += 1
    db.add(slide)
    db.flush()
    _normalize_positions(db)
    db.commit()
    return RedirectResponse("/admin?notice=Slide+added.#slides", status_code=303)


@router.post("/admin/slides/{slide_id}/update")
def update_slide(
    slide_id: int,
    title: str = Form(""),
    content_html: str = Form(""),
    position: int = Form(1),
    bg_color: str = Form("#0f1021"),
    duration_seconds: int = Form(8),
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    slide = db.get(Slide, slide_id)
    if not slide:
        return RedirectResponse("/admin?error=Slide+not+found.#slides", status_code=303)

    clean_title = title.strip()[:200]
    clean_html = sanitize_slide_html(content_html)
    if not clean_title and not clean_html:
        return RedirectResponse(
            "/admin?error=Slide+title+and+content+cannot+both+be+empty.#slides",
            status_code=303,
        )

    others = db.scalars(
        select(Slide)
        .where(Slide.id != slide_id)
        .order_by(Slide.position.asc(), Slide.id.asc())
    ).all()
    target_idx = max(0, min(len(others), position - 1))
    ordered = others[:target_idx] + [slide] + others[target_idx:]
    for idx, s in enumerate(ordered, start=1):
        s.position = idx

    slide.title = clean_title or "Untitled Slide"
    slide.content_html = clean_html
    slide.bg_color = _clean_bg(bg_color)
    slide.duration_seconds = _clean_duration(duration_seconds)
    slide.updated_at = datetime.now(timezone.utc)
    db.commit()
    return RedirectResponse("/admin?notice=Slide+updated.#slides", status_code=303)


@router.post("/admin/slides/{slide_id}/move")
def move_slide(
    slide_id: int,
    direction: str = Form(...),
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    slides = db.scalars(
        select(Slide).order_by(Slide.position.asc(), Slide.id.asc())
    ).all()
    idx = next((i for i, s in enumerate(slides) if s.id == slide_id), None)
    if idx is not None:
        if direction == "up" and idx > 0:
            slides[idx - 1], slides[idx] = slides[idx], slides[idx - 1]
        elif direction == "down" and idx < len(slides) - 1:
            slides[idx + 1], slides[idx] = slides[idx], slides[idx + 1]
        for pos, s in enumerate(slides, start=1):
            s.position = pos
        db.commit()
    return RedirectResponse("/admin#slides", status_code=303)


@router.post("/admin/slides/duration")
def set_all_slides_duration(
    duration_seconds: int = Form(8),
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    secs = _clean_duration(duration_seconds)
    now = datetime.now(timezone.utc)
    slides = db.scalars(select(Slide)).all()
    for s in slides:
        s.duration_seconds = secs
        s.updated_at = now
    db.commit()
    return RedirectResponse(
        f"/admin?notice=All+slides+set+to+{secs}+seconds.#slides", status_code=303
    )


@router.post("/admin/slides/{slide_id}/delete")
def delete_slide(
    slide_id: int,
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    slide = db.get(Slide, slide_id)
    if slide:
        db.delete(slide)
        db.flush()
        _normalize_positions(db)
        db.commit()
    return RedirectResponse("/admin?notice=Slide+deleted.#slides", status_code=303)
