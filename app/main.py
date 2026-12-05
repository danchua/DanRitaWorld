import ipaddress
import json
import os
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote_plus
from urllib.request import urlopen

from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, selectinload
from starlette.middleware.sessions import SessionMiddleware

from . import models  # noqa: F401  (register models)
from .albums import UPLOADS_DIR, router as albums_router
from .auth import current_user, router as auth_router, seed_initial_users
from .calculator import router as calculator_router
from .contacts import router as contacts_router
from .converter import router as converter_router
from .db import Base, engine, get_db
from .drops import cleanup_expired_drops, router as drops_router, send_ntfy
from .models import Album, Comment, Contact, FileDrop, Note, Slide, User, Visitor
from .notes import router as notes_router
from .slides import router as slides_router
from .security import (
    check_comment_rate_limit,
    format_retry_wait,
    get_captcha_config,
    get_client_ip,
    record_comment_submission,
    verify_captcha,
)
from .templating import templates

Base.metadata.create_all(bind=engine)


def ensure_schema_columns() -> None:
    """Add new columns to existing SQLite tables if missing."""
    with engine.begin() as conn:
        visitor_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(visitors)"))}
        for name, ddl in (
            ("country_code", "VARCHAR(8) DEFAULT ''"),
            ("city", "VARCHAR(100) DEFAULT ''"),
            ("region", "VARCHAR(100) DEFAULT ''"),
        ):
            if name not in visitor_cols:
                conn.execute(text(f"ALTER TABLE visitors ADD COLUMN {name} {ddl}"))

        album_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(albums)"))}
        if "is_visible" not in album_cols:
            conn.execute(
                text("ALTER TABLE albums ADD COLUMN is_visible BOOLEAN NOT NULL DEFAULT 1")
            )


ensure_schema_columns()
seed_initial_users()

SECRET_KEY = os.getenv("SECRET_KEY") or secrets.token_urlsafe(32)
HTTPS_ONLY = os.getenv("HTTPS_ONLY", "false").lower() == "true"

app = FastAPI(title="DanRitaWorld")
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    https_only=HTTPS_ONLY,
    same_site="lax",
    max_age=None,
)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
app.mount("/uploads", StaticFiles(directory=UPLOADS_DIR), name="uploads")
app.include_router(auth_router)
app.include_router(albums_router)
app.include_router(drops_router)
app.include_router(notes_router)
app.include_router(contacts_router)
app.include_router(converter_router)
app.include_router(calculator_router)
app.include_router(slides_router)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
    )
    if (
        request.url.path.startswith("/admin")
        or request.url.path in ("/dashboard", "/login", "/register", "/slideshow")
    ):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


_WEATHER_CACHE: dict[str, tuple[float, dict]] = {}
_WEATHER_TTL = 900  # 15 minutes
_FX_CACHE: tuple[float, dict] | None = None
_FX_TTL = 3600  # 1 hour


def _describe_wmo_weather(code: int) -> tuple[str, str]:
    """Return (emoji, natural phrase) for an Open-Meteo WMO weather code."""
    if code == 0:
        return ("☀️", "it looks like clear skies there")
    if code in (1, 2):
        return ("⛅", "it looks partly cloudy there")
    if code == 3:
        return ("☁️", "it seems a bit cloudy there")
    if code in (45, 48):
        return ("🌫️", "it seems foggy there")
    if code in (51, 53, 55, 56, 57):
        return ("🌦️", "it seems to be drizzling there")
    if code in (61, 63, 65, 66, 67, 80, 81, 82):
        return ("🌧️", "it seems to be raining there")
    if code in (71, 73, 75, 77, 85, 86):
        return ("❄️", "it seems to be snowing there")
    if code in (95, 96, 99):
        return ("⛈️", "it looks stormy there")
    return ("🌤️", "hope the weather is treating you well")


