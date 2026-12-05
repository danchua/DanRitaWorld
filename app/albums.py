import shutil
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .auth import current_user
from .db import DATA_DIR, get_db
from .models import Album, Photo, User
from .templating import templates

router = APIRouter(prefix="/admin/albums")

UPLOADS_DIR = DATA_DIR / "uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
ALLOWED_VIDEO_EXTENSIONS = {".mp4", ".webm", ".mov", ".m4v", ".ogg"}
ALLOWED_EXTENSIONS = ALLOWED_IMAGE_EXTENSIONS | ALLOWED_VIDEO_EXTENSIONS
MAX_MEDIA_BYTES = 200 * 1024 * 1024  # 200 MB per file


@router.post("")
def create_album(
    request: Request,
    title: str = Form(...),
    description: str = Form(""),
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    clean_title = title.strip()
    if not clean_title:
        return RedirectResponse("/admin?error=Album+title+is+required", status_code=303)
    album = Album(
        title=clean_title,
        description=description.strip(),
        created_by_id=user.id,
    )
    db.add(album)
    db.commit()
    db.refresh(album)
    return RedirectResponse(f"/admin/albums/{album.id}", status_code=303)


@router.get("/{album_id}")
def view_album(
    album_id: int,
    request: Request,
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    album = db.scalar(
        select(Album).options(selectinload(Album.photos)).where(Album.id == album_id)
    )
    if not album:
        raise HTTPException(status_code=404, detail="Album not found")
    return templates.TemplateResponse(
        request,
        "album.html",
        {
            "user": user,
            "album": album,
            "error": request.query_params.get("error"),
            "notice": request.query_params.get("notice"),
        },
    )


@router.post("/{album_id}/photos")
async def upload_photos(
    album_id: int,
    request: Request,
    files: list[UploadFile] = File(...),
    caption: str = Form(""),
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    album = db.get(Album, album_id)
    if not album:
        raise HTTPException(status_code=404, detail="Album not found")

    album_dir = UPLOADS_DIR / str(album_id)
    album_dir.mkdir(parents=True, exist_ok=True)

    saved_count = 0
    skipped = 0
    clean_caption = caption.strip()

    for upload in files:
        if not upload.filename:
            continue
        ext = Path(upload.filename).suffix.lower()
        mime = (upload.content_type or "").lower()
        is_media_mime = mime.startswith("image/") or mime.startswith("video/")
        if ext not in ALLOWED_EXTENSIONS and not is_media_mime:
            skipped += 1
            continue
        if ext not in ALLOWED_EXTENSIONS:
            ext = ".mp4" if mime.startswith("video/") else ".jpg"

        stored_name = f"{uuid.uuid4().hex}{ext}"
        dest = album_dir / stored_name
        total_written = 0
        too_large = False
        with dest.open("wb") as out:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                total_written += len(chunk)
                if total_written > MAX_MEDIA_BYTES:
                    too_large = True
                    break
                out.write(chunk)

        if total_written == 0 or too_large:
            dest.unlink(missing_ok=True)
            skipped += 1
            continue

        db.add(
            Photo(
                album_id=album.id,
                filename=stored_name,
                original_name=Path(upload.filename).name[:255],
                caption=clean_caption,
            )
        )
        saved_count += 1

    if saved_count:
        db.commit()

    if saved_count == 0:
        return RedirectResponse(
            f"/admin/albums/{album_id}?error=Please+select+valid+image+or+video+files+(JPG,+PNG,+GIF,+WebP,+MP4,+WebM,+MOV).",
            status_code=303,
        )

    msg = f"Uploaded+{saved_count}+item" + ("s" if saved_count != 1 else "")
    if skipped:
        msg += f"+({skipped}+skipped)"
    return RedirectResponse(f"/admin/albums/{album_id}?notice={msg}", status_code=303)


@router.post("/{album_id}/photos/{photo_id}/delete")
def delete_photo(
    album_id: int,
    photo_id: int,
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    photo = db.scalar(
        select(Photo).where(Photo.id == photo_id, Photo.album_id == album_id)
    )
    if photo:
        file_path = UPLOADS_DIR / str(album_id) / photo.filename
        if file_path.exists():
            file_path.unlink()
        db.delete(photo)
        db.commit()
    return RedirectResponse(f"/admin/albums/{album_id}", status_code=303)


@router.post("/{album_id}/update")
def update_album(
    album_id: int,
    title: str = Form(...),
    description: str = Form(""),
    next_url: str = Form(""),
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    album = db.get(Album, album_id)
    if not album:
        raise HTTPException(status_code=404, detail="Album not found")
    clean_title = title.strip()[:200]
    if not clean_title:
        target = "/admin" if next_url == "/admin" else f"/admin/albums/{album_id}"
        return RedirectResponse(f"{target}?error=Album+title+is+required.", status_code=303)
    album.title = clean_title
    album.description = description.strip()[:500]
    db.commit()
    target = "/admin" if next_url == "/admin" else f"/admin/albums/{album_id}"
    return RedirectResponse(f"{target}?notice=Album+updated.", status_code=303)


@router.post("/{album_id}/visibility")
def set_album_visibility(
    album_id: int,
    visible: bool = Form(False),
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    album = db.get(Album, album_id)
    if album:
        album.is_visible = visible
        db.commit()
    return RedirectResponse("/admin", status_code=303)


@router.post("/{album_id}/delete")
def delete_album(
    album_id: int,
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    album = db.get(Album, album_id)
    if album:
        album_dir = UPLOADS_DIR / str(album_id)
        if album_dir.exists():
            shutil.rmtree(album_dir, ignore_errors=True)
        db.delete(album)
        db.commit()
    return RedirectResponse("/admin", status_code=303)
