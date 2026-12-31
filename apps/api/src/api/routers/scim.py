"""SCIM 2.0: an identity provider (Okta, Entra ID) provisions the people and groups of the
organization whose token it sends. Answers and refusals are SCIM's, not this API's."""

from __future__ import annotations

import json
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from api.auth.origin import public_origin
from api.services.inbound_body import bounded_body
from api.services.metrics import record_auth_failure
from api.services.scim_groups import (
    ScimGroup,
    create_group,
    delete_group,
    get_group,
    list_groups,
    patch_group,
    replace_group,
)
from api.services.scim_people import (
    ScimPerson,
    change_person,
    create_person,
    delete_person,
    get_person,
    list_people,
)
from api.services.scim_protocol import (
    ERROR_SCHEMA,
    GROUP_SCHEMA,
    LIST_SCHEMA,
    USER_SCHEMA,
    ScimError,
    group_in,
    user_in,
    user_patch,
)
from api.services.scim_tokens import organization_of

_PREFIX = "/v1/scim/v2"
_CONFIG_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"
_TYPE_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:ResourceType"
MAX_BODY_BYTES = 4 * 1024 * 1024
DEFAULT_PAGE, MAX_PAGE = 100, 200


class ScimResponse(JSONResponse):
    media_type = "application/scim+json"


def _refusal(status: int, detail: str, scim_type: str | None = None) -> ScimResponse:
    content = {"schemas": [ERROR_SCHEMA], "status": str(status), "detail": detail}
    if scim_type:
        content["scimType"] = scim_type
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return ScimResponse(content, status_code=status, headers=headers)


