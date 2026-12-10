"""ElevenLabs: voice-over for video creatives, with the voice chosen to fit the ad.

There is no endpoint that recommends a voice for a brief. The choice is a ranked search over the
voices of the account and the public Voice Library; label values (tone, accent, use case) are read
from what the API returns, and the only value built in is the use case "advertisement". Voice ids
and model ids are never built in: the model comes from GET /v1/models, a voice from a search.
"""
from __future__ import annotations

import base64
import math
import re
import urllib.parse
from pathlib import Path

from .core import AdsError, HttpError, Refused, join_url, request, slug

ROOT = "https://api.elevenlabs.io"
DEFAULT_USE_CASE = "advertisement"
MIN_HITS = 3                      # fewer matches than this and the filters are relaxed
RELAX_ORDER = ("tones", "age", "use_case", "accent")
RE_VERSION = re.compile(r"_v(\d+)(?:_(\d+))?")
RE_VOICE_ID = re.compile(r"^[A-Za-z0-9]{20}$")
RE_TAG = re.compile(r"\[[^\]]*\]")
SRT_LINE_CHARS = 32
SRT_LINE_SECONDS = 2.5


# ── HTTP ─────────────────────────────────────────────────────────────────

def _call(ctx, method, path, params=None, body=None, raw=False, timeout=120, accept=None):
    """One call. raw=True returns the Response (audio, headers), else the decoded JSON."""
    headers = {"xi-api-key": ctx.key("ELEVENLABS_API_KEY")}
    if accept:
        headers["Accept"] = accept
    try:
        resp = request(method, join_url(ROOT, path), headers=headers, params=params, json_body=body, timeout=timeout)
    except HttpError as exc:
        raise _error(exc)
    return resp if raw else resp.json()


def _error(exc):
    """An HTTP error as an AdsError that says what to do about it."""
    payload = exc.json()
    detail = payload.get("detail") if isinstance(payload, dict) else None
    code, kind, message, request_id = "", "", "", ""
    if isinstance(detail, dict):
        code, kind = str(detail.get("code") or ""), str(detail.get("type") or "")
        message, request_id = str(detail.get("message") or ""), str(detail.get("request_id") or "")
    elif isinstance(detail, list) and detail:
        first = detail[0] if isinstance(detail[0], dict) else {}
        kind, code = "validation_error", str(first.get("type") or "validation_error")
        message = str(first.get("msg") or detail[0])
        if first.get("loc"):
            message += " (field %s)" % ".".join(str(x) for x in first["loc"])
    elif isinstance(detail, str):
        message = detail
    message = message or exc.body.strip()[:300]
    hint = ""
    if exc.status == 401 or code in ("invalid_api_key", "missing_api_key"):
        hint = "the key is wrong or was deleted: create a new one at https://elevenlabs.io/app/developers/api-keys"
    elif exc.status == 402 or code == "insufficient_credits":
        hint = "no characters left on the plan: run doctor --live --only elevenlabs to see the balance, then top up or wait for the reset"
    elif code == "insufficient_permissions":
        hint = ("the key lacks a permission: edit it and tick Text to Speech, Voices (read and write), Models (read), "
                "User (read), Voice Library add and Voice Generation")
    elif code in ("subscription_required", "voice_access_denied", "model_access_denied") or exc.status == 403:
        hint = ("this needs a paid plan or a permission the key lacks: the free plan cannot use Voice Library voices through the "
                "API and has no commercial licence; pick a voice of the account (voices search) or upgrade")
    elif exc.status == 404 or code in ("voice_not_found", "model_not_found"):
        hint = "no such voice or model for this account: run voices search, or models --provider elevenlabs"
    elif exc.status == 409 or kind == "conflict":
        hint = "a previous generation is still in progress: wait a few seconds and send the same request again"
    elif exc.status == 429 or code in ("concurrent_limit_exceeded", "rate_limit_exceeded"):
        hint = "too many requests at once for the plan: wait a few seconds and retry, or send them one by one"
    elif code in ("text_too_long", "empty_text") or exc.status in (400, 422):
        hint = "the request was refused as invalid: read the message above, shorten or fix the text or the setting it names"
    label = code or kind or str(exc.status)
    text = "ElevenLabs error %s: %s" % (label, message)
    if request_id:
        text += " (request %s)" % request_id
    return AdsError(text, hint)


