import os

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from passlib.context import CryptContext
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import get_db
from .models import User
from .templating import templates

router = APIRouter()
pwd = CryptContext(schemes=["bcrypt"], deprecated="auto")
ALLOW_SIGNUP = os.getenv("ALLOW_SIGNUP", "true").lower() == "true"


def current_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    uid = request.session.get("user_id")
    return db.get(User, uid) if uid else None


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
    return RedirectResponse("/dashboard", status_code=303)


@router.get("/login")
def login_form(request: Request):
    return templates.TemplateResponse(request, "login.html", {})


@router.post("/login")
def login(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if not user or not pwd.verify(password, user.password_hash):
        return templates.TemplateResponse(
            request, "login.html",
            {"error": "Invalid email or password.", "email": email},
            status_code=400,
        )
    request.session["user_id"] = user.id
    return RedirectResponse("/dashboard", status_code=303)


@router.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)
