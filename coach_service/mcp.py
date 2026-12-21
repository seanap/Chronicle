"""Small stateless Streamable HTTP adapter for the same authenticated Coach actions."""

import base64

from flask import current_app, request

from .web_auth import READ, WRITE, authorized, config, web

MODERN = "2026-07-28"
LEGACY = ["2025-11-25", "2025-06-18", "2025-03-26"]
VERSIONS = [MODERN, *LEGACY]
PREFIX = "io.modelcontextprotocol/"


def _object(props, required):
    return dict(type="object", properties=props, required=required, additionalProperties=False)


def _array(item, count):
    return {"type": "array", "items": item, "maxItems": count}


def schemas():
    from .engine import OPS

    integer = {"type": "integer"}
    string = {"type": "string"}
    date = {"type": "string", "format": "date"}
    number = {"type": "number"}
    query = {
        "op": {"type": "string", "enum": sorted(set(OPS) - {"compare"})},
        "date": date,
        "since": date,
        "topic": {"type": "string", "enum": sorted(OPS)},
        "workout_code": string,
        "race_time": string,
        "distance": {
            "type": "string",
            "enum": ["1mi", "2mi", "5k", "10k", "15k", "10mi", "hm", "marathon"],
        },
        "part": {"type": "string", "enum": ["day", "morning", "afternoon", "evening"]},
        "sport": string,
        "surface": {"type": "string", "enum": ["any", "outdoor", "indoor"]},
        "baseline": date,
        "months_ago": integer,
        "min_grade_pct": number,
        "min_runs": integer,
        "target_s": number,
        "group_by": string,
        "search":string,"muscle":string,"equipment":string,"offset":integer,
        "weight": {"type": "string", "enum": ["block", "run"]},
        "bins": _array(number, 13),
        "pair": _array(string, 2),
        "id": string,
        "limit": integer,
        "days": integer,
        "calendar": {"type": "boolean"},
        "cols": _array(string, 14),
        "offset": integer,
        "a": integer,
        "b": integer,
        "duration": integer,
        "starts": _array(integer, 8),
        "sensitivity": {"type": "boolean"},
        "seconds": {"oneOf": [integer, _array(integer, 10)]},
        "by": {"type": "string", "enum": ["W", "m"]},
        "distance_m": number,
        "block_s": integer,
        "exclude_m": integer,
        "filters": {"type": "object", "additionalProperties": _array(number, 2)},
        "stats": _array(string, 6),
        "fast_mps": number,
        "warmup_s": integer,
        "lag_s": integer,
        "segments": _array(_object({"id": string, "a": integer, "b": integer}, ["id", "a", "b"]), 2),
    }
    inner = _object(query, ["op"])
    query = {**query, "op": {"type": "string", "enum": sorted(OPS)}, "queries": _array(inner, 4)}
    step = _object(
        {
            "type": {"type": "string", "enum": ["warmup", "run", "recovery", "rest", "cooldown"]},
            "duration": {"type": "string", "description": "structured_run also accepts lap, remaining, 140bpm, 250watts. e.g. 10min, 60s, 400m, 5km or 1mi"},
            "target": {"type": "string", "description": "structured_run uses free, pace:420-430 (s/mi), bpm:z2, watts:z3, rpm:180 or pace:$MP+15 with refs {pace:MP:420}. Legacy H(z2) or Chronicle pace P($strength)"},
            "repeat": integer,
            "recovery": string, "instructions": string,
        },
        ["type", "duration"],
    )
    group = _object({"between_only": {"type":"boolean"}, "repeat": integer, "steps": _array(step, 30)}, ["repeat", "steps"])
    exercise=_object({"exercise":string,"reps":integer,"seconds":integer,"kg":number,"instructions":string},["exercise"])
    lift=_object({**exercise["properties"],"sets":integer,"rest_s":integer,"superset":_array(exercise,6)},[])
    plan = _object(
        {
            "date_local": date,
            "planned_miles": number,
            "workout_code": string,
            "workout": _object(
                {"label": string, "type":string, "description":string, "refs":{"type":"object","additionalProperties":{"oneOf":[number,{"const":"goal"}]}}, "steps": _array({"oneOf": [step, group, lift]}, 30)}, ["label", "steps"]
            ),
        },
        ["date_local", "planned_miles"],
    )
    approval = _object(
        {"draft_id": string, "version": string, "confirmed": {"type": "boolean", "const": True}},
        ["draft_id", "version", "confirmed"],
    )
    return {
        "query": _object(query, ["op"]),
        "preview": {"oneOf":[plan,_object({"templates":_array({"oneOf":[string,plan["properties"]["workout"]]},42),"calendar":_array({"type":"array","items":{"type":["string","number"]},"description":"[date, zero-based template index, miles] or [rest date]"},42)},["templates","calendar"])]},
        "apply": approval,
        "garmin": approval,
        "status": _object({"draft_id": string}, ["draft_id"]),
    }


DESCRIPTIONS = {
    "query": "Read Chronicle running analytics or Plan. Start with capabilities. Dates are local YYYY-MM-DD. Plan starts on date, other ranges end on date. Never infer rest from incomplete coverage.",
    "preview": "Validate and save a 30-minute draft for one new run or strength workout (zero miles, see exercises). Supply an existing workout_code or a new workout with structured steps. No plan change or Garmin delivery.",
    "apply": "Append the exact preview to Chronicle Plan only after explicit user approval of its date, mileage, and steps. No Garmin delivery.",
    "garmin": "Queue the saved workout for the Garmin calendar only after separate explicit user approval. Check status for remote verification.",
    "status": "Read the approved plan and Garmin delivery status by draft_id. Only verified confirms a remote calendar match.",
}


