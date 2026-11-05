"""Sentry workflow actions -> Dash0 notification channels {id, display, type, target}.

resolve_action is the only place an action becomes channels. An action Dash0 cannot route is returned
with its status and a note so the caller reports it; nothing is dropped.

Action JSON (getsentry/sentry workflow_engine ActionSerializer): {id, type, integrationId (str or null),
data, config: {targetType, targetIdentifier, targetDisplay}, status}. targetType is the ActionTarget name
("specific", "user", "team", "sentry_app", "issue_owners"); the integer form is accepted too.
"""
from dataclasses import dataclass
from typing import Optional, Tuple

# Action statuses as the report lists them, and what each does to the item that routes through the action.
CHANNEL = "channel"            # a Dash0 channel that does what the Sentry action did
APPROXIMATED = "approximated"  # a Dash0 channel, with a difference the note names
UNRESOLVED = "unresolved"      # Dash0 could route it, but the export lacks what the channel needs
MANUAL = "manual"              # no Dash0 channel can do this
INACTIVE = "inactive"          # Sentry does not run it either
ROUTES_FAITHFULLY = (CHANNEL, INACTIVE)   # every other status makes the item at least approximated

_TARGET_TYPES = {0: "specific", 1: "user", 2: "team", 3: "sentry_app", 4: "issue_owners"}   # ActionTarget
# Sentry action type -> (Dash0 channel type, how the report names it); all of them need an integration
_INTEGRATIONS = {"slack": ("slack", "Slack"), "msteams": ("teams", "Microsoft Teams"),
                 "pagerduty": ("pagerduty", "PagerDuty"), "opsgenie": ("opsgenie", "Opsgenie")}
_DEFAULT_PD_SEVERITY = "default"   # PagerdutySeverity.DEFAULT: severity follows the alert level
_NO_EQUIVALENT = {
    "webhook": "Sentry webhook (legacy plugin) actions do not export their URL; recreate it as a Dash0 webhook "
               "channel",
    "sentry_app": "Sentry integration-platform apps have no Dash0 equivalent",
}


@dataclass(frozen=True)
class ActionOutcome:
    channels: Tuple[dict, ...]   # {id, display, type, target}; empty unless status is CHANNEL or APPROXIMATED
    status: str
    note: Optional[str]          # None only for CHANNEL
    target: Optional[str]        # what the report shows as the action's target


def _text(v):
    return v.strip() if isinstance(v, str) and v.strip() else None


def as_id(v):
    """An id the export gives as a string or an integer, as a string; None when absent or another type.
    The one test of what counts as an id (actions, workflow links, workflows.json)."""
    if isinstance(v, bool) or not isinstance(v, (str, int)) or v == "":
        return None
    return str(v)


def _channel(type_, id_, display, target):
    return {"id": id_, "display": display, "type": type_, "target": target}


def _email(addr):
    return _channel("email_v2", f"email-{addr}", addr, addr)


def resolve_action(action, members, teams) -> ActionOutcome:
    """One Sentry action -> its Dash0 channels, or the reason there are none. `members` / `teams` are
    members.json / teams.json, None when the token could not read them (not exported)."""
    if not isinstance(action, dict):
        return ActionOutcome((), MANUAL, f"action {action!r} is not an object", None)
    type_ = action.get("type")
    config = action.get("config") if isinstance(action.get("config"), dict) else {}
    ident, display = as_id(config.get("targetIdentifier")), _text(config.get("targetDisplay"))
    target = display or ident
    shown = f"`{type_}`" if isinstance(type_, str) and type_ else "untyped"
    status = action.get("status")
    if status is None:
        return ActionOutcome((), UNRESOLVED, f"{shown} action: status missing from export; no channel created",
                             target)
    if status != "active":
        return ActionOutcome((), INACTIVE, f"{shown} action is {status} in Sentry; no channel created", target)
    if type_ == "email":
        return _email_action(config, ident, members, teams)
    if type_ in _INTEGRATIONS:
        return _integration_action(type_, action, ident, display)
    note = _NO_EQUIVALENT.get(type_, f"Sentry {shown} actions have no Dash0 notification channel equivalent")
    return ActionOutcome((), MANUAL, note, target)


