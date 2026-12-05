import os
import re
import secrets
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request as UrlRequest, urlopen

import boto3
from botocore.config import Config
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from .auth import current_user
from .db import get_db
from .models import FileDrop, User
from .security import drop_passcode_limiter, get_client_ip
from .templating import templates

router = APIRouter()

MAX_DROP_BYTES = 5_500_000_000  # ~5.12 GiB / 5.5 GB
PART_SIZE_BYTES = 20 * 1024 * 1024  # 20 MB chunks
DROP_TTL_DAYS = 7


def _r2_config() -> tuple[str, str, str, str]:
    return (
        os.getenv("R2_ACCOUNT_ID", "").strip(),
        os.getenv("R2_ACCESS_KEY_ID", "").strip(),
        os.getenv("R2_SECRET_ACCESS_KEY", "").strip(),
        os.getenv("R2_BUCKET", "").strip(),
    )


def r2_configured() -> bool:
    return all(_r2_config())


def _drop_passcode() -> str:
    return os.getenv("DROP_PASSCODE", "danrita").strip()


def send_ntfy(title: str, message: str, click_url: str = "", tags: str = "") -> None:
    """Fire-and-forget push notification via ntfy.sh."""
    topic = os.getenv("NTFY_TOPIC", "").strip()
    if not topic:
        return

    def _worker() -> None:
        try:
            headers = {"Title": title, "Priority": "high"}
            if tags:
                headers["Tags"] = tags
            if click_url:
                headers["Click"] = click_url
            req = UrlRequest(
                f"https://ntfy.sh/{quote(topic, safe='')}",
                data=message.encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urlopen(req, timeout=4.0):
                pass
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


def _s3_client():
    account_id, access_key, secret_key, _ = _r2_config()
    if not (account_id and access_key and secret_key):
        raise HTTPException(status_code=503, detail="Cloudflare R2 storage is not configured yet.")
    return boto3.client(
        "s3",
        endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
        config=Config(signature_version="s3v4"),
    )


def _safe_filename(name: str) -> str:
    base = Path(name).name.strip() or "file"
    cleaned = re.sub(r"[^A-Za-z0-9._ -]+", "_", base)
    return cleaned[:200] or "file"


def _check_passcode(passcode: str, user: User | None, request: Request) -> None:
    if user:
        return
    ip = get_client_ip(request)
    if drop_passcode_limiter.is_limited(ip):
        raise HTTPException(
            status_code=429,
            detail="Too many failed passcode attempts. Please try again in 15 minutes.",
        )
    expected = _drop_passcode()
    if expected and not secrets.compare_digest((passcode or "").strip(), expected):
        drop_passcode_limiter.record(ip)
        raise HTTPException(status_code=403, detail="Invalid upload passcode.")
    drop_passcode_limiter.reset(ip)


def cleanup_expired_drops(db: Session) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    expired = db.scalars(select(FileDrop).where(FileDrop.expires_at < now)).all()
    if not expired:
        return
    bucket = _r2_config()[3]
    client = _s3_client() if r2_configured() else None
    for drop in expired:
        if client and bucket:
            try:
                client.delete_object(Bucket=bucket, Key=drop.object_key)
            except Exception:
                pass
        db.delete(drop)
    db.commit()


class InitDropRequest(BaseModel):
    filename: str
    size_bytes: int
    content_type: str = "application/octet-stream"
    passcode: str = ""


class SignPartRequest(BaseModel):
    object_key: str
    upload_id: str
    part_number: int
    passcode: str = ""


class CompletedPart(BaseModel):
    PartNumber: int
    ETag: str


class CompleteDropRequest(BaseModel):
    token: str
    object_key: str
    upload_id: str
    filename: str
    size_bytes: int
    content_type: str = "application/octet-stream"
    uploader_name: str = ""
    note: str = ""
    passcode: str = ""
    parts: list[CompletedPart]


class AbortDropRequest(BaseModel):
    object_key: str
    upload_id: str
    passcode: str = ""


@router.get("/drop")
def drop_page(request: Request, user: User | None = Depends(current_user)):
    return templates.TemplateResponse(
        request,
        "drop.html",
        {
            "user": user,
            "r2_ready": r2_configured(),
            "needs_passcode": (not user) and bool(_drop_passcode()),
            "ttl_days": DROP_TTL_DAYS,
        },
    )


@router.post("/api/drops/init")
def init_drop(
    payload: InitDropRequest,
    request: Request,
    user: User | None = Depends(current_user),
):
    _check_passcode(payload.passcode, user, request)
    if payload.size_bytes <= 0:
        raise HTTPException(status_code=400, detail="File cannot be empty.")
    if payload.size_bytes > MAX_DROP_BYTES:
        raise HTTPException(status_code=400, detail="File exceeds the 5 GB limit.")

    _, _, _, bucket = _r2_config()
    client = _s3_client()
    token = secrets.token_urlsafe(8)
    safe_name = _safe_filename(payload.filename)
    object_key = f"drops/{token}/{safe_name}"

    resp = client.create_multipart_upload(
        Bucket=bucket,
        Key=object_key,
        ContentType=(payload.content_type or "application/octet-stream")[:150],
    )
    return {
        "token": token,
        "object_key": object_key,
        "upload_id": resp["UploadId"],
        "part_size": PART_SIZE_BYTES,
    }


@router.post("/api/drops/sign-part")
def sign_part(
    payload: SignPartRequest,
    request: Request,
    user: User | None = Depends(current_user),
):
    _check_passcode(payload.passcode, user, request)
    if not payload.object_key.startswith("drops/") or payload.part_number < 1:
        raise HTTPException(status_code=400, detail="Invalid upload part request.")

    _, _, _, bucket = _r2_config()
    client = _s3_client()
    url = client.generate_presigned_url(
        "upload_part",
        Params={
            "Bucket": bucket,
            "Key": payload.object_key,
            "UploadId": payload.upload_id,
            "PartNumber": payload.part_number,
        },
        ExpiresIn=900,
    )
    return {"url": url}


@router.post("/api/drops/complete")
def complete_drop(
    payload: CompleteDropRequest,
    request: Request,
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    _check_passcode(payload.passcode, user, request)
    if not payload.object_key.startswith("drops/") or not payload.parts:
        raise HTTPException(status_code=400, detail="Invalid upload completion request.")

    _, _, _, bucket = _r2_config()
    client = _s3_client()
    ordered_parts = sorted(
        [{"PartNumber": p.PartNumber, "ETag": p.ETag} for p in payload.parts],
        key=lambda p: p["PartNumber"],
    )
    client.complete_multipart_upload(
        Bucket=bucket,
        Key=payload.object_key,
        UploadId=payload.upload_id,
        MultipartUpload={"Parts": ordered_parts},
    )

    now = datetime.now(timezone.utc)
    drop = FileDrop(
        token=payload.token[:32],
        object_key=payload.object_key[:300],
        original_name=_safe_filename(payload.filename)[:255],
        size_bytes=payload.size_bytes,
        content_type=(payload.content_type or "application/octet-stream")[:150],
        uploader_name=payload.uploader_name.strip()[:100],
        note=payload.note.strip()[:500],
        created_at=now,
        expires_at=now + timedelta(days=DROP_TTL_DAYS),
    )
    db.add(drop)
    db.commit()

    base = str(request.base_url).rstrip("/")
    download_url = f"{base}/d/{drop.token}"
    who = drop.uploader_name or "Someone"
    note_part = f" — \"{drop.note}\"" if drop.note else ""
    send_ntfy(
        title="New File Drop",
        message=f"{who} uploaded {drop.original_name} ({drop.size_label}){note_part}",
        click_url=download_url,
        tags="inbox_tray",
    )
    return {
        "token": drop.token,
        "download_url": download_url,
    }


@router.post("/api/drops/abort")
def abort_drop(
    payload: AbortDropRequest,
    request: Request,
    user: User | None = Depends(current_user),
):
    _check_passcode(payload.passcode, user, request)
    if not payload.object_key.startswith("drops/"):
        return {"ok": True}
    try:
        _, _, _, bucket = _r2_config()
        client = _s3_client()
        client.abort_multipart_upload(
            Bucket=bucket,
            Key=payload.object_key,
            UploadId=payload.upload_id,
        )
    except Exception:
        pass
    return {"ok": True}


@router.get("/d/{token}")
def view_drop(
    token: str,
    request: Request,
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    cleanup_expired_drops(db)
    drop = db.scalar(select(FileDrop).where(FileDrop.token == token))
    if not drop:
        return templates.TemplateResponse(
            request,
            "download.html",
            {"user": user, "drop": None},
            status_code=404,
        )
    return templates.TemplateResponse(
        request,
        "download.html",
        {"user": user, "drop": drop},
    )


@router.get("/d/{token}/download")
def download_drop(token: str, request: Request, db: Session = Depends(get_db)):
    cleanup_expired_drops(db)
    drop = db.scalar(select(FileDrop).where(FileDrop.token == token))
    if not drop:
        raise HTTPException(status_code=404, detail="File not found or expired.")

    _, _, _, bucket = _r2_config()
    client = _s3_client()
    drop.downloads += 1
    db.commit()

    visitor_ip = (
        request.headers.get("fly-client-ip")
        or (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        or (request.client.host if request.client else "unknown")
    )
    base = str(request.base_url).rstrip("/")
    send_ntfy(
        title="File Downloaded",
        message=f"{drop.original_name} ({drop.size_label}) was downloaded (#{drop.downloads}) from {visitor_ip}",
        click_url=f"{base}/d/{drop.token}",
        tags="arrow_down",
    )

    disposition = f"attachment; filename*=UTF-8''{quote(drop.original_name)}"
    url = client.generate_presigned_url(
        "get_object",
        Params={
            "Bucket": bucket,
            "Key": drop.object_key,
            "ResponseContentDisposition": disposition,
        },
        ExpiresIn=3600,
    )
    return RedirectResponse(url, status_code=302)


@router.post("/admin/drops/{drop_id}/delete")
def delete_drop(
    drop_id: int,
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    drop = db.get(FileDrop, drop_id)
    if drop:
        if r2_configured():
            try:
                _, _, _, bucket = _r2_config()
                _s3_client().delete_object(Bucket=bucket, Key=drop.object_key)
            except Exception:
                pass
        db.delete(drop)
        db.commit()
    return RedirectResponse("/admin?notice=Deleted+file+drop", status_code=303)
