"""The Owner routes of one Bot's configuration: ``/v1/crew/owner/bots/{slug}``.

Each route wraps the handler of the dashboard route the Bot's profile already calls,
as ``GET /v1/crew/owner/bots`` wraps ``GET /api/members``:

- ``GET`` answers the Bot's row of ``GET /api/members``, from that handler: the
  roster ``GET /v1/crew/owner/bots`` serves, which the profile reads its fields from.
- ``PATCH`` is ``PUT /api/agents/{name}``: the same fields, checks and compare
  fields (``expected_approval_mode``, ``expected_kiro_agent``), and its body.
- ``DELETE`` is ``DELETE /api/agents/{name}``: the Bot's memory store stays.
- ``POST .../avatar`` is ``POST /api/agents/{name}/avatar``: it stages a picture
  that a ``PATCH`` with ``avatar: {"kind": "image", "promote": true, "token": ...}``,
  the token the upload answered, then puts in place.

The path names the Bot by its slug, the ``slug`` field of its row in
``GET /v1/crew/owner/bots``. Slugs are lossy, so where two Bots share one the
optional ``member`` query parameter (the row's exact ``name``) picks the Bot.

Who may call: the machine owner alone. :func:`owner_route` refuses an app credential
``403 owner_only`` and :func:`_host_owner_refusal` refuses a Shared Crew teammate
and a loopback internal caller, both before the body is read.

Where the profile's ``PUT`` ignores a field it does not know, ``PATCH`` answers
``400 invalid_request`` naming it in ``param``: a client that misspells a field
would otherwise get ``200`` and no change.

A ``PATCH`` that can give the Bot more trust (``approval_mode`` ``trust_reads`` or
``trust``, ``worker_conducts`` turned on) needs the scope ``bots:trust`` as well as
``bots:manage``; the machine owner's session holds both. Its audit row is written
before the twin runs and must land: a change that widens trust is never made
unrecorded.

Every write files one SEL row per changed field, with the real caller, the Bot,
the field and its value before and after. The ``/api`` audit middleware records only
the path, and a ``/v1`` request never reaches it.
"""

from __future__ import annotations

import asyncio
import functools
import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Final

from aiohttp import web
from multidict import CIMultiDict

from kiro_crew.dashboard.crew_api_errors import contract_error, request_id_for
from kiro_crew.dashboard.crew_api_grant_requests import _host_owner_refusal
from kiro_crew.dashboard.crew_api_owner import Handler, owner_route

#: The scope a trust-widening ``PATCH`` needs on top of the route's ``bots:manage``.
TRUST_SCOPE: Final = "bots:trust"

#: The fields ``PUT /api/agents/{name}`` reads (``agent_admin/crew_update.py``),
#: less ``memory_store`` and ``provision_memory``, which it always refuses.
PATCH_FIELDS: Final = frozenset(
    {
        "display_name",
        "description",
        "starters",
        "triggers",
        "source",
        "avatar",
        "model",
        "reasoning_effort",
        "worker_model",
        "worker_reasoning_effort",
        "max_workers",
        "worker_conducts",
        "acp_backend",
        "autocompact_pct",
        "workspace",
        "kiro_agent",
        "expected_kiro_agent",
        "approval_mode",
        "expected_approval_mode",
        "session_color",
        "starred",
        "star_order",
        "dashboard_card_send",
        "show_sessions_in_list",
    }
)
#: Each compare field and the field it guards.
_COMPARE_TARGETS: Final = {
    "expected_approval_mode": "approval_mode",
    "expected_kiro_agent": "kiro_agent",
}
#: Compare fields: read by the twin, never stored, so never audited as a change.
_COMPARE_FIELDS: Final = frozenset({"expected_kiro_agent", "expected_approval_mode"})
#: Settings ``PATCH`` writes that the ``GET /api/members`` row leaves out; the read adds them.
_READ_EXTRA_FIELDS: Final = ("acp_backend", "session_color")
#: The request headers that would make the roster answer 304 or gzip its body.
_CONDITIONAL_HEADERS: Final = frozenset({"accept-encoding", "if-none-match", "if-modified-since"})
#: How much of a row's ``resources`` the log keeps (``sel._MAX_ARG_LEN``, with room).
_RESOURCES_CHARS: Final = 480
#: How much of one value an audit row keeps.
_AUDIT_VALUE_CHARS: Final = 160


