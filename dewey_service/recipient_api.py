"""Own-account credential operations; public ingress never exposes admin token lists."""

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from dewey_service.recipient_identity import recipient_font_size
from dewey_service.registry_access import principal
from dewey_service.share_context import require_share_context, require_share_ingress


class RecipientTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    lifetime_days: int = Field(default=30, ge=1, le=365)


class FontPreference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    font_size_offset_px: StrictInt


def recipient_home(request, templates):
    require_share_ingress(request)
    actor = getattr(request.state, "registry_principal", None)
    if actor is None or not actor.email_verified:
        return RedirectResponse("/auth/login?next=%2F", status_code=303)
    if actor.service:
        raise HTTPException(403, "A registered recipient is required")
    return templates.TemplateResponse(
        request=request,
        name="recipient_home.html",
        context={"email": actor.email},
        headers={"Cache-Control": "no-store"},
    )


def attach_recipient_account(app, service, templates):
    @app.get(
        "/api/v2/recipient/shares",
        tags=["Recipient shares"],
        dependencies=[Depends(principal), Depends(require_share_context)],
    )
    def shares(
        response: Response,
        page: int = Query(1, ge=1),
        page_size: int = Query(50, ge=1, le=100),
        include_expired: bool = False,
    ):
        response.headers["Cache-Control"] = "no-store"
        return service.list_recipient_shares(
            page=page, page_size=page_size, include_expired=include_expired
        )

    router = APIRouter(
        prefix="/api/v2/recipient/tokens",
        tags=["Recipient credentials"],
        dependencies=[Depends(principal), Depends(require_share_context)],
    )

    @router.get("")
    def tokens():
        return service.registry_tokens(own_only=True)

    @router.post("", status_code=201)
    def create_token(data: RecipientTokenRequest):
        return service.issue_registry_token(
            name=data.name, lifetime_days=data.lifetime_days, role="READ_ONLY", recipient_only=True
        )

    @router.post("/{token_euid}/revoke")
    def revoke_token(token_euid: str):
        return service.revoke_registry_token(token_euid, own_only=True)

    app.include_router(router)

    @app.get("/recipient/account", include_in_schema=False)
    def account(request: Request, view: str | None = None):
        require_share_ingress(request)
        actor = getattr(request.state, "registry_principal", None)
        if actor is None or not actor.email_verified:
            return RedirectResponse("/auth/login?next=%2Frecipient%2Faccount", status_code=303)
        if actor.service:
            raise HTTPException(403, "A registered recipient is required")
        if view in {"appearance", "appearance.css"}:
            require_share_context()
            offset = recipient_font_size(request.app.state.settings, actor)
            headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
            if view == "appearance.css":
                css = f"@media screen {{ :root {{ --dayhoff-font-offset: {offset}px; }} }}"
                return Response(css, media_type="text/css", headers=headers)
            return JSONResponse({"font_size_offset_px": offset}, headers=headers)
        return templates.TemplateResponse(
            request=request, name="recipient_account.html", context={"email": actor.email}
        )

    @app.post("/recipient/account", include_in_schema=False)
    def save_text_size(request: Request, preference: FontPreference):
        require_share_ingress(request)
        require_share_context()
        if request.headers.get("origin") != request.app.state.settings.share_application_origin:
            raise HTTPException(403, "Use the signed-in Dewey account page to change text size")
        offset = recipient_font_size(
            request.app.state.settings, principal(), new_offset=preference.font_size_offset_px
        )
        return JSONResponse(
            {"font_size_offset_px": offset}, headers={"Cache-Control": "private, no-store"}
        )
