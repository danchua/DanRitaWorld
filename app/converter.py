import gc
import io
import os
import re
import tempfile
import zipfile
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from PIL import Image, ImageOps
from pillow_heif import register_heif_opener
from starlette.background import BackgroundTask

from .auth import current_user
from .drops import _check_passcode, _drop_passcode
from .models import User
from .templating import templates

register_heif_opener()

router = APIRouter()

MAX_FILES_PER_BATCH = 50
MAX_FILE_BYTES = 50 * 1024 * 1024  # 50 MB per HEIC file


def _safe_stem(filename: str) -> str:
    stem = Path(filename or "image").stem.strip() or "image"
    cleaned = re.sub(r"[^A-Za-z0-9._ -]+", "_", stem)
    return cleaned[:120] or "image"


def _cleanup_file(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


@router.get("/convert")
def convert_page(request: Request, user: User | None = Depends(current_user)):
    return templates.TemplateResponse(
        request,
        "convert.html",
        {
            "user": user,
            "max_files": MAX_FILES_PER_BATCH,
            "needs_passcode": (not user) and bool(_drop_passcode()),
        },
    )


@router.post("/api/convert/heic-to-jpg")
async def convert_heic_to_jpg(
    request: Request,
    files: list[UploadFile] = File(...),
    quality: int = Form(92),
    passcode: str = Form(""),
    user: User | None = Depends(current_user),
):
    _check_passcode(passcode, user, request)
    if not files:
        raise HTTPException(status_code=400, detail="Please select at least one HEIC file.")
    if len(files) > MAX_FILES_PER_BATCH:
        raise HTTPException(
            status_code=400,
            detail=f"Please upload up to {MAX_FILES_PER_BATCH} files at a time.",
        )

    q = max(50, min(98, int(quality)))
    tmp = tempfile.NamedTemporaryFile(prefix="danrita-heic-", suffix=".zip", delete=False)
    tmp_path = tmp.name
    tmp.close()

    converted = 0
    skipped = 0
    used_names: set[str] = set()

    try:
        with zipfile.ZipFile(tmp_path, mode="w", compression=zipfile.ZIP_STORED) as zf:
            for upload in files:
                if not upload.filename:
                    continue
                try:
                    upload.file.seek(0, os.SEEK_END)
                    file_size = upload.file.tell()
                    upload.file.seek(0)
                    if file_size <= 0 or file_size > MAX_FILE_BYTES:
                        skipped += 1
                        continue

                    with Image.open(upload.file) as src_img:
                        img = ImageOps.exif_transpose(src_img)
                        if img.mode != "RGB":
                            rgb = img.convert("RGB")
                            if img is not src_img:
                                img.close()
                            img = rgb
                        buf = io.BytesIO()
                        img.save(buf, format="JPEG", quality=q, optimize=True)
                        jpg_bytes = buf.getvalue()
                        buf.close()
                        if img is not src_img:
                            img.close()
                except Exception:
                    skipped += 1
                    continue
                finally:
                    await upload.close()

                base = _safe_stem(upload.filename)
                out_name = f"{base}.jpg"
                counter = 2
                while out_name.lower() in used_names:
                    out_name = f"{base}_{counter}.jpg"
                    counter += 1
                used_names.add(out_name.lower())

                zf.writestr(out_name, jpg_bytes)
                del jpg_bytes
                gc.collect()
                converted += 1

        if converted == 0:
            _cleanup_file(tmp_path)
            raise HTTPException(
                status_code=400,
                detail="No valid HEIC/HEIF images could be converted. Please check the selected files.",
            )

        return FileResponse(
            path=tmp_path,
            media_type="application/zip",
            filename="converted-jpegs.zip",
            headers={
                "X-Converted-Count": str(converted),
                "X-Skipped-Count": str(skipped),
            },
            background=BackgroundTask(_cleanup_file, tmp_path),
        )
    except HTTPException:
        raise
    except Exception as exc:
        _cleanup_file(tmp_path)
        raise HTTPException(status_code=500, detail=f"Conversion failed: {exc}")