def _error(
    request: web.Request, status: int, code: str, message: str, param: str | None = None
) -> web.Response:
    response = contract_error(status, code, message, request_id_for(request))
    if param is not None and isinstance(response.body, (bytes, bytearray)):
        body = json.loads(response.body)
        body["error"]["param"] = param
        response.body = json.dumps(body).encode()
    return response


def _load_config() -> Any:
    from kiro_crew.config.loader import KiroCrewConfig

    return KiroCrewConfig.load()


async def _resolve_bot(request: web.Request) -> tuple[str, Any] | web.Response:
    """``(config name, loaded config)`` of the Bot the path names, or the refusal."""
    from kiro_crew.dashboard.handlers.members_access import _member_names_for_slug

    slug = request.match_info.get("slug", "")
    cfg = await asyncio.to_thread(_load_config)
    names = _member_names_for_slug(cfg, slug)
    member = request.query.get("member")
    if member is not None:
        names = [member] if member in names else []
    if not names:
        return _error(request, 404, "not_found", "no Bot has this slug", "slug")
    if len(names) > 1:
        return _error(
            request,
            409,
            "ambiguous_slug",
            "several Bots share this slug; name one in the member query parameter",
            "member",
        )
    return names[0], cfg


def trust_fields(body: Mapping[str, Any]) -> list[str]:
    """The fields of *body* that can give the Bot more trust than it has.

    ``approval_mode`` counts when it names any mode above ``normal``, and
    ``worker_conducts`` when it turns the switch on. Judged from the request alone,
    not from the Bot's current values: another save may land between this check and
    the twin's write, and the record must cover whatever the write then replaces. A
    value the twin will refuse as invalid counts for neither: the twin answers ``400``.
    """
    from kiro_crew.config.sections_agent_fields import MEMBER_APPROVAL_MODES

    out: list[str] = []
    if body.get("approval_mode") in MEMBER_APPROVAL_MODES[1:]:
        out.append("approval_mode")
    if body.get("worker_conducts") is True:
        out.append("worker_conducts")
    return out


def _shown(value: Any) -> str:
    """*value* as one audit string, whole, or its length when it is too long to keep.

    Never cut: a cut through a credential leaves a fragment the log's own redaction
    does not recognize, while a whole value is redacted when the log writes it.
    """
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
    return text if len(text) <= _AUDIT_VALUE_CHARS else _length_of(text)


def _length_of(text: str) -> str:
    return f"<{len(text)} characters>"


def _audit(
    request: web.Request,
    operation: str,
    outcome: str,
    resources: Mapping[str, Any],
    *,
    error: str = "",
    critical: bool = False,
) -> None:
    from kiro_crew.dashboard.origin import is_proxied_request
    from kiro_crew.sel import sel

    sel().log_api_access(
        caller=str(request.get("user") or "unknown"),
        forwarded=is_proxied_request(request),
        operation=operation,
        outcome=outcome,
        resources=_encoded(resources),
        error=error,
        critical=critical,
    )


async def _audit_soon(
    request: web.Request,
    operation: str,
    outcome: str,
    resources: Mapping[str, Any],
    *,
    error: str = "",
) -> None:
    """:func:`_audit` from the event loop: a direct enqueue while the log is warm.

    A log whose start failed retries it, with file reads, on the first write, so
    that write goes through a thread.
    """
    from kiro_crew.sel import sel_is_warm

    if sel_is_warm():
        _audit(request, operation, outcome, resources, error=error)
    else:
        await asyncio.to_thread(
            functools.partial(_audit, request, operation, outcome, resources, error=error)
        )