@app.get("/api/weather")
def visitor_weather(request: Request):
    ip = get_client_ip(request)
    is_local = False
    try:
        addr = ipaddress.ip_address(ip)
        is_local = addr.is_private or addr.is_loopback or addr.is_reserved or addr.is_link_local
    except ValueError:
        is_local = True

    cache_key = "local" if is_local else ip
    now_ts = time.monotonic()
    cached = _WEATHER_CACHE.get(cache_key)
    if cached and (now_ts - cached[0]) < _WEATHER_TTL:
        return cached[1]

    try:
        geo_url = (
            "http://ip-api.com/json/?fields=status,lat,lon,city"
            if is_local
            else f"http://ip-api.com/json/{ip}?fields=status,lat,lon,city"
        )
        with urlopen(geo_url, timeout=2.0) as resp:
            geo = json.loads(resp.read().decode("utf-8"))
        if geo.get("status") != "success":
            return {"ok": False}

        lat, lon = geo["lat"], geo["lon"]
        city = str(geo.get("city") or "")

        wx_url = (
            f"https://api.open-meteo.com/v1/forecast"
            f"?latitude={lat}&longitude={lon}&current=temperature_2m,weather_code"
        )
        with urlopen(wx_url, timeout=2.5) as resp:
            wx = json.loads(resp.read().decode("utf-8"))
        current = wx.get("current") or {}
        code = int(current.get("weather_code", -1))
        temp_c = current.get("temperature_2m")
        icon, phrase = _describe_wmo_weather(code)

        result = {
            "ok": True,
            "icon": icon,
            "phrase": phrase,
            "temp_c": round(temp_c) if isinstance(temp_c, (int, float)) else None,
            "city": city,
        }
        _WEATHER_CACHE[cache_key] = (now_ts, result)
        return result
    except Exception:
        return {"ok": False}


@app.get("/api/exchange-rates")
def exchange_rates():
    global _FX_CACHE
    now_ts = time.monotonic()
    if _FX_CACHE and (now_ts - _FX_CACHE[0]) < _FX_TTL:
        return _FX_CACHE[1]

    sources = (
        ("https://open.er-api.com/v6/latest/USD", "rates", "time_last_update_utc"),
        ("https://api.frankfurter.app/latest?from=USD", "rates", "date"),
    )
    for url, rates_key, updated_key in sources:
        try:
            with urlopen(url, timeout=4.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            rates = data.get(rates_key)
            if isinstance(rates, dict) and rates:
                clean_rates = {"USD": 1.0}
                for code, val in rates.items():
                    if isinstance(code, str) and isinstance(val, (int, float)) and val > 0:
                        clean_rates[code.upper()] = float(val)
                result = {
                    "ok": True,
                    "base": "USD",
                    "updated": str(data.get(updated_key) or ""),
                    "rates": clean_rates,
                }
                _FX_CACHE = (now_ts, result)
                return result
        except Exception:
            continue

    if _FX_CACHE:
        return _FX_CACHE[1]
    return {"ok": False, "error": "Unable to fetch live exchange rates right now."}


@app.get("/currency")
def currency_page(request: Request, user=Depends(current_user)):
    return templates.TemplateResponse(request, "currency.html", {"user": user})


@app.get("/units")
def units_page(request: Request, user=Depends(current_user)):
    return templates.TemplateResponse(request, "units.html", {"user": user})


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


def lookup_geo(ip: str, request: Request) -> tuple[str, str, str, str]:
    """Return (country, country_code, city, region) for an IP address."""
    try:
        addr = ipaddress.ip_address(ip)
        if addr.is_private or addr.is_loopback or addr.is_reserved or addr.is_link_local:
            return ("Local", "", "", "")
    except ValueError:
        return ("Unknown", "", "", "")

    try:
        url = f"http://ip-api.com/json/{ip}?fields=status,country,countryCode,region,city"
        with urlopen(url, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("status") == "success":
                return (
                    str(data.get("country") or "Unknown")[:100],
                    str(data.get("countryCode") or "")[:8],
                    str(data.get("city") or "")[:100],
                    str(data.get("region") or "")[:100],
                )
    except Exception:
        pass

    for header in ("cf-ipcountry", "fly-client-country", "x-vercel-ip-country"):
        val = request.headers.get(header)
        if val and val.strip().upper() not in ("XX", "UNKNOWN"):
            code = val.strip().upper()[:8]
            return (code, code if len(code) == 2 else "", "", "")
    return ("Unknown", "", "", "")


def record_visitor(request: Request, db: Session) -> None:
    ip = get_client_ip(request)[:64]
    now = datetime.now(timezone.utc)
    visitor = db.scalar(select(Visitor).where(Visitor.ip_address == ip))
    if visitor:
        visitor.visits += 1
        visitor.last_seen = now
        if visitor.country != "Local" and (visitor.country == "Unknown" or not visitor.country_code):
            country, code, city, region = lookup_geo(ip, request)
            visitor.country = country
            visitor.country_code = code
            visitor.city = city
            visitor.region = region
    else:
        country, code, city, region = lookup_geo(ip, request)
        db.add(
            Visitor(
                ip_address=ip,
                country=country,
                country_code=code,
                city=city,
                region=region,
                visits=1,
                created_at=now,
                last_seen=now,
            )
        )
    db.commit()


@app.get("/")
def index(request: Request, user=Depends(current_user), db: Session = Depends(get_db)):
    record_visitor(request, db)
    albums = db.scalars(
        select(Album)
        .where(Album.is_visible.is_(True))
        .options(selectinload(Album.photos))
        .order_by(Album.created_at.desc())
    ).all()
    comments = db.scalars(
        select(Comment).order_by(Comment.created_at.desc()).limit(50)
    ).all()
    total_visitors = db.scalar(select(func.count(Visitor.id))) or 0
    visitors = db.scalars(
        select(Visitor).order_by(Visitor.last_seen.desc(), Visitor.id.desc()).limit(50)
    ).all()
    captcha_cfg = get_captcha_config()
    captcha_public = (
        {
            "provider": captcha_cfg["provider"],
            "site_key": captcha_cfg["site_key"],
            "script_url": captcha_cfg["script_url"],
            "widget_class": captcha_cfg["widget_class"],
        }
        if captcha_cfg
        else None
    )
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "user": user,
            "albums": albums,
            "comments": comments,
            "total_visitors": total_visitors,
            "visitors": visitors,
            "comment_error": request.query_params.get("comment_error"),
            "captcha": captcha_public,
        },
    )


