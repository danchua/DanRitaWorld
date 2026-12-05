from fastapi import APIRouter, Depends, Request

from .auth import current_user
from .models import User
from .templating import templates

router = APIRouter()


@router.get("/calculator")
def calculator_page(request: Request, user: User | None = Depends(current_user)):
    return templates.TemplateResponse(
        request,
        "calculator.html",
        {
            "user": user,
        },
    )