def _encoded(resources: Mapping[str, Any]) -> str:
    """*resources* as one JSON object that fits the log's line whole.

    ``bot`` and ``field`` come first. While the encoded object is too long, the
    longest strings are replaced by their length, the values before ``bot`` and
    ``field``: escaping can make a short value long, and the log cuts a line at
    :data:`_RESOURCES_CHARS`, which would leave the object unreadable.
    """
    first = {k: resources[k] for k in ("bot", "field") if k in resources}
    record = {**first, **{k: v for k, v in resources.items() if k not in first}}
    limit = _AUDIT_VALUE_CHARS
    while True:
        text = json.dumps(record, ensure_ascii=False)
        if len(text) <= _RESOURCES_CHARS or limit < 1:
            return text
        limit //= 2
        # A legacy name can be hundreds of characters, so ``bot`` and ``field`` give
        # way too once the values alone cannot make room.
        keep = first if limit >= 8 else {}
        record = {k: v if k in keep else _shortened(v, limit) for k, v in record.items()}


def _shortened(value: Any, limit: int) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return _length_of(value)
    if isinstance(value, dict):
        return {k: _shortened(v, limit) for k, v in value.items()}
    return value


def _expect_identity(request: web.Request, agent: Any) -> None:
    """Make the twin's write refuse a Bot re-made under the name since it was resolved.

    The twin checks the expectation against the record it holds under its lock and
    answers 409 ``changed_since_apply``. Only a Bot with a ``member_id`` carries one:
    the check reads "no id" as a mismatch, so a legacy Bot is addressed by name, as
    on ``/api/agents/{name}``.
    """
    member_id = str(getattr(agent, "member_id", "") or "")
    if member_id:
        from kiro_crew.dashboard.handlers.undo_identity_guard import (
            REQ_CARD_UNDO_CREWMATE_EXPECT,
        )

        request[REQ_CARD_UNDO_CREWMATE_EXPECT] = member_id


def _values(agent: Any, fields: list[str]) -> dict[str, Any]:
    return {f: getattr(agent, f, None) for f in fields}


#: How the Global memory line of a change made here names where it came from.
_VIA: Final = "via the Crew API"
#: The /api routes whose memory line a PATCH and a DELETE here write.
_PUT_ROUTE: Final = ("PUT", "/api/agents/{name}")
_DELETE_ROUTE: Final = ("DELETE", "/api/agents/{name}")


async def _memory_before(route: tuple[str, str], name: str, body: Any) -> Any:
    from kiro_crew.dashboard.handlers import change_cards

    return await change_cards._before_value(route, body, {"name": name})


def _memory_line(route: tuple[str, str], name: str, body: Any, before: Any) -> None:
    """The Global memory line the change-card hook writes for the same save on /api.

    The hook reads a route by its method and template, and this route's method and
    path parameter differ from its twin's, so the line is written here.
    """
    from kiro_crew.dashboard.handlers import change_cards

    change_cards._record_memory(route, {"name": name}, body, before, _VIA)


#: One route's own work, run after the Bot is resolved: (request, twin, name, config).
Step = Callable[[web.Request, Handler, str, Any], Awaitable[web.StreamResponse]]


def _bot_twin(twin: Handler, operation: str, step: Step) -> Handler:
    """The Owner twin of *twin*, for the Bot the path names, run through *step*.

    The machine owner alone; the Bot's config name goes in ``match_info["name"]``,
    where *twin* reads it.
    """

    async def _served(request: web.Request) -> web.StreamResponse:
        if (denied := await _host_owner_refusal(request, operation)) is not None:
            return denied
        from kiro_crew.dashboard.origin import mark_audit_claimed

        mark_audit_claimed(request)
        resolved = await _resolve_bot(request)
        if isinstance(resolved, web.Response):
            return resolved
        name, cfg = resolved
        request.match_info["name"] = name
        return await step(request, twin, name, cfg)

    # Names its twin without taking the twin's name and module, which belong to the
    # dashboard route alone.
    _served.__wrapped__ = twin  # type: ignore[attr-defined]
    return owner_route(_served, operation)


# ── the four routes ───────────────────────────────────────────────────────────

READ_OPERATION: Final = "crew_api.owner_bots.resolve"
UPDATE_OPERATION: Final = "crew_api.owner_bots.update"
DELETE_OPERATION: Final = "crew_api.owner_bots.delete"
AVATAR_OPERATION: Final = "crew_api.owner_bots.avatar"


