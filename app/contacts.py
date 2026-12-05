from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Form
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from .auth import current_user
from .db import get_db
from .models import Contact, User

router = APIRouter(prefix="/admin/contacts")


@router.post("")
def create_contact(
    name: str = Form(...),
    phone: str = Form(""),
    email: str = Form(""),
    address: str = Form(""),
    notes: str = Form(""),
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    clean_name = name.strip()[:150]
    if not clean_name:
        return RedirectResponse(
            "/admin?error=Contact+name+is+required.#contacts", status_code=303
        )
    now = datetime.now(timezone.utc)
    db.add(
        Contact(
            name=clean_name,
            phone=phone.strip()[:60],
            email=email.strip()[:200],
            address=address.strip()[:500],
            notes=notes.strip()[:300],
            created_at=now,
            updated_at=now,
        )
    )
    db.commit()
    return RedirectResponse("/admin?notice=Contact+saved.#contacts", status_code=303)


@router.post("/{contact_id}/update")
def update_contact(
    contact_id: int,
    name: str = Form(...),
    phone: str = Form(""),
    email: str = Form(""),
    address: str = Form(""),
    notes: str = Form(""),
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    contact = db.get(Contact, contact_id)
    if not contact:
        return RedirectResponse(
            "/admin?error=Contact+not+found.#contacts", status_code=303
        )
    clean_name = name.strip()[:150]
    if not clean_name:
        return RedirectResponse(
            "/admin?error=Contact+name+is+required.#contacts", status_code=303
        )
    contact.name = clean_name
    contact.phone = phone.strip()[:60]
    contact.email = email.strip()[:200]
    contact.address = address.strip()[:500]
    contact.notes = notes.strip()[:300]
    contact.updated_at = datetime.now(timezone.utc)
    db.commit()
    return RedirectResponse("/admin?notice=Contact+updated.#contacts", status_code=303)


@router.post("/{contact_id}/delete")
def delete_contact(
    contact_id: int,
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    contact = db.get(Contact, contact_id)
    if contact:
        db.delete(contact)
        db.commit()
    return RedirectResponse("/admin?notice=Contact+deleted.#contacts", status_code=303)