@app.post("/comments")
def post_comment(
    request: Request,
    name: str = Form(...),
    body: str = Form(...),
    website: str = Form(""),
    cf_turnstile_response: str = Form("", alias="cf-turnstile-response"),
    h_captcha_response: str = Form("", alias="h-captcha-response"),
    g_recaptcha_response: str = Form("", alias="g-recaptcha-response"),
    db: Session = Depends(get_db),
):
    # Hidden honeypot field: bots fill it, humans never see it
    if website.strip():
        return RedirectResponse("/#comments", status_code=303)

    ip = get_client_ip(request)[:64]
    limited, wait_sec = check_comment_rate_limit(ip, db)
    if limited:
        msg = f"Too many comments. Please wait {format_retry_wait(wait_sec)} before posting again."
        return RedirectResponse(
            f"/?comment_error={quote_plus(msg)}#comments",
            status_code=303,
        )

    captcha_cfg = get_captcha_config()
    if captcha_cfg:
        token_by_field = {
            "cf-turnstile-response": cf_turnstile_response,
            "h-captcha-response": h_captcha_response,
            "g-recaptcha-response": g_recaptcha_response,
        }
        token = token_by_field.get(captcha_cfg["token_field"], "")
        if not verify_captcha(token, ip):
            return RedirectResponse(
                "/?comment_error=Please+complete+the+CAPTCHA+verification.#comments",
                status_code=303,
            )

    clean_name = name.strip()[:100]
    clean_body = body.strip()[:1000]
    if not clean_name or not clean_body:
        return RedirectResponse(
            "/?comment_error=Please+enter+both+your+name+and+a+comment.#comments",
            status_code=303,
        )
    record_comment_submission(ip)
    db.add(
        Comment(
            name=clean_name,
            body=clean_body,
            ip_address=ip,
        )
    )
    db.commit()
    base = str(request.base_url).rstrip("/")
    preview = clean_body if len(clean_body) <= 200 else clean_body[:197] + "..."
    send_ntfy(
        title="New Comment",
        message=f"{clean_name} ({ip}): {preview}",
        click_url=f"{base}/#comments",
        tags="speech_balloon",
    )
    return RedirectResponse("/#comments", status_code=303)


