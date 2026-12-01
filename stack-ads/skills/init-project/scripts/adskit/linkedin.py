"""LinkedIn Marketing API (REST) calls: campaign groups, campaigns, creatives, reports and the OAuth sign-in.

Everything created here starts as a DRAFT, LinkedIn's "not eligible for serving" state. The API has no
validate-only mode and no official MCP server, so the toolkit's own rules (adskit.guards) are the only check
before a write.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import re
import urllib.parse
from pathlib import Path

from . import guards
from .core import RE_ENV_LINE, AdsError, HttpError, Refused, join_url, read_file, request, set_env_value

API_ROOT = "https://api.linkedin.com/rest"
AUTH_URL = "https://www.linkedin.com/oauth/v2/authorization"
TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
SCOPES = "rw_ads r_ads r_ads_reporting w_organization_social"
DEFAULT_REDIRECT = "https://example.com/"
DEFAULT_FIELDS = "impressions,clicks,costInLocalCurrency,landingPageClicks,externalWebsiteConversions,oneClickLeads"
PIVOT = re.compile(r"[A-Z][A-Z_]*")
FIELD = re.compile(r"[A-Za-z][A-Za-z0-9]*")
GRANULARITY = ("ALL", "DAILY", "MONTHLY", "YEARLY")
# What the toolkit switches: the kind, the REST collection and the field that holds its status.
OBJECTS = {"campaignGroup": ("adCampaignGroups", "status"), "campaign": ("adCampaigns", "status"),
           "creative": ("creatives", "intendedStatus")}
ENTITY_TYPES = {"adCampaignGroups": "campaignGroup", "adCampaigns": "campaign", "creatives": "creative"}
LOGIN = "python3 ads/tools/ads.py linkedin login"
HINTS = {
    400: "compare the body with the field table of the endpoint; a DRAFT object postpones some checks until it is switched on",
    401: "the access token is invalid, expired or revoked: run %s again" % LOGIN,
    403: "the app has no Advertising API access for this call, the signed-in member has no suitable role on the ad "
         "account, or the ad account was not added to the app in the developer portal (Products, Advertising API: "
         "the test ad account has to be added there too)",
    404: "the object does not exist, or it belongs to another ad account",
    426: "this LinkedIn-Version is no longer supported: set api.linkedin in ads/config.json to a newer version",
    429: "too many requests for this app: slow down and retry later",
}


def today():
    return datetime.datetime.now(datetime.timezone.utc).date()


# ── ids and placeholders ─────────────────────────────────────────────────

def _id(ctx, name):
    return ctx.key(name).strip().rsplit(":", 1)[-1]


def account(ctx):
    return _id(ctx, "LINKEDIN_AD_ACCOUNT_ID")


def account_urn(ctx):
    return "urn:li:sponsoredAccount:" + account(ctx)


def organization(ctx):
    return _id(ctx, "LINKEDIN_ORGANIZATION_ID")


def organization_urn(ctx):
    return "urn:li:organization:" + organization(ctx)


def expand_str(ctx, value):
    """Replace {account}, {account_urn} and {organization_urn} with what ads/.env holds."""
    if "{" not in value:
        return value
    for placeholder, make in (("{account_urn}", account_urn), ("{account}", account), ("{organization_urn}", organization_urn)):
        if placeholder in value:
            value = value.replace(placeholder, make(ctx))
    return value


def expand_all(ctx, value):
    if isinstance(value, dict):
        return {k: expand_all(ctx, v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_all(ctx, v) for v in value]
    return expand_str(ctx, value) if isinstance(value, str) else value


# ── sign-in and tokens ───────────────────────────────────────────────────

def redirect_uri(ctx):
    return ctx.key("LINKEDIN_REDIRECT_URI", required=False).strip() or DEFAULT_REDIRECT


def _state(ctx):
    """A fixed value per app, so the pasted address can be checked without keeping anything between two commands."""
    return hashlib.sha256((ctx.key("LINKEDIN_CLIENT_ID") + ":stack-ads").encode("utf-8")).hexdigest()[:16]


def login_url(ctx):
    query = {"response_type": "code", "client_id": ctx.key("LINKEDIN_CLIENT_ID"), "redirect_uri": redirect_uri(ctx),
             "state": _state(ctx), "scope": SCOPES}
    return AUTH_URL + "?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote)


def _unset(ctx, name):
    path = Path(ctx.ws) / ".env"
    if path.is_file():
        kept = [line for line in path.read_text(encoding="utf-8").splitlines()
                if not ((m := RE_ENV_LINE.match(line)) and m.group(1) == name and not line.lstrip().startswith("#"))]
        path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    ctx.env.pop(name, None)


def _store(ctx, reply, keep_refresh):
    """Keep the tokens of a token reply in ads/.env. Returns (stored names, expiry date, refresh token seen)."""
    token = reply.get("access_token")
    if not token:
        raise AdsError("LinkedIn returned no access token", "run %s again" % LOGIN)
    expires = (today() + datetime.timedelta(seconds=int(reply.get("expires_in") or 5184000))).isoformat()
    values = {"LINKEDIN_ACCESS_TOKEN": token, "LINKEDIN_TOKEN_EXPIRES": expires}
    if reply.get("refresh_token"):
        values["LINKEDIN_REFRESH_TOKEN"] = reply["refresh_token"]
    for name, value in values.items():
        set_env_value(ctx.ws, name, value)
        ctx.env[name] = value
    if not reply.get("refresh_token") and not keep_refresh:
        _unset(ctx, "LINKEDIN_REFRESH_TOKEN")      # one that belongs to an earlier sign-in would mislead
    return list(values), expires, bool(reply.get("refresh_token"))


def _token_call(ctx, form, what, hint):
    try:
        return request("POST", TOKEN_URL, data=form, timeout=60).json()
    except HttpError as exc:
        reply = exc.json() or {}
        text = ": ".join(str(reply[k]) for k in ("error", "error_description") if reply.get(k)) or exc.message
        raise AdsError("LinkedIn did not accept %s: %s" % (what, text), hint)


def login_exchange(ctx, redirect_url):
    """Trade the code in the pasted address for an access token (and a refresh token, when LinkedIn issues one)."""
    text = redirect_url.strip()
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(text).query)
    if "error" in query:
        raise AdsError("LinkedIn returned %s%s" % (query["error"][0], ": " + query["error_description"][0] if query.get("error_description") else ""),
                       "open the link of %s again and allow access" % LOGIN)
    bare = text if text and "=" not in text and "/" not in text else ""
    code = query.get("code", [bare])[0]
    if not code:
        raise Refused("no code found in the pasted address", "paste the whole address the browser ended on")
    if "state" in query and query["state"][0] != _state(ctx):
        raise Refused("the state in the pasted address is not the one of this app", "run %s again and use the new link" % LOGIN)
    reply = _token_call(ctx, {"grant_type": "authorization_code", "code": code, "client_id": ctx.key("LINKEDIN_CLIENT_ID"),
                              "client_secret": ctx.key("LINKEDIN_CLIENT_SECRET"), "redirect_uri": redirect_uri(ctx)},
                        "the code", "a code works once and for 30 minutes: run %s again and use a fresh address" % LOGIN)
    stored, expires, refresh = _store(ctx, reply, keep_refresh=False)
    out = {"stored": stored, "scope": reply.get("scope", ""), "expires": expires, "refresh_token": refresh}
    if refresh:
        out["note"] = "the access token is renewed with the refresh token when it runs out"
    else:
        # A Development-tier app got a refresh token on 2026-12-01; this branch is for an app that does not.
        out["note"] = "no refresh token was issued: run %s again before %s (the access token lasts 60 days)" % (LOGIN, expires)
    return out


def refresh(ctx):
    reply = _token_call(ctx, {"grant_type": "refresh_token", "refresh_token": ctx.key("LINKEDIN_REFRESH_TOKEN"),
                              "client_id": ctx.key("LINKEDIN_CLIENT_ID"), "client_secret": ctx.key("LINKEDIN_CLIENT_SECRET")},
                        "the refresh token", "run %s to sign in again" % LOGIN)
    _store(ctx, reply, keep_refresh=True)
    return ctx.env["LINKEDIN_ACCESS_TOKEN"]


def _expiry(ctx):
    try:
        return datetime.date.fromisoformat(ctx.key("LINKEDIN_TOKEN_EXPIRES", required=False).strip())
    except ValueError:
        return None


def fresh_token(ctx):
    """The access token, renewed first when its date has come and a refresh token exists."""
    due = _expiry(ctx)
    if due and today() >= due:
        if ctx.key("LINKEDIN_REFRESH_TOKEN", required=False):
            return refresh(ctx)
        raise AdsError("the LinkedIn access token expired on %s" % due.isoformat(), "run %s and open the link it prints" % LOGIN)
    return ctx.key("LINKEDIN_ACCESS_TOKEN")


# ── requests ─────────────────────────────────────────────────────────────

def url(ctx, route):
    return join_url(API_ROOT, route)


def headers(ctx):
    return {"Authorization": "Bearer " + fresh_token(ctx), "LinkedIn-Version": ctx.api("linkedin"),
            "X-Restli-Protocol-Version": "2.0.0"}


def explain(exc):
    """A LinkedIn error as one line with its code, its message and the input it names, plus the next step."""
    exc.http_status = exc.status
    exc.uncertain = exc.status >= 500                 # LinkedIn-side failure: a write may have landed
    payload = exc.json()
    if not isinstance(payload, dict):
        return exc
    text = "LinkedIn error %s" % exc.status
    if payload.get("code"):
        text += " " + str(payload["code"])
    if payload.get("serviceErrorCode") is not None:
        text += " (serviceErrorCode %s)" % payload["serviceErrorCode"]
    if payload.get("message"):
        text += ": " + str(payload["message"])
    details = payload.get("errorDetails")
    inputs = []
    listed = details.get("inputErrors") if isinstance(details, dict) else None
    for item in listed or []:
        if isinstance(item, dict):
            where = ((item.get("input") or {}).get("inputPath") or {}).get("fieldPath")
            what = item.get("description") or item.get("code") or ""
            inputs.append("%s: %s" % (where, what) if where else str(what))
    if inputs:
        text += " [" + "; ".join(inputs[:5]) + "]"
    elif details:
        text += " " + json.dumps(details, ensure_ascii=False)[:300]
    failure = AdsError(text, HINTS.get(exc.status, ""))
    failure.http_status, failure.uncertain = exc.status, exc.uncertain
    return failure


def _json(resp):
    return resp.json() if resp.raw.strip() else {}


def created_id(response_headers):
    """The id of what a POST created: LinkedIn sends it in a header, the body is empty."""
    found = {str(k).lower(): v for k, v in dict(response_headers or {}).items()}
    for name in ("x-restli-id", "x-linkedin-id"):
        if found.get(name):
            return str(found[name])
    return None


def _query(params):
    """REST.li syntax: (, ) , and : stay as they are, a value may carry its own %-escapes (List(urn%3Ali%3A...))."""
    parts = []
    for key, value in (params or {}).items():
        if isinstance(value, bool):
            value = "true" if value else "false"
        parts.append("%s=%s" % (urllib.parse.quote(str(key), safe=""), urllib.parse.quote(str(value), safe="(),:%")))
    return "&".join(parts)


def _call(ctx, method, route, query=None, body=None, extra=None, timeout=120):
    sent = headers(ctx)
    sent.update(extra or {})
    target = url(ctx, route)
    if query:
        target += ("&" if "?" in target else "?") + query
    try:
        resp = request(method, target, headers=sent, json_body=body, timeout=timeout)
    except HttpError as exc:
        raise explain(exc)
    return _json(resp), resp.headers


def get(ctx, path, params=None):
    route = expand_str(ctx, guards.linkedin_path(path))
    return _call(ctx, "GET", route, _query(expand_all(ctx, params or {})))[0]


def entity_type(route):
    """ledger type of what a create route makes: campaignGroup, campaign, creative or post."""
    parts = str(route).split("?")[0].strip("/").split("/")
    if parts[0] == "adAccounts" and len(parts) == 3:
        return ENTITY_TYPES.get(parts[2])
    return "post" if parts == ["posts"] else None


def _write(ctx, method, path, body, yes, activate, preview, plan):
    route = expand_str(ctx, guards.linkedin_path(path))
    body = expand_all(ctx, dict(body)) if body is not None else None
    summary = guards.linkedin_request(method, route, body, guards.for_platform(ctx.config, "linkedin"),
                                      activate=activate or (preview and not yes), plan=plan, account=account(ctx))
    if not yes:
        out = {"dry_run": True, "summary": summary, "would_send": {"method": method, "path": route, "body": body},
               "note": "LinkedIn has no validate-only mode: this call is checked by the toolkit only"}
        warning = guards.activation_note(summary, activate)
        if warning:
            out["note"] = "%s. %s" % (warning, out["note"])
        return out
    extra = {"X-RestLi-Method": "PARTIAL_UPDATE"} if method == "PARTIAL_UPDATE" else None
    data, reply = _call(ctx, "DELETE" if method == "DELETE" else "POST", route, body=body, extra=extra)
    ident = created_id(reply) if method == "POST" else None
    if ident and entity_type(route) in ("campaignGroup", "campaign"):
        ident = ident.rsplit(":", 1)[-1]          # these two are numbers; the URN form is built where it is needed
    return {"summary": summary, "data": data, "id": ident}


def post(ctx, path, body=None, yes=False, activate=False, preview=False, plan=False):
    """A create. Shown unless yes is set. preview: a single command shown without --yes may describe a call that
    switches delivery on; sending it still needs activate. plan=True holds a launch step to creating new objects."""
    return _write(ctx, "POST", path, body, yes, activate, preview, plan)


def patch(ctx, path, body, yes=False, activate=False, preview=False):
    """A PARTIAL_UPDATE: POST with X-RestLi-Method and {"patch": {"$set": {...}}}."""
    return _write(ctx, "PARTIAL_UPDATE", path, body, yes, activate, preview, False)


def delete(ctx, path, yes=False):
    return _write(ctx, "DELETE", path, None, yes, False, False, False)


def upload_image(ctx, file, yes=False):
    """Register an image for the organization and send its bytes to the upload address; returns the image URN."""
    path = Path(file)
    content = read_file(path)
    owner = organization_urn(ctx)
    if not yes:
        return {"dry_run": True, "would_upload": str(path), "bytes": len(content), "to": owner}
    body = {"initializeUploadRequest": {"owner": owner}}
    route = "images?action=initializeUpload"
    guards.linkedin_request("POST", route, body, guards.for_platform(ctx.config, "linkedin"), plan=True, account=account(ctx))
    value = _call(ctx, "POST", route, body=body)[0].get("value") or {}
    if not value.get("uploadUrl") or not value.get("image"):
        raise AdsError("LinkedIn returned no upload address", "run the upload again; nothing was stored")
    try:
        # UNCONFIRMED: the headers of the PUT. The documented example sends only the bearer token; the content type is a guess.
        request("PUT", value["uploadUrl"], headers={"Authorization": "Bearer " + fresh_token(ctx),
                                                    "Content-Type": "application/octet-stream"}, data=content, timeout=900)
    except HttpError as exc:
        raise explain(exc)
    return {"image": value["image"], "bytes": len(content)}


def report(ctx, start, end, pivot="CAMPAIGN", fields=None, granularity="ALL"):
    """adAnalytics rows of the ad account: one per pivot value (and day, with DAILY)."""
    try:
        first, last = datetime.date.fromisoformat(start), datetime.date.fromisoformat(end)
    except (TypeError, ValueError):
        raise Refused("dates are written YYYY-MM-DD, got %r and %r" % (start, end))
    if last < first:
        raise Refused("the end date %s is before the start date %s" % (end, start))
    pivot = pivot or "CAMPAIGN"
    if not PIVOT.fullmatch(pivot):
        raise Refused("unknown pivot %r: use CAMPAIGN, CAMPAIGN_GROUP, CREATIVE, ACCOUNT and so on, in capitals" % pivot)
    if granularity not in GRANULARITY:
        raise Refused("unknown granularity %r; use one of %s" % (granularity, ", ".join(GRANULARITY)))
    names = [f.strip() for f in (fields or DEFAULT_FIELDS).split(",") if f.strip()]
    if not names or not all(FIELD.fullmatch(f) for f in names):
        raise Refused("fields are a comma list of metric names, such as impressions,clicks")
    # adAnalytics returns only the fields it is asked for: without these a row has no campaign id and no dates,
    # and launch diagnose counted 974 live impressions as 0 (2026-12-01).
    names += [f for f in ("pivotValues", "dateRange") if f not in names]

    def day(value):
        return "(year:%d,month:%d,day:%d)" % (value.year, value.month, value.day)

    query = ("q=analytics&pivot=%s&timeGranularity=%s&dateRange=(start:%s,end:%s)&accounts=List(urn%%3Ali%%3AsponsoredAccount%%3A%s)"
             "&fields=%s" % (pivot, granularity, day(first), day(last), account(ctx), ",".join(names)))
    data = _call(ctx, "GET", "adAnalytics", query)[0]
    rows = []
    for element in data.get("elements") or []:
        row = {}
        pivots = element.get("pivotValues") or []
        if pivots:
            row["pivot"], row["id"] = pivots[0], str(pivots[0]).rsplit(":", 1)[-1]
        for key, part in (("start", "start"), ("end", "end")):
            when = (element.get("dateRange") or {}).get(part)
            if when:
                row[key] = "%04d-%02d-%02d" % (when["year"], when["month"], when["day"])
        row.update({k: v for k, v in element.items() if k not in ("pivotValues", "dateRange")})
        rows.append(row)
    return rows


# ── objects the launch engine switches ───────────────────────────────────

def object_path(kind, ident):
    if kind not in OBJECTS:
        raise Refused("cannot switch a %s: use a campaign group, a campaign or a creative" % kind)
    collection = OBJECTS[kind][0]
    ident = str(ident)
    if kind == "creative":
        ident = urllib.parse.quote(ident if ident.startswith("urn:") else "urn:li:sponsoredCreative:" + ident, safe="")
    else:
        ident = ident.rsplit(":", 1)[-1]
    return "adAccounts/{account}/%s/%s" % (collection, ident)


def current_status(ctx, kind, ident):
    return get(ctx, object_path(kind, ident)).get(OBJECTS[kind][1])


def set_status(ctx, kind, ident, status, yes=False):
    """Switch a campaign group, a campaign or a creative. A draft is not paused: it does not serve already."""
    route, field = object_path(kind, ident), OBJECTS[kind][1]
    if status == "PAUSED" and current_status(ctx, kind, ident) == "DRAFT":
        return {"skipped": "%s %s is a DRAFT: it does not serve, so there is nothing to pause" % (kind, ident)}
    return patch(ctx, route, {"patch": {"$set": {field: status}}}, yes=yes, activate=status not in guards.LINKEDIN_OFF)


def remove(ctx, kind, ident, yes=False):
    """DELETE while the object is a DRAFT; anything that was switched on is archived instead.

    A group, a campaign and a creative that had run were archived on a real ad account on 2026-12-01.
    """
    route, field = object_path(kind, ident), OBJECTS[kind][1]
    if current_status(ctx, kind, ident) == "DRAFT":
        if not yes:
            return {"dry_run": True, "would": "DELETE %s" % route, "removed": "deleted"}
        return dict(delete(ctx, route, yes=True) or {}, removed="deleted")
    if not yes:
        return {"dry_run": True, "would": "set %s to ARCHIVED on %s" % (field, route), "removed": "archived"}
    # A campaign that ran (ACTIVE, PAUSED, COMPLETED) took ARCHIVED on 2026-12-01; it cannot be deleted.
    return dict(patch(ctx, route, {"patch": {"$set": {field: "ARCHIVED"}}}, yes=True) or {}, removed="archived")


def create_test_account(ctx, name=None, currency=None, yes=False):
    """The one test ad account an app may have: it never serves and is never billed."""
    body = {"name": name or "stack-ads test account", "currency": (currency or guards.for_platform(ctx.config, "linkedin")
                                                                   .get("project", {}).get("currency", "USD")).upper(),
            "type": "BUSINESS", "test": True, "reference": organization_urn(ctx)}
    out = post(ctx, "adAccounts", body, yes=yes)
    if not yes:
        return out
    return {"id": out["id"], "note": "set LINKEDIN_AD_ACCOUNT_ID=%s in ads/.env to work on it" % out["id"]}


# ── look-ups ─────────────────────────────────────────────────────────────

def account_info(ctx):
    """One read-only look at the account: a line for people and the currency the account is billed in."""
    info = get(ctx, "adAccounts/{account}")
    note = "ad account %s, currency %s, status %s, serving %s" % (
        info.get("name", "?"), info.get("currency"), info.get("status"), ",".join(info.get("servingStatuses") or []) or "not reported")
    if info.get("test"):
        note += " (a test account: it never serves)"
    return {"note": note, "currency": info.get("currency")}


def check(ctx):
    note = account_info(ctx)["note"]
    due = _expiry(ctx)
    if due and (due - today()).days <= 7 and not ctx.key("LINKEDIN_REFRESH_TOKEN", required=False):
        note += "; the access token expires on %s: run %s again before then" % (due.isoformat(), LOGIN)
    return note
