"""Request and response bodies of the authentication endpoints.

Request models forbid unknown fields, so a client cannot send ``role`` or ``is_active``.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.modules.authentication.passwords import MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH

# Deliberately simple: one "@", no spaces, a dot in the domain. Deliverability is not checked here.
Email = Annotated[
    str,
    StringConstraints(strip_whitespace=True, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$"),
]


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    email: Email
    password: Annotated[str, Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)]


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: Annotated[str, StringConstraints(strip_whitespace=True, max_length=254)]
    # A generous cap only protects the hasher from huge inputs. Wrong lengths fail as bad credentials.
    password: Annotated[str, Field(max_length=1024)]


class TokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int
