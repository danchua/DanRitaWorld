import os
import secrets
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from . import models  # noqa: F401  (register models)
from .auth import current_user, router as auth_router
from .db import Base, engine
from .templating import templates

Base.metadata.create_all(bind=engine)

SECRET_KEY = os.getenv("SECRET_KEY") or secrets.token_urlsafe(32)
HTTPS_ONLY = os.getenv("HTTPS_ONLY", "false").lower() == "true"

app = FastAPI(title="DanRitaWorld")
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    https_only=HTTPS_ONLY,
    same_site="lax",
    max_age=60 * 60 * 24 * 14,
)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
app.include_router(auth_router)


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.get("/")
def index(request: Request, user=Depends(current_user)):
    return templates.TemplateResponse(request, "index.html", {"user": user})


@app.get("/dashboard")
def dashboard(request: Request, user=Depends(current_user)):
    if not user:
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse(request, "dashboard.html", {"user": user})
