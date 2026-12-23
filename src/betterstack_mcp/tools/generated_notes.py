"""Per-tool wording and flags for the generated BetterStack tools."""
import re

from .generated_ops import OPS

# no live account has run any generated tool yet
UNTESTED = True

PAGING_PARAMS = (("per_page", "page"),)

# Credentials and free-form request content are never returned by the plain tools.
DROP_FIELDS = (
    "auth_username", "auth_password", "request_headers", "request_body", "playwright_script", "password", "secret",
    "key", "keys", "environment_variables", "headers", "custom_webhook_template_attributes", "upload_url", "webhook",
    "curl", "token", "api_key", "access_token", "integration_key", "routing_key", "signing_key", "webhook_url",
    "incoming_webhook_url", "ping_url", "push_url", "authorization", "bearer",
)
DROP_PATTERN = r"password|passwd|secret|token|api_?key|credential|private_?key|signing|^auth_|authorization"

# These return the secret URL / address of the record as the vendor sends it (the URL is the credential).
SECRET_TOOLS = frozenset((
    "betterstack_get_heartbeat",
    "betterstack_get_incidents_incoming_webhook_integration",
    "betterstack_get_incidents_incoming_email_integration",
))

# Records whose own `url` / `email` is the credential (heartbeat ping URL, webhook target and inbound address).
_URL_IS_SECRET = re.compile(r"/(heartbeats|[a-z-]*-integrations|file-uploads)(/|$)")
_HIDDEN_ADDRESS = frozenset(("url", "email", "address", "inbound_email"))


def _strip_addresses(o):
    if isinstance(o, dict):
        return {k: _strip_addresses(v) for k, v in o.items() if str(k).lower() not in _HIDDEN_ADDRESS}
    if isinstance(o, list):
        return [_strip_addresses(v) for v in o]
    return o


def shape(op, kw, data):
    """Plain tools never return the secret address of heartbeats and integrations; only SECRET_TOOLS do."""
    if op["name"] in SECRET_TOOLS or not _URL_IS_SECRET.search(op["path"]) or data is None:
        return None
    from .generated import render
    return render(_strip_addresses(data), frozenset(p["py"] for p in op["params"]))


_DELETE = "Deletes the record; it cannot be restored through this server."
_UPDATE = "Changes the fields sent on the existing record; previous values are not kept."
_CREATE = "Creates a new record; sending it twice creates two."
_ACTIONS = {
    "acknowledge": "Acknowledges the incident (it stops escalating); not undone by this server, but resolving or reopening it is possible.",
    "resolve": "Resolves the incident; reopen it with the reopen tool.",
    "reopen": "Reopens a resolved incident.",
    "escalate": "Escalates the incident to the chosen policy, user or team, which pages people.",
    "ungroup": "Splits the incident out of its group; it cannot be regrouped through this server.",
}


def _effect(op):
    m, last, name = op["method"], op["path"].rstrip("/").rsplit("/", 1)[-1], op["name"].removeprefix("betterstack_")
    if last in _ACTIONS:
        return _ACTIONS[last]
    if m == "DELETE":
        if name.startswith("batch_delete"):
            return "Deletes every record listed; they cannot be restored through this server."
        return _DELETE
    if name.startswith("batch_replace") or name.startswith("replace_"):
        return "Replaces the whole set; what is not sent is removed and old values are not kept."
    if m in ("PATCH", "PUT") or name.startswith("batch_upsert"):
        return _UPDATE
    return _CREATE


EMPTY_WRITE_UNKNOWN = True  # an empty 200 to a change confirms nothing (a real 204 is reported as {"no_content": true})
EFFECTS = {o["name"]: _effect(o) for o in OPS if o["cls"] in ("write", "high_risk")}
# actions that undo or remove something are marked destructive like PATCH/DELETE
OVERWRITES = frozenset(n for n in EFFECTS if n.startswith(("betterstack_ungroup", "betterstack_escalate")))