class ScimRoute(APIRoute):
    """Words every refusal of these routes as SCIM does."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def handle_as_scim(request: Request) -> Response:
            try:
                return await handle(request)
            except ScimError as err:
                return _refusal(err.status, err.detail, err.scim_type)
            except RequestValidationError as err:
                first = err.errors()[0]
                where = ".".join(str(part) for part in first["loc"][1:])
                return _refusal(400, f"{where}: {first['msg']}", "invalidValue")
            except HTTPException as err:
                return _refusal(err.status_code, str(err.detail))

        return handle_as_scim


router = APIRouter(
    prefix=_PREFIX,
    tags=["SCIM"],
    route_class=ScimRoute,
    default_response_class=ScimResponse,
)


def _scim_name(name: str) -> str:
    odd = {"resources": "Resources", "ref": "$ref", "schema_id": "schema"}
    return odd.get(name) or to_camel(name)


class _Scim(BaseModel):
    model_config = ConfigDict(alias_generator=_scim_name, populate_by_name=True)


class ScimMeta(_Scim):
    resource_type: str
    created: str
    last_modified: str
    location: str


class ScimName(_Scim):
    given_name: str = ""
    family_name: str = ""
    formatted: str = ""


class ScimEmail(_Scim):
    value: str
    type: str = "work"
    primary: bool = True


class ScimReference(_Scim):
    value: str = Field(..., description="The id of the user, or of the group")
    display: str
    ref: str


class ScimUserResource(_Scim):
    schemas: list[str] = [USER_SCHEMA]
    id: str
    external_id: str | None = None
    user_name: str | None = None
    name: ScimName | None = None
    display_name: str | None = None
    emails: list[ScimEmail] | None = None
    active: bool | None = Field(
        default=None, description="False too for a person an administrator removed"
    )
    groups: list[ScimReference] | None = None
    meta: ScimMeta | None = None


class ScimGroupResource(_Scim):
    schemas: list[str] = [GROUP_SCHEMA]
    id: str
    external_id: str | None = None
    display_name: str | None = None
    members: list[ScimReference] | None = None
    meta: ScimMeta | None = None


class ScimUserPage(_Scim):
    schemas: list[str] = [LIST_SCHEMA]
    total_results: int
    start_index: int
    items_per_page: int
    resources: list[ScimUserResource]


class ScimGroupPage(_Scim):
    schemas: list[str] = [LIST_SCHEMA]
    total_results: int
    start_index: int
    items_per_page: int
    resources: list[ScimGroupResource]


class Supported(_Scim):
    supported: bool


class BulkSupport(Supported):
    max_operations: int = 0
    max_payload_size: int = 0


class FilterSupport(Supported):
    max_results: int


class ScimAuthentication(_Scim):
    type: str
    name: str
    description: str


class ServiceProviderConfig(_Scim):
    schemas: list[str] = [_CONFIG_SCHEMA]
    patch: Supported
    bulk: BulkSupport
    filter: FilterSupport
    change_password: Supported
    sort: Supported
    etag: Supported
    authentication_schemes: list[ScimAuthentication]


class ScimResourceType(_Scim):
    schemas: list[str] = [_TYPE_SCHEMA]
    id: str
    name: str
    endpoint: str
    schema_id: str


class ScimResourceTypes(_Scim):
    schemas: list[str] = [LIST_SCHEMA]
    total_results: int
    resources: list[ScimResourceType]


@dataclass(frozen=True)
class _Provider:
    org_id: str
    db_mgr: Any
    base: str


async def _provider(request: Request) -> _Provider:
    db_mgr = getattr(request.app.state, "db_manager", None)
    if db_mgr is None or getattr(db_mgr, "session_factory", None) is None:
        raise ScimError(503, "Provisioning needs the PostgreSQL store.")
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    org_id = None
    if scheme.lower() == "bearer":
        org_id = await organization_of(db_mgr, token.strip())
    if org_id is None:
        record_auth_failure("invalid_credentials" if token else "missing_credentials")
        raise ScimError(401, "The SCIM token is not valid.")
    return _Provider(org_id, db_mgr, public_origin(request) + _PREFIX)


async def _body(request: Request, _: Annotated[_Provider, Depends(_provider)]) -> object:
    """What the provider sent, read once its token is known to be good."""
    try:
        return json.loads(await bounded_body(request, MAX_BODY_BYTES))
    except (ValueError, RecursionError) as err:
        raise ScimError(400, "The body is not JSON.", "invalidSyntax") from err


@dataclass(frozen=True)
class _Selection:
    """Which attributes to answer with (RFC 7644, 3.9)."""

    wanted: frozenset[str]
    unwanted: frozenset[str]

    def leaves(self, name: str) -> bool:
        return name.lower() in self.unwanted or bool(
            self.wanted and name.lower() not in self.wanted
        )

    def trim[Resource: (ScimUserResource, ScimGroupResource)](self, resource: Resource) -> Resource:
        for name, field in type(resource).model_fields.items():
            if name not in ("schemas", "id") and self.leaves(field.alias or name):
                setattr(resource, name, None)
        return resource


def _names(text: str) -> frozenset[str]:
    """Attribute names, each cut at the attribute it belongs to (``name.givenName``)."""
    listed = (part.strip().rsplit(":", 1)[-1] for part in text.split(","))
    return frozenset(name.split(".")[0].lower() for name in listed if name)


def _selection(
    attributes: str = Query(default="", description="Only these attributes, comma-separated"),
    excluded: str = Query(
        default="", alias="excludedAttributes", description="All but these, such as `members`"
    ),
) -> _Selection:
    return _Selection(_names(attributes), _names(excluded))


@dataclass(frozen=True)
class _Page:
    start: int
    count: int
    matching: str | None


def _page(
    matching: str | None = Query(
        default=None, alias="filter", description='`attribute eq "value"`, joined by `and`'
    ),
    start: int = Query(default=1, alias="startIndex", description="From 1"),
    count: int = Query(default=DEFAULT_PAGE, description=f"At most {MAX_PAGE}"),
) -> _Page:
    # The standard reads a value out of range as the nearest one in it.
    return _Page(min(max(start, 1), 2**31), min(max(count, 0), MAX_PAGE), matching)


_Caller = Annotated[_Provider, Depends(_provider)]
_Sent = Annotated[object, Depends(_body)]
_Asked = Annotated[_Selection, Depends(_selection)]
_Paged = Annotated[_Page, Depends(_page)]


def _takes(what: str) -> dict[str, Any]:
    """The body in the API reference: it is read by hand, as providers bend the standard."""
    schema = {"type": "object", "description": what}
    return {"requestBody": {"content": {"application/scim+json": {"schema": schema}}}}


_A_USER = _takes(
    "A SCIM User: `userName`, and optionally `externalId`, `name`, `displayName`, `emails`, "
    "`active`. Other attributes are ignored."
)
_A_GROUP = _takes(
    "A SCIM Group: `displayName`, and optionally `externalId` and `members`, by user id."
)
_A_PATCH = _takes("A SCIM PatchOp: `Operations`, each with `op`, `path` and `value`.")


def _time(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _user(provider: _Provider, person: ScimPerson) -> ScimUserResource:
    full_name = f"{person.given_name} {person.family_name}".strip()
    return ScimUserResource(
        id=person.id,
        external_id=person.external_id or None,
        user_name=person.user_name,
        name=ScimName(
            given_name=person.given_name,
            family_name=person.family_name,
            formatted=full_name or person.display_name,
        ),
        display_name=person.display_name or full_name or person.user_name,
        emails=[ScimEmail(value=person.email)] if person.email else [],
        active=person.active,
        groups=[
            ScimReference(value=group_id, display=name, ref=f"{provider.base}/Groups/{group_id}")
            for group_id, name in person.groups
        ],
        meta=ScimMeta(
            resource_type="User",
            created=_time(person.created_at),
            last_modified=_time(person.updated_at),
            location=f"{provider.base}/Users/{person.id}",
        ),
    )


def _group(provider: _Provider, group: ScimGroup) -> ScimGroupResource:
    return ScimGroupResource(
        id=group.id,
        external_id=group.external_id or None,
        display_name=group.display_name,
        members=[
            ScimReference(value=user_id, display=name, ref=f"{provider.base}/Users/{user_id}")
            for user_id, name in group.members
        ],
        meta=ScimMeta(
            resource_type="Group",
            created=_time(group.created_at),
            last_modified=_time(group.updated_at),
            location=f"{provider.base}/Groups/{group.id}",
        ),
    )


@router.get("/ServiceProviderConfig", response_model=ServiceProviderConfig)
async def get_service_provider_config(_: _Caller) -> ServiceProviderConfig:
    """What this SCIM service supports."""
    return ServiceProviderConfig(
        patch=Supported(supported=True),
        bulk=BulkSupport(supported=False),
        filter=FilterSupport(supported=True, max_results=MAX_PAGE),
        change_password=Supported(supported=False),
        sort=Supported(supported=False),
        etag=Supported(supported=False),
        authentication_schemes=[
            ScimAuthentication(
                type="oauthbearertoken",
                name="Bearer token",
                description="A token made under Settings > Members & teams.",
            )
        ],
    )


@router.get("/ResourceTypes", response_model=ScimResourceTypes)
async def get_resource_types(_: _Caller) -> ScimResourceTypes:
    """The two kinds of resource: users and groups."""
    types = [
        ScimResourceType(id="User", name="User", endpoint="/Users", schema_id=USER_SCHEMA),
        ScimResourceType(id="Group", name="Group", endpoint="/Groups", schema_id=GROUP_SCHEMA),
    ]
    return ScimResourceTypes(total_results=len(types), resources=types)


@router.get("/Users", response_model=ScimUserPage, response_model_exclude_none=True)
async def get_scim_users(provider: _Caller, page: _Paged, asked: _Asked) -> ScimUserPage:
    """The people the provider provisioned. Filters: `userName`, `externalId`, `id`,
    `displayName`, `emails.value`, `active`."""
    people, total = await list_people(
        provider.db_mgr,
        provider.org_id,
        matching=page.matching,
        start=page.start,
        count=page.count,
    )
    return ScimUserPage(
        total_results=total,
        start_index=page.start,
        items_per_page=len(people),
        resources=[asked.trim(_user(provider, person)) for person in people],
    )


@router.post(
    "/Users",
    response_model=ScimUserResource,
    response_model_exclude_none=True,
    status_code=201,
    openapi_extra=_A_USER,
)
async def post_scim_user(
    provider: _Caller, body: _Sent, request: Request, response: Response
) -> ScimUserResource:
    """Provision a person. They enter the organization at their first sign-in with the address,
    or keep the membership they have. Refused (409) when the `userName` is taken, and for
    somebody an administrator removed, whom only an invitation lets back."""
    made = _user(provider, await create_person(request.app, provider.org_id, user_in(body)))
    response.headers["Location"] = f"{provider.base}/Users/{made.id}"
    return made


@router.get("/Users/{user_id}", response_model=ScimUserResource, response_model_exclude_none=True)
async def get_scim_user(user_id: str, provider: _Caller, asked: _Asked) -> ScimUserResource:
    """One provisioned person."""
    found = await get_person(provider.db_mgr, provider.org_id, _id(user_id))
    return asked.trim(_user(provider, found))


@router.put(
    "/Users/{user_id}",
    response_model=ScimUserResource,
    response_model_exclude_none=True,
    openapi_extra=_A_USER,
)
async def put_scim_user(
    user_id: str, provider: _Caller, body: _Sent, request: Request
) -> ScimUserResource:
    """Replace what is known of a person; `active` changes their access as `PATCH` does, and
    leaves it alone when it is not sent."""
    said = user_in(body)
    return _user(provider, await change_person(request.app, provider.org_id, _id(user_id), said))


@router.patch(
    "/Users/{user_id}",
    response_model=ScimUserResource,
    response_model_exclude_none=True,
    openapi_extra=_A_PATCH,
)
async def patch_scim_user(
    user_id: str, provider: _Caller, body: _Sent, request: Request
) -> ScimUserResource:
    """Change a person. `active: false` ends their access as removing a member does: sign-ins,
    API tokens, keys and runners stop, personal missions are paused, within 15 seconds.
    `active: true` gives the access back, not what was revoked. Refused (409) for the last owner
    or administrator, and to activate somebody an administrator removed."""
    said = user_patch(body)
    return _user(provider, await change_person(request.app, provider.org_id, _id(user_id), said))


@router.delete("/Users/{user_id}", status_code=204, response_class=Response)
async def delete_scim_user(user_id: str, provider: _Caller, request: Request) -> None:
    """End a person's access, as `active: false` does, and forget what was provisioned."""
    await delete_person(request.app, provider.org_id, _id(user_id))