@app.post("/admin/comments/{comment_id}/update")
def update_comment(
    comment_id: int,
    name: str = Form(...),
    body: str = Form(...),
    user=Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    comment = db.get(Comment, comment_id)
    if not comment:
        return RedirectResponse("/admin?error=Comment+not+found.#comments", status_code=303)
    clean_name = name.strip()[:100]
    clean_body = body.strip()[:1000]
    if not clean_name or not clean_body:
        return RedirectResponse(
            "/admin?error=Name+and+comment+cannot+be+empty.#comments", status_code=303
        )
    comment.name = clean_name
    comment.body = clean_body
    db.commit()
    return RedirectResponse("/admin?notice=Comment+updated.#comments", status_code=303)


@app.post("/admin/comments/bulk-delete")
def bulk_delete_comments(
    comment_ids: list[int] = Form([]),
    user=Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    if not comment_ids:
        return RedirectResponse("/admin?error=No+comments+selected.#comments", status_code=303)
    targets = db.scalars(select(Comment).where(Comment.id.in_(comment_ids))).all()
    count = len(targets)
    for comment in targets:
        db.delete(comment)
    db.commit()
    label = "comment" if count == 1 else "comments"
    return RedirectResponse(
        f"/admin?notice=Deleted+{count}+{label}.#comments", status_code=303
    )


@app.post("/admin/comments/{comment_id}/delete")
def delete_comment(
    comment_id: int,
    next_url: str = Form("/#comments"),
    user=Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    comment = db.get(Comment, comment_id)
    if comment:
        db.delete(comment)
        db.commit()
    if next_url == "/admin":
        return RedirectResponse("/admin?notice=Comment+deleted.#comments", status_code=303)
    return RedirectResponse("/#comments", status_code=303)


@app.get("/admin")
def admin(request: Request, user=Depends(current_user), db: Session = Depends(get_db)):
    if not user:
        return RedirectResponse("/login", status_code=303)
    cleanup_expired_drops(db)
    users = db.scalars(select(User).order_by(User.created_at.desc())).all()
    albums = db.scalars(
        select(Album).options(selectinload(Album.photos)).order_by(Album.created_at.desc())
    ).all()
    drops = db.scalars(select(FileDrop).order_by(FileDrop.created_at.desc())).all()
    notes = db.scalars(select(Note).order_by(Note.updated_at.desc(), Note.id.desc())).all()
    contacts = db.scalars(
        select(Contact).order_by(func.lower(Contact.name).asc(), Contact.id.desc())
    ).all()
    comments = db.scalars(
        select(Comment).order_by(Comment.created_at.desc(), Comment.id.desc())
    ).all()
    slides = db.scalars(
        select(Slide).order_by(Slide.position.asc(), Slide.id.asc())
    ).all()
    return templates.TemplateResponse(
        request,
        "admin.html",
        {
            "user": user,
            "users": users,
            "albums": albums,
            "drops": drops,
            "notes": notes,
            "contacts": contacts,
            "comments": comments,
            "slides": slides,
            "error": request.query_params.get("error"),
            "notice": request.query_params.get("notice"),
        },
    )


@app.post("/admin/users/{user_id}/delete")
def delete_user(
    user_id: int,
    user=Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    if user_id == user.id:
        return RedirectResponse(
            "/admin?error=You+cannot+delete+your+own+account.", status_code=303
        )
    target = db.get(User, user_id)
    if not target:
        return RedirectResponse("/admin", status_code=303)
    # Reassign any albums and notes created by this user so data is preserved
    for album in db.scalars(select(Album).where(Album.created_by_id == target.id)).all():
        album.created_by_id = user.id
    for note in db.scalars(select(Note).where(Note.created_by_id == target.id)).all():
        note.created_by_id = user.id
    deleted_email = target.email
    db.delete(target)
    db.commit()
    return RedirectResponse(
        f"/admin?notice=Deleted+user+{deleted_email}", status_code=303
    )


@app.get("/dashboard")
def dashboard(request: Request, user=Depends(current_user)):
    if not user:
        return RedirectResponse("/login", status_code=303)
    return RedirectResponse("/admin", status_code=303)