def _integration_action(type_, action, ident, display):
    ctype, label = _INTEGRATIONS[type_]
    target = display or ident
    integration = as_id(action.get("integrationId"))
    data = action.get("data") if isinstance(action.get("data"), dict) else {}
    if display is None:
        what = "channel name" if type_ in ("slack", "msteams") else "target name"
        only = f" (only id {ident})" if ident else ""
        return ActionOutcome((), UNRESOLVED, f"{label}: {what} not exported{only}; no channel created", target)
    if integration is None:   # the integration is the workspace / account: without it two targets could merge
        return ActionOutcome((), UNRESOLVED, f"{label} {display}: integration id missing from export; no channel "
                                             "created", target)
    name, notes = display, []
    if type_ == "slack":
        if display.startswith("@"):
            return ActionOutcome((), UNRESOLVED, f"Slack direct message to {display}: a Dash0 Slack channel posts to "
                                                 "a channel; no channel created", target)
        name = display[1:] if display.startswith("#") else display
        if not name:
            return ActionOutcome((), UNRESOLVED, "Slack: channel name not exported; no channel created", target)
        extras = [k for k in ("tags", "notes") if data.get(k)]
        if extras:
            notes.append(f"Slack #{name}: message {' and '.join(extras)} not carried over")
    priority = data.get("priority")
    if priority is not None and not (type_ == "pagerduty" and priority == _DEFAULT_PD_SEVERITY):
        what = "severity" if type_ == "pagerduty" else "priority"
        notes.append(f"{label} {display}: {what} `{priority}` not carried over (Dash0 sets it from the alert state)")
    shown = f"#{name}" if type_ == "slack" else name
    ch = _channel(ctype, f"{ctype}-{integration}-{name}", f"{label} {shown} (integration {integration})", name)
    if notes:
        return ActionOutcome((ch,), APPROXIMATED, "; ".join(notes), target)
    return ActionOutcome((ch,), CHANNEL, None, target)


def _target_type(v):
    if isinstance(v, bool):
        return None
    return _TARGET_TYPES.get(v) if isinstance(v, int) else v


def _email_action(config, ident, members, teams):
    raw = config.get("targetType")
    tt = _target_type(raw)
    if tt == "user":
        return _email_user(ident, members)
    if tt == "team":
        return _email_team(ident, members, teams)
    if tt == "issue_owners":
        return ActionOutcome((), MANUAL, "email to issue owners: Sentry ownership rules have no Dash0 equivalent",
                             None)
    what = "missing from export" if raw is None else f"{raw!r} not supported"
    return ActionOutcome((), MANUAL, f"email target type {what}; no channel created", ident)


_NO_MEMBERS = "members not exported (the token lacked member:read)"
_NO_TEAMS = "teams not exported (the token lacked team:read)"


def _email_user(ident, members):
    target = f"user {ident}" if ident else "user"
    if ident is None:
        return ActionOutcome((), UNRESOLVED, "email to a user: user id missing from export", None)
    if members is None:
        return ActionOutcome((), UNRESOLVED, f"email to user {ident}: {_NO_MEMBERS}", target)
    found = [m for m in members if as_id(m.get("user_id")) == ident]
    if not found:
        return ActionOutcome((), UNRESOLVED, f"email to user {ident}: user not in members.json", target)
    addrs = {m.get("email") for m in found}
    if len(addrs) != 1:
        return ActionOutcome((), UNRESOLVED, f"email to user {ident}: listed {len(found)} times in members.json "
                                             "with different emails", target)
    addr = _text(addrs.pop())
    if addr is None:
        return ActionOutcome((), UNRESOLVED, f"email to user {ident}: no email in members.json", target)
    return ActionOutcome((_email(addr),), CHANNEL, None, addr)


def _email_team(ident, members, teams):
    if ident is None:
        return ActionOutcome((), UNRESOLVED, "email to a team: team id missing from export", None)
    target = f"team {ident}"
    if teams is None:
        return ActionOutcome((), UNRESOLVED, f"email to team {ident}: {_NO_TEAMS}", target)
    slugs = {t.get("slug") for t in teams if as_id(t.get("id")) == ident}
    if len(slugs) != 1:
        why = "not in teams.json" if not slugs else "listed with different slugs in teams.json"
        return ActionOutcome((), UNRESOLVED, f"email to team {ident}: {why}", target)
    slug = slugs.pop()
    target = f"#{slug}"
    if members is None:
        return ActionOutcome((), UNRESOLVED, f"email to team #{slug}: {_NO_MEMBERS}", target)
    if any(m.get("teams") is None for m in members):
        return ActionOutcome((), UNRESOLVED, f"email to team #{slug}: team membership not exported", target)
    team = [m for m in members if slug in m["teams"]]
    addrs = sorted({a for a in (_text(m.get("email")) for m in team) if a})
    if not addrs:
        return ActionOutcome((), UNRESOLVED, f"email to team #{slug}: no member with an email in members.json",
                             target)
    note = f"email to team #{slug} expanded to its {len(addrs)} current members; later membership changes are " \
           "not followed"
    missing = sum(1 for m in team if not _text(m.get("email")))
    if missing:
        note += f" ({missing} without an email left out)"
    return ActionOutcome(tuple(_email(a) for a in addrs), APPROXIMATED, note, target)