def _header(resp, name):
    headers = getattr(resp, "headers", None) or {}
    for key in (name, name.title(), name.lower()):
        value = headers.get(key)
        if value not in (None, ""):
            return value
    return None


# ── account ──────────────────────────────────────────────────────────────

def subscription(ctx):
    data = _call(ctx, "GET", "/v1/user/subscription")
    tier = str(data.get("tier") or "")
    limit, used = data.get("character_limit"), data.get("character_count")
    left = limit - used if isinstance(limit, (int, float)) and isinstance(used, (int, float)) else None
    return {"tier": tier, "status": data.get("status"), "characters_left": left, "character_limit": limit,
            "voice_slots_used": data.get("voice_slots_used"), "voice_limit": data.get("voice_limit"),
            "commercial": tier.lower() != "free", "library_via_api": tier.lower() != "free",
            "can_clone": bool(data.get("can_use_instant_voice_cloning"))}


def _safe_subscription(ctx):
    try:
        return subscription(ctx), None
    except AdsError as exc:
        return None, "the plan could not be read (%s): the free-plan rules were not checked" % exc.message


def check(ctx):
    """doctor --live: one read-only call; the line says what the plan allows."""
    sub = subscription(ctx)
    left = "unknown" if sub["characters_left"] is None else "{:,}".format(int(sub["characters_left"]))
    text = "plan %s, %s characters left, commercial licence %s, voice slots %s/%s" % (
        sub["tier"] or "unknown", left, "yes" if sub["commercial"] else "no", sub["voice_slots_used"], sub["voice_limit"])
    if not sub["commercial"]:
        text += "; WARNING: the free plan has no commercial licence and no Voice Library voices through the API"
    return text


# ── models ───────────────────────────────────────────────────────────────

def _version(model_id):
    found = RE_VERSION.search(model_id)
    if not found:
        return 0.0
    return float("%s.%s" % (found.group(1), found.group(2) or "0"))


def rank(row):
    """Higher is better for a final voice-over: the newest family, and not its fast or conversational variants."""
    model_id = row["id"]
    score = _version(model_id)
    if any(word in model_id for word in ("turbo", "flash", "conversational")):
        score -= 0.6
    if "turbo_v2" in model_id:
        score -= 1.0                       # the old Turbo line is deprecated
    if row.get("alpha"):
        score -= 100
    return score


def models(ctx):
    """Text-to-speech models the key can use, as {provider, id, kind, name, ...} rows."""
    data = _call(ctx, "GET", "/v1/models")
    rows = []
    for item in data if isinstance(data, list) else []:
        if not item.get("can_do_text_to_speech") or not item.get("model_id"):
            continue
        languages = []
        for lang in item.get("languages") or []:
            languages.append(lang.get("language_id") if isinstance(lang, dict) else str(lang))
        multiplier = (item.get("model_rates") or {}).get("character_cost_multiplier")
        rows.append({"provider": "elevenlabs", "id": item["model_id"], "kind": "speech", "name": item.get("name"),
                     "languages": [x for x in languages if x], "max_characters": item.get("maximum_text_length_per_request"),
                     "cost_multiplier": multiplier if isinstance(multiplier, (int, float)) else 1.0,
                     "alpha": bool(item.get("requires_alpha_access"))})
    return rows


def pick_speech(rows):
    if not rows:
        raise AdsError("ElevenLabs lists no text-to-speech model for this key", "check the key permissions (Models: read)")
    return max(rows, key=rank)["id"]