async def _read(request: web.Request, twin: Handler, name: str, cfg: Any) -> web.StreamResponse:
    """The Bot's row of the ``GET /api/members`` roster, with ``acp_backend`` and
    ``session_color``, which the roster row leaves out."""
    # The roster answers 304 to a matching If-None-Match and gzips a large body; this
    # route reads the rows itself, so it asks for neither.
    headers = CIMultiDict(
        (k, v) for k, v in request.headers.items() if k.lower() not in _CONDITIONAL_HEADERS
    )
    response = await twin(request.clone(headers=headers))
    if response.status >= 400 or not isinstance(response, web.Response):
        return response
    roster = json.loads(response.body) if isinstance(response.body, (bytes, bytearray)) else {}
    slug = request.match_info["slug"]
    row = next(
        (r for r in roster.get("members", []) if r.get("slug") == slug and r.get("name") == name),
        None,
    )
    if row is None:
        return _error(request, 404, "not_found", "no Bot has this slug", "slug")
    # The roster row leaves out two settings PATCH writes; masked as the roster
    # masks its other record values.
    from kiro_crew.dashboard.handlers.agents import _roster_mask

    agent = cfg.agents[name]
    for field in _READ_EXTRA_FIELDS:
        row[field] = _roster_mask(str(getattr(agent, field, "") or ""))
    # The roster bounds ``source`` to a display category; PATCH stores what it is
    # sent, so a read-modify-write must get the stored value back or it would
    # rewrite an app Bot's source to the category.
    row["source"] = _roster_mask(str(agent.source or ""))
    return web.json_response(row)


async def _update(request: web.Request, twin: Handler, name: str, cfg: Any) -> web.StreamResponse:
    """``PUT /api/agents/{name}``, after the field and trust checks, audited per field."""
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError, LookupError):
        # LookupError: a charset in Content-Type that Python does not know.
        return _error(request, 400, "invalid_request", "the body is not JSON")
    if not isinstance(body, dict):
        return _error(request, 400, "invalid_request", "the body must be a JSON object")
    unknown = sorted(k for k in body if k not in PATCH_FIELDS)
    if unknown:
        return _error(
            request, 400, "invalid_request", f"unknown field {unknown[0]!r}", str(unknown[0])
        )
    from kiro_crew.dashboard.handlers.agents import _carries_mask

    for compare, target in _COMPARE_TARGETS.items():
        # The twin drops a masked value and reads a null compare as none, so either
        # would turn a compare-and-set into a plain write.
        if compare in body and (
            not isinstance(body[compare], str)
            or _carries_mask(body[compare])
            or _carries_mask(body.get(target))
        ):
            return _error(
                request,
                400,
                "invalid_request",
                f"{compare} and {target} must be plain strings, not masked values",
                compare,
            )
    if isinstance(body.get("workspace"), str) and not body["workspace"].strip():
        # The twin keeps the current workspace for a blank one.
        return _error(
            request, 400, "invalid_request", "workspace must name a workspace", "workspace"
        )
    if "expected_approval_mode" in body and "approval_mode" not in body:
        # The twin compares the mode only on a save that sets one.
        return _error(
            request,
            400,
            "invalid_request",
            "expected_approval_mode is compared only beside approval_mode",
            "expected_approval_mode",
        )
    if "expected_kiro_agent" in body and set(body) != {"kiro_agent", "expected_kiro_agent"}:
        # The twin compares the template only on a save that moves the template alone.
        return _error(
            request,
            400,
            "invalid_request",
            "expected_kiro_agent is compared only when kiro_agent is the one field changed",
            "expected_kiro_agent",
        )
    agent = cfg.agents[name]
    # The caller holds TRUST_SCOPE: only the machine owner's first-party session gets
    # here, and it holds every owner scope. shortcut: when a narrower owner credential
    # exists, refuse these fields 403 insufficient_scope here unless it holds the scope.
    widened = trust_fields(body)
    fields = sorted(k for k in body if k not in _COMPARE_FIELDS)
    if "starred" in body and "star_order" not in fields:
        # The twin clears the dock position of a Bot it unstars, so that change is
        # audited too.
        fields = sorted([*fields, "star_order"])
    before = _values(agent, fields)
    if widened:
        # Fail closed: a change that gives the Bot more trust is recorded before it
        # is made, and is not made when the record cannot be written.
        record = functools.partial(
            _audit,
            request,
            UPDATE_OPERATION,
            "requested",
            {
                "bot": name,
                "trust": widened,
                "before": {f: _shown(before[f]) for f in widened},
                "after": {f: _shown(body[f]) for f in widened},
            },
            critical=True,
        )
        try:
            await asyncio.to_thread(record)
        except (OSError, RuntimeError):
            # RuntimeError: the log cannot sign a row (a damaged key, SelHmacKeyTooShort).
            return _error(request, 503, "audit_unavailable", "the change could not be recorded")
    _expect_identity(request, agent)
    memory_before = await _memory_before(_PUT_ROUTE, name, body)
    response = await twin(request)
    if response.status >= 400:
        await _audit_soon(
            request,
            UPDATE_OPERATION,
            "error",
            {"bot": name, "fields": fields},
            error=f"status={response.status}",
        )
        return response
    _memory_line(_PUT_ROUTE, name, body, memory_before)
    stored = (await asyncio.to_thread(_load_config)).agents.get(name)
    if stored is None:
        # Removed between the save and this read: nothing to compare against.
        return response
    after = _values(stored, fields)
    for field in fields:
        if before.get(field) == after.get(field):
            continue
        await _audit_soon(
            request,
            UPDATE_OPERATION,
            "ok",
            {
                "bot": name,
                "field": field,
                "before": _shown(before.get(field)),
                "after": _shown(after.get(field)),
            },
        )
    return response