@router.get("/Groups", response_model=ScimGroupPage, response_model_exclude_none=True)
async def get_scim_groups(provider: _Caller, page: _Paged, asked: _Asked) -> ScimGroupPage:
    """The groups the provider pushed. Filters: `displayName`, `externalId`, `id`, `members`."""
    groups, total = await list_groups(
        provider.db_mgr,
        provider.org_id,
        matching=page.matching,
        start=page.start,
        count=page.count,
        with_members=not asked.leaves("members"),
    )
    return ScimGroupPage(
        total_results=total,
        start_index=page.start,
        items_per_page=len(groups),
        resources=[asked.trim(_group(provider, group)) for group in groups],
    )


@router.post(
    "/Groups",
    response_model=ScimGroupResource,
    response_model_exclude_none=True,
    status_code=201,
    openapi_extra=_A_GROUP,
)
async def post_scim_group(provider: _Caller, body: _Sent, response: Response) -> ScimGroupResource:
    """Push a group. It gives a role or teams only as an administrator said under
    `/v1/admin/identity-provider`. Refused (409) when the name is taken."""
    group = await create_group(provider.db_mgr, provider.org_id, group_in(body))
    response.headers["Location"] = f"{provider.base}/Groups/{group.id}"
    return _group(provider, group)


@router.get(
    "/Groups/{group_id}", response_model=ScimGroupResource, response_model_exclude_none=True
)
async def get_scim_group(group_id: str, provider: _Caller, asked: _Asked) -> ScimGroupResource:
    """One group, with its members unless `excludedAttributes=members`."""
    group = await get_group(
        provider.db_mgr,
        provider.org_id,
        _id(group_id),
        with_members=not asked.leaves("members"),
    )
    return asked.trim(_group(provider, group))