def draft_model(rows, chosen):
    """A cheaper model of the same family for drafts: chosen + '_turbo' when listed, else the cheapest of that version."""
    ids = {row["id"]: row for row in rows}
    if chosen + "_turbo" in ids:
        return chosen + "_turbo"
    version = _version(chosen)
    family = [row for row in rows if _version(row["id"]) == version] or rows
    cheapest = min(family, key=lambda r: (r["cost_multiplier"], -rank(r)))
    return cheapest["id"] if cheapest["cost_multiplier"] < ids.get(chosen, {"cost_multiplier": 1.0})["cost_multiplier"] else chosen


# ── voices ───────────────────────────────────────────────────────────────

def _lang(value):
    return re.split(r"[-_]", str(value or "").strip().lower())[0]


def _norm(text):
    return str(text or "").strip().lower()


def _account_row(item):
    labels = item.get("labels") or {}
    verified = [_lang(v.get("language")) for v in item.get("verified_languages") or [] if isinstance(v, dict)]
    sharing = item.get("sharing") or {}
    return {"source": "account", "voice_id": item.get("voice_id"), "name": item.get("name"),
            "gender": labels.get("gender", ""), "age": labels.get("age", ""), "accent": labels.get("accent", ""),
            "language": _lang(labels.get("language")), "verified_languages": [x for x in verified if x],
            "use_case": labels.get("use_case", ""), "descriptive": labels.get("descriptive", ""),
            "category": item.get("category", ""), "preview_url": item.get("preview_url"),
            "notice_period": sharing.get("notice_period"), "rate": sharing.get("rate"),
            "free_users_allowed": sharing.get("free_users_allowed", True), "cloned_by_count": 0}


def _library_row(item):
    verified = [_lang(v.get("language")) for v in item.get("verified_languages") or [] if isinstance(v, dict)]
    return {"source": "library", "voice_id": item.get("voice_id"), "public_owner_id": item.get("public_owner_id"),
            "name": item.get("name"), "gender": item.get("gender", ""), "age": item.get("age", ""),
            "accent": item.get("accent", ""), "language": _lang(item.get("language")),
            "verified_languages": [x for x in verified if x], "use_case": item.get("use_case", ""),
            "descriptive": item.get("descriptive", ""), "category": item.get("category", ""),
            "preview_url": item.get("preview_url"), "notice_period": item.get("notice_period"), "rate": item.get("rate"),
            "free_users_allowed": item.get("free_users_allowed", True), "cloned_by_count": item.get("cloned_by_count") or 0,
            "in_account": bool(item.get("is_added_by_user"))}


def account_voices(ctx, query=None):
    params = {"page_size": 100}
    if query:
        params["search"] = query
    data = _call(ctx, "GET", "/v2/voices", params=params)
    return [_account_row(v) for v in data.get("voices", []) if v.get("voice_id")]


def library_voices(ctx, language, gender=None, age=None, accent=None, use_case=None, tones=(), query=None):
    # The API writes gender, age, accent and use case in lower case (seen live on 2026-12-09).
    params = {"page_size": 30, "sort": "trending", "include_custom_rates": "false", "include_live_moderated": "false",
              "language": _lang(language)}
    for name, value in (("gender", gender), ("age", age), ("accent", accent), ("use_cases", use_case)):
        if value:
            params[name] = _norm(value)
    if tones:
        params["descriptives"] = [_norm(t) for t in tones]
    if query:
        params["search"] = query
    data = _call(ctx, "GET", "/v1/shared-voices", params=params)
    return [_library_row(v) for v in data.get("voices", []) if v.get("voice_id")]


