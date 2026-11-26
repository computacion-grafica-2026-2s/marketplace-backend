"""Route: GET /auth/me."""

from typing import Annotated

from fastapi import APIRouter, Depends

from app.modules.authentication.dependencies import require_user
from app.modules.users.models import User
from app.modules.users.schemas import UserResponse

router = APIRouter(prefix="/auth", tags=["auth"])


@router.get("/me", response_model=UserResponse)
def get_me(user: Annotated[User, Depends(require_user)]) -> UserResponse:
    return UserResponse.model_validate(user)
