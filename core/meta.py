import html
import json
import os
import re
import uuid
from urllib.parse import quote, quote_plus, urlencode

HORIZON = os.environ.get("HORIZON_URL", "https://horizon.meta.com")
ACCOUNTS = os.environ.get("ACCOUNTS_URL", "https://accountscenter.meta.com")
API = ACCOUNTS + "/api/graphql/"

TAKEN, FREE, RATE, UNKNOWN = "taken", "free", "rate", "unknown"

WON, REJECTED, LATER, COOLDOWN, LOGIN, ERROR = "won", "rejected", "later", "cooldown", "login", "error"

CLAIM_OP = ("useFXIMUpdateUsernameMutation", "9672408826128267")
VALIDATE_OP = ("useFXIMUsernameValidatorBaseQuery", "9751320178292067")

CHECK_HEADERS = {"User-Agent": "Mozilla/5.0", "Accept-Language": "en-US",
                 "Connection": "keep-alive", "Accept-Encoding": "identity"}
ACCOUNT_HEADERS = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15",
                   "Accept-Language": "en-US,en;q=0.9"}


def profile_path(name):
    return f"/profile/{quote(str(name), safe='')}/"


def profile_url(name):
    return HORIZON + profile_path(name)


def username_page(profile_id):
    return f"{ACCOUNTS}/profiles/{profile_id}/username/"


def parse_status(code, location, name):
    if code in (301, 302, 303, 307, 308):
        if location == HORIZON + "/":
            return FREE
        return TAKEN if f"/profile/{quote(name, safe='')}" in location else UNKNOWN
    if code == 200:
        return TAKEN
    if code == 404:
        return FREE
    if code == 429:
        return RATE
    return UNKNOWN


def case_variants(name, cap=64):
    low = name.lower()
    pos = [i for i, ch in enumerate(low) if ch.isalpha()]
    out = [low, low.capitalize(), low.upper()]
    if len(pos) <= 6:
        for mask in range(1 << len(pos)):
            chars = list(low)
            for k, i in enumerate(pos):
                if mask >> k & 1:
                    chars[i] = chars[i].upper()
            out.append("".join(chars))
    else:
        up = low.upper()
        for i in pos:
            out.append(low[:i] + up[i] + low[i + 1:])
            out.append(up[:i] + low[i] + up[i + 1:])
    return [v for v in dict.fromkeys(out) if v != name][:cap]


def _find(pattern, text):
    m = re.search(pattern, text)
    return m.group(1) if m else None


def parse_tokens(page):
    tokens = {
        "fb_dtsg": _find(r'DTSGInitialData",\[\],\{"token":"([^"]+)"', page),
        "lsd": _find(r'"LSD",\[\],\{"token":"([^"]+)"\}', page),
        "__rev": _find(r'"client_revision":(\d+)', page),
        "__hsi": _find(r'"haste_session":"([^"]+)"', page),
    }
    return tokens if tokens["fb_dtsg"] and tokens["lsd"] else None


def parse_title(page):
    return " ".join((_find(r"<title[^>]*>([^<]*)", page) or "").split())[:60]


def parse_username(page):
    for pattern in (r'"display_name_ignore_block"\s*:\s*"([^"]+)"',
                    r'<meta property="og:title" content="Check out ([^\'"]+)&#039;s profile',
                    r"<title>Check out ([^'\"]+)'s profile"):
        found = _find(pattern, page)
        if found:
            return html.unescape(found)
    return None


def parse_image(page):
    found = _find(r'<meta property="og:image" content="([^"]+)"', page)
    return html.unescape(found) if found else None


def gql_headers(tokens, op, profile_id):
    return {"x-fb-lsd": tokens["lsd"], "x-fb-friendly-name": op[0], "x-asbd-id": "359341",
            "content-type": "application/x-www-form-urlencoded",
            "referer": username_page(profile_id), "origin": ACCOUNTS}


def gql_form(tokens, op, profile_id):
    form = {"av": profile_id, **tokens, "doc_id": op[1], "fb_api_req_friendly_name": op[0],
            "fb_api_caller_class": "RelayModern", "server_timestamps": "true"}
    return urlencode({k: v for k, v in form.items() if v is not None}) + "&variables="


def claim_variables(profile_id, name):
    return quote_plus(json.dumps({
        "client_mutation_id": str(uuid.uuid4()), "family_device_id": "device_id_fetch_datr",
        "identity_ids": [profile_id], "target_fx_identifier": profile_id,
        "username": name, "interface": "FRL_WEB"}))


def validate_variables(profile_id, name):
    return quote_plus(json.dumps({
        "action_source": "EDIT", "identity_ids": [profile_id],
        "username": name, "included_app_validations": []}))


def read_json(text):
    text = text.lstrip()
    if text.startswith("for (;;);"):
        text = text[9:]
    return json.loads(text)


_KINDS = (
    (REJECTED, ("username_validation_failed", "not available")),
    (COOLDOWN, ("too many", "too fast", "limit", "spam", "flood", "temporarily", "blocked")),
    (LOGIN, ("log in", "logged out", "not logged", "login", "session", "reauth", "1357001")),
    (LATER, ("generic_error",)),    # a claim for this name is going through right now, nearly always one of our own
    (COOLDOWN, ("try again later",)))


def _classify(text):
    low = text.lower()
    return next((kind for kind, words in _KINDS if any(w in low for w in words)), ERROR)


def _describe(err):
    if not isinstance(err, dict):
        return str(err)[:200]
    keys = ("error_code", "code", "error", "title", "errorSummary", "description", "errorDescription", "message")
    parts = [str(err[k]) for k in keys if isinstance(err.get(k), (str, int)) and err.get(k) != ""]
    return " | ".join(dict.fromkeys(parts))[:200] or "no details"


def read_claim(code, text):
    if code == 429:
        return COOLDOWN, "HTTP 429"
    try:
        body = read_json(text)
    except ValueError:
        return ERROR, f"HTTP {code}, unreadable reply"
    if not isinstance(body, dict):
        return ERROR, f"HTTP {code}, unexpected reply"
    data = body.get("data")
    result = data.get("fxim_update_identity_username") if isinstance(data, dict) else None
    if isinstance(result, dict):
        err = result.get("error") or (result if result.get("error_code") else None)
        if err:
            reauth = err.get("mutation_error_requires_reauth") if isinstance(err, dict) else None
            what = _describe(err)
            kind = _classify(what)
            if kind in (ERROR, LATER) and isinstance(reauth, dict) and (reauth.get("reauth_accounts") or reauth.get("web_reauth")):
                kind = LOGIN
            return kind, what
    problems = body.get("errors") or ([body] if body.get("error") else None)
    if problems:
        what = _describe(problems[0] if isinstance(problems, list) else problems)
        return _classify(what), what
    if not result:
        return ERROR, "empty reply"
    return WON, ""


def read_validation(text):
    try:
        return read_json(text)["data"]["fx_identity_management"]["validate_username_v4"]["status_code"]
    except (ValueError, KeyError, TypeError):
        return None