def score(row, language, gender, age, accent, use_case, tones, commercial=True):
    """(score, why) of one voice against the brief, or None when it cannot be used."""
    language = _lang(language)
    why, points = [], 0.0
    if row["language"] == language:
        points += 4
        why.append("language %s" % language)
    elif language in row["verified_languages"]:
        points += 2.5
        why.append("verified for %s" % language)
    elif row["language"] and row["source"] == "account":
        return None
    if gender:
        if row["gender"] and _norm(row["gender"]) != _norm(gender):
            return None
        if row["gender"]:
            points += 2
            why.append("gender %s" % _norm(gender))
    if not commercial and row["free_users_allowed"] is False:
        return None
    if use_case and _norm(row["use_case"]) == _norm(use_case):
        points += 2
        why.append("use case %s" % _norm(use_case))
    for tone in tones:
        if _norm(tone) and _norm(tone) == _norm(row["descriptive"]):
            points += 1.5
            why.append("tone %s" % _norm(tone))
    if age and _norm(row["age"]) == _norm(age):
        points += 1
        why.append("age %s" % _norm(age))
    if accent and _norm(row["accent"]) == _norm(accent):
        points += 1
        why.append("accent %s" % _norm(accent))
    if row["category"] == "professional":
        points += 1.5
        why.append("professional voice")
    elif row["category"] == "high_quality":
        points += 1
        why.append("high quality")
    if row["source"] == "account" or row.get("in_account"):
        points += 1
        why.append("already in your account")
    crowd = row["cloned_by_count"] or 0
    if crowd:
        points += min(2.0, 0.5 * math.log10(1 + crowd))
        why.append("%d clones" % crowd)
    if isinstance(row["notice_period"], (int, float)) and row["notice_period"] >= 365:
        points += 1
        why.append("%d day notice period" % row["notice_period"])
    if isinstance(row["rate"], (int, float)) and row["rate"] > 1:
        points -= 2
        why.append("costs %.1fx credits" % row["rate"])
    return points, ", ".join(why)


def search(ctx, language, gender=None, age=None, accent=None, use_case=DEFAULT_USE_CASE, tones=(), query=None, limit=5,
           library=True):
    """Ranked voices for a brief. Returns {voices, dropped, notes, plan}; each voice carries `why` and `preview_url`."""
    if not language:
        raise Refused("which language is the voice-over in?", "pass --language, or set project.languages in ads/config.json")
    sub, note = _safe_subscription(ctx)
    notes = [note] if note else []
    commercial = sub["commercial"] if sub else True
    use_library = library
    if sub and not sub["library_via_api"] and library:
        use_library = False
        notes.append("free plan: Voice Library voices are not available through the API, so only voices of the account are "
                     "listed; a paid plan (Starter or above) also carries the commercial licence ads need")
    mine = account_voices(ctx, query)
    filters = {"tones": tuple(tones or ()), "age": age, "use_case": use_case, "accent": accent}
    dropped, shared = [], []
    while use_library:
        shared = library_voices(ctx, language, gender, filters["age"], filters["accent"], filters["use_case"],
                                filters["tones"], query)
        # Only library hits count: voices of the account are always ranked, and one that merely speaks the language
        # (verified_languages) must not stop the search for native speakers (seen live on 2026-12-09).
        hits = len(shared)
        if hits >= MIN_HITS:
            break
        nxt = next((name for name in RELAX_ORDER if filters[name] and name not in dropped), None)
        if not nxt:
            break
        dropped.append(nxt)
        filters[nxt] = () if nxt == "tones" else None
    ranked = []
    for row in mine + shared:
        scored = score(row, language, gender, age, accent, use_case, tones, commercial)
        if scored:
            ranked.append(dict(row, score=round(scored[0], 2), why=scored[1]))
    seen, unique = set(), []
    for row in sorted(ranked, key=lambda r: -r["score"]):
        if row["voice_id"] in seen:
            continue
        seen.add(row["voice_id"])
        unique.append(row)
    if dropped:
        notes.append("too few matches: dropped the filters %s, in that order; the ranking still prefers voices that match them"
                     % ", ".join(dropped))
    return {"language": _lang(language), "plan": sub["tier"] if sub else None, "dropped": dropped, "notes": notes,
            "voices": unique[:limit]}


def voice_name(ctx, voice_id):
    """The name of a voice the account can use, or the id when it cannot be read."""
    try:
        return _call(ctx, "GET", "/v1/voices/%s" % urllib.parse.quote(str(voice_id), safe="")).get("name") or voice_id
    except AdsError:
        return voice_id


def find_account_voice(ctx, wanted):
    """A voice of the account by name (case-insensitive)."""
    for row in account_voices(ctx, wanted):
        if _norm(row["name"]) == _norm(wanted):
            return row
    raise Refused("no voice named %r in the account" % wanted,
                  "run voices search to list voices, then pass --voice with the id, or add a library voice with voices pick --yes")