async def _delete(request: web.Request, twin: Handler, name: str, cfg: Any) -> web.StreamResponse:
    """``DELETE /api/agents/{name}``, audited with the name the Bot was shown under."""
    agent = cfg.agents[name]
    shown = str(getattr(agent, "display_name", "") or "")
    _expect_identity(request, agent)
    memory_before = await _memory_before(_DELETE_ROUTE, name, None)
    response = await twin(request)
    ok = response.status < 400
    if ok:
        _memory_line(_DELETE_ROUTE, name, None, memory_before)
    await _audit_soon(
        request,
        DELETE_OPERATION,
        "ok" if ok else "error",
        {"bot": name, "field": "bot", "before": _shown(shown or name), "after": ""},
        error="" if ok else f"status={response.status}",
    )
    return response


async def _avatar(request: web.Request, twin: Handler, name: str, cfg: Any) -> web.StreamResponse:
    """``POST /api/agents/{name}/avatar``: stages the picture, audited as staged."""
    _expect_identity(request, cfg.agents[name])
    response = await twin(request)
    ok = response.status < 400
    await _audit_soon(
        request,
        AVATAR_OPERATION,
        "ok" if ok else "error",
        {"bot": name, "field": "avatar", "before": "", "after": "staged"},
        error="" if ok else f"status={response.status}",
    )
    return response


def read_route(twin: Handler) -> Handler:
    """``GET /v1/crew/owner/bots/{slug}``, the twin of ``GET /api/members``."""
    return _bot_twin(twin, READ_OPERATION, _read)


def update_route(twin: Handler) -> Handler:
    """``PATCH /v1/crew/owner/bots/{slug}``, the twin of ``PUT /api/agents/{name}``."""
    return _bot_twin(twin, UPDATE_OPERATION, _update)


def delete_route(twin: Handler) -> Handler:
    """``DELETE /v1/crew/owner/bots/{slug}``, the twin of ``DELETE /api/agents/{name}``."""
    return _bot_twin(twin, DELETE_OPERATION, _delete)


def avatar_route(twin: Handler) -> Handler:
    """``POST /v1/crew/owner/bots/{slug}/avatar``, the twin of ``POST /api/agents/{name}/avatar``."""
    return _bot_twin(twin, AVATAR_OPERATION, _avatar)
