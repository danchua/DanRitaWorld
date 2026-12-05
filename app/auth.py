import os
import time

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from passlib.context import CryptContext
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import SessionLocal, get_db
from .models import User
from .security import get_client_ip, login_limiter
from .templating import templates

router = APIRouter()
pwd = CryptContext(schemes=["bcrypt"], deprecated="auto")
ALLOW_SIGNUP = os.getenv("ALLOW_SIGNUP", "true").lower() == "true"
IDLE_TIMEOUT_SECONDS = 5 * 60  # 5 minutes

SEED_INITIAL_USERS = [
    ("danchua@gmail.com", "1234"),
    ("rlaochua@gmail.com", "1234"),
]


def seed_initial_users() -> None:
    """Ensure the initial user accounts exist in the database."""
    with SessionLocal() as db:
        added = False
        for raw_email, password in SEED_INITIAL_USERS:
            email = raw_email.strip().lower()
            if not db.scalar(select(User).where(User.email == email)):
                db.add(User(email=email, password_hash=pwd.hash(password)))
                added = True
        if added:
            db.commit()


def current_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    uid = request.session.get("user_id")
    if not uid:
        return None
    now = int(time.time())
    last_active = request.session.get("last_active")
    is_slideshow_req = request.url.path in ("/slideshow", "/api/slides")
    if (
        not is_slideshow_req
        and last_active is not None
        and (now - int(last_active)) > IDLE_TIMEOUT_SECONDS
    ):
        request.session.pop("user_id", None)
        request.session.pop("last_active", None)
        return None
    user = db.get(User, uid)
    if not user:
        request.session.clear()
        return None
    request.session["last_active"] = now
    return user


def current_slideshow_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    """Authenticate /slideshow and /api/slides without a 5-minute idle timeout."""
    uid = request.session.get("user_id") or request.session.get("slideshow_user_id")
    if not uid:
        return None
    user = db.get(User, uid)
    if not user:
        request.session.clear()
        return None
    request.session["slideshow_user_id"] = user.id
    if request.session.get("user_id") == user.id:
        request.session["last_active"] = int(time.time())
    return user


@router.get("/register")
def register_form(request: Request):
    return templates.TemplateResponse(
        request, "register.html", {"allow_signup": ALLOW_SIGNUP}
    )


@router.post("/register")
def register(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    ctx = {"allow_signup": ALLOW_SIGNUP, "email": email}
    if not ALLOW_SIGNUP:
        return templates.TemplateResponse(request, "register.html", ctx, status_code=403)
    email = email.strip().lower()
    if len(password) < 8:
        ctx["error"] = "Password must be at least 8 characters."
        return templates.TemplateResponse(request, "register.html", ctx, status_code=400)
    if db.scalar(select(User).where(User.email == email)):
        ctx["error"] = "An account with that email already exists."
        return templates.TemplateResponse(request, "register.html", ctx, status_code=400)
    user = User(email=email, password_hash=pwd.hash(password))
    db.add(user)
    db.commit()
    request.session["user_id"] = user.id
    request.session["last_active"] = int(time.time())
    return RedirectResponse("/dashboard", status_code=303)


def _safe_next_url(next_url: str) -> str:
    val = (next_url or "").strip()
    if val in ("/admin", "/slideshow"):
        return val
    return "/admin"


@router.get("/login")
def login_form(request: Request, user: User | None = Depends(current_user)):
    target = _safe_next_url(request.query_params.get("next", ""))
    if user:
        return RedirectResponse(target, status_code=303)
    return templates.TemplateResponse(
        request,
        "login.html",
        {
            "error": request.query_params.get("error"),
            "next_url": target if request.query_params.get("next") else "",
        },
    )


@router.post("/login")
def login(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    next_url: str = Form(""),
    db: Session = Depends(get_db),
):
    target = _safe_next_url(next_url)
    ip = get_client_ip(request)
    if login_limiter.is_limited(ip):
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "error": "Too many failed login attempts. Please try again in 15 minutes.",
                "next_url": next_url,
            },
            status_code=429,
        )
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if not user or not pwd.verify(password, user.password_hash):
        login_limiter.record(ip)
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "Invalid email or password.", "next_url": next_url},
            status_code=400,
        )
    login_limiter.reset(ip)
    request.session["slideshow_user_id"] = user.id
    if target == "/slideshow":
        # Slide Show login only grants Slide Show access; /admin still requires logging in
        request.session.pop("user_id", None)
        request.session.pop("last_active", None)
    else:
        request.session["user_id"] = user.id
        request.session["last_active"] = int(time.time())
    return RedirectResponse(target, status_code=303)


@router.post("/admin/password")
def change_password(
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    if not pwd.verify(current_password, user.password_hash):
        return RedirectResponse(
            "/admin?error=Current+password+is+incorrect.", status_code=303
        )
    if len(new_password) < 8:
        return RedirectResponse(
            "/admin?error=New+password+must+be+at+least+8+characters.", status_code=303
        )
    if new_password != confirm_password:
        return RedirectResponse(
            "/admin?error=New+passwords+do+not+match.", status_code=303
        )
    user.password_hash = pwd.hash(new_password)
    db.commit()
    return RedirectResponse(
        "/admin?notice=Password+updated+successfully.", status_code=303
    )


@router.post("/logout")
def logout(request: Request):
    scope = (request.query_params.get("scope") or "").strip().lower()
    if scope == "admin":
        # Idle timeout on /admin: lock Admin without killing an active /slideshow tab
        request.session.pop("user_id", None)
        request.session.pop("last_active", None)
    else:
        request.session.clear()
    return RedirectResponse("/", status_code=303)