def looks_like_id(value):
    return bool(RE_VOICE_ID.match(str(value or "")))


def previews(ctx, rows, folder=None):
    """Download the free preview clips of the rows (no key needed); returns rows with `preview_file`."""
    folder = Path(folder) if folder else ctx.ws / "creatives" / "voice-previews"
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for row in rows:
        row = dict(row)
        if row.get("preview_url"):
            path = folder / ("%s-%s.mp3" % (slug(row.get("name") or "voice", 24), str(row["voice_id"])[:8]))
            try:
                path.write_bytes(request("GET", row["preview_url"], headers={"Accept": "audio/mpeg"}, timeout=120).raw)
                row["preview_file"] = str(path)
            except AdsError as exc:
                row["preview_file"] = None
                row["preview_error"] = exc.message
        out.append(row)
    return out


def add(ctx, owner_id, voice_id, name, yes=False):
    """Add a library voice to the account: it uses no voice slot. Dry run unless yes."""
    path = "/v1/voices/add/%s/%s" % (urllib.parse.quote(str(owner_id), safe=""), urllib.parse.quote(str(voice_id), safe=""))
    body = {"new_name": name}
    if not yes:
        return {"dry_run": True, "would_send": {"method": "POST", "path": path, "body": body},
                "note": "adds the voice to the account; it uses no voice slot. Run again with --yes"}
    data = _call(ctx, "POST", path, body=body)
    return {"dry_run": False, "voice_id": data.get("voice_id"), "name": name}


# ── speech ───────────────────────────────────────────────────────────────

def tts(ctx, voice_id, text, model, language=None, stability=None, similarity=None, seed=None, timestamps=False):
    """Text to speech. Returns {audio, alignment, character_cost, request_id}.

    The body never carries style or speed: the v4 family has no such sliders. voice_settings holds only what was given.
    """
    if not text or not text.strip():
        raise Refused("the text is empty")
    body = {"text": text, "model_id": model}
    if language:
        body["language_code"] = _lang(language)
    settings = {}
    for name, value in (("stability", stability), ("similarity_boost", similarity)):
        if value is not None:
            if not 0 <= float(value) <= 1:
                raise Refused("%s must be between 0 and 1" % name)
            settings[name] = float(value)
    if settings:
        body["voice_settings"] = settings
    if seed is not None:
        body["seed"] = int(seed)
    path = "/v1/text-to-speech/%s%s" % (urllib.parse.quote(str(voice_id), safe=""), "/with-timestamps" if timestamps else "")
    resp = _call(ctx, "POST", path, body=body, raw=True, timeout=300, accept=None if timestamps else "audio/mpeg")
    cost, request_id = _header(resp, "character-cost"), _header(resp, "request-id")
    if timestamps:
        data = resp.json()
        audio = base64.b64decode(data.get("audio_base64") or "")
        alignment = data.get("alignment") or data.get("normalized_alignment")
    else:
        audio, alignment = resp.raw, None
    if not audio:
        raise AdsError("ElevenLabs returned no audio", "retry; if it repeats, shorten the text")
    return {"audio": audio, "alignment": alignment, "request_id": request_id,
            "character_cost": int(cost) if cost and str(cost).isdigit() else None}