def tools(scopes, current):
    result = []
    for action, schema in schemas().items():
        write = action in ("apply", "garmin")
        if write and WRITE not in scopes:
            continue
        if action == "garmin" and not (current.enable_coach_garmin_sync and current.enable_garmin):
            continue
        result.append(
            dict(
                name="chronicle_" + action,
                description=DESCRIPTIONS[action],
                inputSchema=schema,
                annotations=dict(
                    readOnlyHint=action in ("query", "status"),
                    destructiveHint=write,
                    idempotentHint=action != "preview",
                    openWorldHint=action == "garmin",
                ),
                securitySchemes=[{"type": "oauth2", "scopes": [READ, WRITE] if write else [READ]}],
            )
        )
    return result


def _invoke(current, op, arguments):
    from .api import invoke
    from .store import compact

    data, status = invoke(current, op, arguments, "chatgpt")
    text = compact(data)
    if len(text.encode()) > 7900:
        text, status = '{"error":"narrow query"}', 400
    return dict(content=[{"type": "text", "text": text}], isError=status >= 400)


def _name_header():
    name = request.headers.get("Mcp-Name", "")
    if name.startswith("=?base64?") and name.endswith("?="):
        try:
            return base64.b64decode(name[9:-2], validate=True).decode()
        except ValueError:
            return ""
    return name


@web.post("/mcp")
def mcp():
    from .engine import strict_json
    from .store import VERSION

    current, origin, allowed = config()
    if request.headers.get("Origin") not in (None, origin, "https://chatgpt.com"):
        return {"error": "Origin denied"}, 403
    scopes = authorized(current, origin, allowed)
    if not scopes or READ not in scopes:
        return (
            {"error": "Authentication required"},
            401,
            {
                "WWW-Authenticate": f'Bearer resource_metadata="{origin}/.well-known/oauth-protected-resource/mcp", scope="{" ".join(allowed)}"'
            },
        )
    if request.mimetype != "application/json" or not 0 < (request.content_length or 0) <= 16384:
        return {"error": "Expected bounded JSON"}, 400
    rid = None

    def error(code, message, status=400, **extra):
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "error": {"code": code, "message": message, **extra},
        }, status

    try:
        packet = strict_json(request.get_data(cache=False), limit=16384)
    except (ValueError, RecursionError):
        return error(-32700, "Parse error")
    method = packet.get("method")
    params = packet.get("params", {})
    if (
        packet.get("jsonrpc") != "2.0"
        or not isinstance(method, str)
        or not isinstance(params, dict)
        or type(packet.get("id", 0)) not in (int, str)
        or len(str(packet.get("id", ""))) > 128
    ):
        return error(-32600, "Invalid request")
    rid = packet.get("id")
    header = request.headers.get("MCP-Protocol-Version")
    meta = params.get("_meta", {})
    if not isinstance(meta, dict):
        return error(-32602, "Invalid metadata")
    version = meta.get(PREFIX + "protocolVersion") or header
    modern = version == MODERN
    if header and version != header:
        return error(-32001, "Header mismatch")
    if version and (not isinstance(version, str) or len(version) > 32 or version not in VERSIONS):
        return error(-32022, "Unsupported protocol version", data={"supported": VERSIONS})
    if modern and (
        header != MODERN
        or meta.get(PREFIX + "protocolVersion") != MODERN
        or request.headers.get("Mcp-Method") != method
        or (method == "tools/call" and _name_header() != params.get("name"))
    ):
        return error(-32001, "Header mismatch")
    if modern and any(
        not isinstance(meta.get(PREFIX + key), dict) for key in ("clientInfo", "clientCapabilities")
    ):
        return error(-32602, "Missing client metadata")
    if rid is None:
        if not modern and method.startswith("notifications/"):
            return "", 202
        return error(-32600, "Request id required")
    server = {"name": "chronicle", "version": VERSION}
    capabilities = {"tools": {}}
    if method == "initialize" and not modern:
        requested = params.get("protocolVersion")
        result = {
            "protocolVersion": requested if requested in LEGACY else LEGACY[0],
            "serverInfo": server,
            "capabilities": capabilities,
        }
    elif method == "server/discover" and modern:
        result = {
            "supportedVersions": VERSIONS,
            "capabilities": capabilities,
            "_meta": {PREFIX + "serverInfo": server},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": tools(scopes, current)}
    elif method == "tools/call":
        name = params.get("name")
        if name not in [t["name"] for t in tools(scopes, current)]:
            return error(-32602, "Unknown tool or access denied", 200)
        result = _invoke(current, name.removeprefix("chronicle_"), params.get("arguments", {}))
    else:
        return error(-32601, "Method not found", 200)
    if modern:
        result["resultType"] = "complete"
    packet = {"jsonrpc": "2.0", "id": rid, "result": result}
    if method == "tools/call":
        response = current_app.json.response(packet)
        if len(response.get_data()) > 8192:
            result.update(content=[{"type": "text", "text": '{"error":"narrow query"}'}], isError=True)
            return packet
        return response
    return packet
