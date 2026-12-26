from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Body, Depends, Response, status
from fastapi.security import OAuth2PasswordRequestForm

from api.deps import AuthServiceDep, MetaDep, PrincipalDep, TokenDep
from schemas.auth import ChangePasswordRequest, LogoutRequest, MeResponse, RefreshRequest, TokenResponse

router = APIRouter(prefix="/auth", tags=["auth"])


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


@router.post("/token", response_model=TokenResponse)
def login(
    response: Response,
    form: Annotated[OAuth2PasswordRequestForm, Depends()],
    auth: AuthServiceDep,
    meta: MetaDep,
) -> TokenResponse:
    """OAuth2 password flow (local simulation). Returns a short-lived JWT and a refresh token."""
    pair = auth.login(form.username[:64], form.password[:256], meta)
    _no_store(response)
    return TokenResponse(access_token=pair.access_token, refresh_token=pair.refresh_token,
                         token_type=pair.token_type, expires_in=pair.expires_in)


@router.post("/refresh", response_model=TokenResponse)
def refresh(response: Response, body: RefreshRequest, auth: AuthServiceDep, meta: MetaDep) -> TokenResponse:
    """Rotate a refresh token. Re-using a rotated token revokes the whole session family."""
    pair = auth.refresh(body.refresh_token, meta)
    _no_store(response)
    return TokenResponse(access_token=pair.access_token, refresh_token=pair.refresh_token,
                         token_type=pair.token_type, expires_in=pair.expires_in)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    principal: PrincipalDep,
    token: TokenDep,
    auth: AuthServiceDep,
    meta: MetaDep,
    body: Annotated[LogoutRequest | None, Body()] = None,
) -> Response:
    """Revoke the current access token and, if supplied, the refresh-token session."""
    auth.logout(token or "", body.refresh_token if body else None, meta)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/me", response_model=MeResponse)
def me(principal: PrincipalDep) -> MeResponse:
    return MeResponse(id=principal.user_id, username=principal.username,
                      roles=sorted(principal.roles), permissions=sorted(principal.permissions))


@router.post("/change-password", status_code=status.HTTP_204_NO_CONTENT)
def change_password(body: ChangePasswordRequest, principal: PrincipalDep, auth: AuthServiceDep,
                    meta: MetaDep) -> Response:
    """Change own password. All existing sessions are revoked; log in again afterwards."""
    auth.change_password(principal.user_id, body.current_password, body.new_password, meta)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