def _clock(seconds):
    millis = int(round(max(seconds, 0) * 1000))
    return "%02d:%02d:%02d,%03d" % (millis // 3600000, millis // 60000 % 60, millis // 1000 % 60, millis % 1000)


def srt(alignment):
    """SRT text from a character alignment: words grouped into lines of at most 32 characters and 2.5 seconds.

    Audio tags such as [excited] are spoken as a mood, not as words, so they never appear in the captions.
    """
    chars = alignment.get("characters") or []
    starts = alignment.get("character_start_times_seconds") or []
    ends = alignment.get("character_end_times_seconds") or []
    words, current, depth = [], [], 0
    for index, char in enumerate(chars):
        if char == "[":
            depth += 1
            continue
        if char == "]" and depth:
            depth -= 1
            continue
        if depth or index >= len(starts) or index >= len(ends):
            continue
        if char.isspace():
            if current:
                words.append(current)
                current = []
            continue
        current.append((char, starts[index], ends[index]))
    if current:
        words.append(current)
    words = [("".join(c for c, _, _ in w), w[0][1], w[-1][2]) for w in words]
    lines, line = [], []
    for word in words:
        text = " ".join(w[0] for w in line + [word])
        if line and (len(text) > SRT_LINE_CHARS or word[2] - line[0][1] > SRT_LINE_SECONDS):
            lines.append(line)
            line = []
        line.append(word)
        if word[0][-1:] in ".!?":
            lines.append(line)
            line = []
    if line:
        lines.append(line)
    cues = []
    for number, group in enumerate(lines, 1):
        start, end = group[0][1], max(group[-1][2], group[0][1] + 0.2)
        cues.append("%d\n%s --> %s\n%s\n" % (number, _clock(start), _clock(end), " ".join(w[0] for w in group)))
    return "\n".join(cues)


# ── Voice Design ─────────────────────────────────────────────────────────

def _slots(sub):
    if not sub:
        return "unknown"
    return "%s of %s used" % (sub["voice_slots_used"], sub["voice_limit"])


def design(ctx, description, text=None, yes=False, folder=None):
    """Make three preview voices from a description. Costs the preview characters; dry run unless yes."""
    if not 20 <= len(description) <= 1000:
        raise Refused("the voice description needs 20 to 1000 characters, got %d" % len(description))
    if text is not None and not 100 <= len(text) <= 1000:
        raise Refused("the preview text needs 100 to 1000 characters, got %d" % len(text))
    body = {"voice_description": description}
    body.update({"text": text} if text else {"auto_generate_text": True})
    sub, _ = _safe_subscription(ctx)
    if not yes:
        return {"dry_run": True, "would_send": {"method": "POST", "path": "/v1/text-to-voice/design", "body": body},
                "estimated_characters": len(text) if text else "100 to 1000 (generated text)",
                "voice_slots": _slots(sub), "note": "three previews cost the preview characters once; saving one uses a slot. Run again with --yes"}
    data = _call(ctx, "POST", "/v1/text-to-voice/design", body=body, timeout=300)
    folder = Path(folder) if folder else ctx.ws / "creatives" / "voice-previews"
    folder.mkdir(parents=True, exist_ok=True)
    rows = []
    for number, item in enumerate(data.get("previews") or [], 1):
        path = folder / ("design-%s-%d.mp3" % (slug(description, 24), number))
        path.write_bytes(base64.b64decode(item.get("audio_base_64") or ""))
        rows.append({"generated_voice_id": item.get("generated_voice_id"), "file": str(path),
                     "seconds": item.get("duration_secs")})
    return {"dry_run": False, "previews": rows, "text": data.get("text")}


def save_design(ctx, generated_id, name, description, yes=False):
    """Save a designed preview as a voice of the account. It uses one voice slot; dry run unless yes."""
    if not 20 <= len(description) <= 1000:
        raise Refused("the voice description needs 20 to 1000 characters, got %d" % len(description))
    sub, _ = _safe_subscription(ctx)
    if sub and isinstance(sub["voice_limit"], int) and isinstance(sub["voice_slots_used"], int) \
            and sub["voice_slots_used"] >= sub["voice_limit"]:
        raise Refused("no free voice slot (%s)" % _slots(sub), "delete a voice you no longer use, or upgrade the plan")
    body = {"voice_name": name, "voice_description": description, "generated_voice_id": generated_id}
    if not yes:
        return {"dry_run": True, "would_send": {"method": "POST", "path": "/v1/text-to-voice", "body": body},
                "voice_slots": _slots(sub), "note": "uses one voice slot. Run again with --yes"}
    data = _call(ctx, "POST", "/v1/text-to-voice", body=body)
    return {"dry_run": False, "voice_id": data.get("voice_id"), "name": name}