@router.put(
    "/Groups/{group_id}",
    response_model=ScimGroupResource,
    response_model_exclude_none=True,
    openapi_extra=_A_GROUP,
)
async def put_scim_group(group_id: str, provider: _Caller, body: _Sent) -> ScimGroupResource:
    """Replace a group: its name and everybody in it."""
    state = group_in(body)
    group = await replace_group(provider.db_mgr, provider.org_id, _id(group_id), state)
    return _group(provider, group)


@router.patch(
    "/Groups/{group_id}",
    response_model=ScimGroupResource,
    response_model_exclude_none=True,
    openapi_extra=_A_PATCH,
)
async def patch_scim_group(group_id: str, provider: _Caller, body: _Sent) -> ScimGroupResource:
    """Rename a group, or add, remove or replace people in it; what the group gives them follows
    at once."""
    return _group(
        provider, await patch_group(provider.db_mgr, provider.org_id, _id(group_id), body)
    )


@router.delete("/Groups/{group_id}", status_code=204, response_class=Response)
async def delete_scim_group(group_id: str, provider: _Caller) -> None:
    """Delete a group: what it gave its people is taken back."""
    await delete_group(provider.db_mgr, provider.org_id, _id(group_id))


def _id(raw: str) -> str:
    """An id from a path; PostgreSQL refuses a NUL, which nobody's id has."""
    if "\x00" in raw:
        raise ScimError(404, "Not found.")
    return raw
