"""Public user representation. It never contains the password hash."""

import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    email: str
    role: Literal["CUSTOMER", "ADMIN"]
