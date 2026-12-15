"""Read-only account capacity and session attribution from normalized samples.

All times are Unix seconds. A sample can report only some windows. Each window
and session has its own observation time, with input order breaking ties.
"""
from math import fsum, isfinite

PROVIDERS = ("claude", "codex")
SHARED = ("five_hour", "seven_day")
MAX_AGE = 15 * 60
SESSION_IDLE = 60 * 60


def _name(value):
    return isinstance(value, str) and value and value.isprintable() and value.strip() == value


def _number(value):
    return type(value) is int or (type(value) is float and isfinite(value))


def _epoch(value):
    return _number(value) and 0 <= value < 253402300800  # before year 10000


def _window(row, at, now):
    if not isinstance(row, dict):
        return None
    used, reset = row.get("used_percent"), row.get("resets_at")
    if not (_number(used) and 0 <= used <= 100 and _epoch(reset)):
        return None
    state = "reset" if reset <= now else "stale" if now - at > MAX_AGE else "current"
    result = dict(at=at, used_percent=used, resets_at=reset, state=state)
    minutes = row.get("window_minutes")
    if _number(minutes) and minutes > 0:
        result["window_minutes"] = minutes
    return result


def _state(account, now):
    if "held_until" in account:
        return "held"
    # Model-specific and overage claims cannot veto a whole account.
    states = []
    # Codex reports the lengths of its account-wide windows dynamically.
    for key in account["limits"] if account["provider"] == "codex" else SHARED:
        if key in account["limits"]:
            window = account["limits"][key]
            if window is None:
                states.append("unknown")
            elif window["state"] == "current" and window["used_percent"] == 100:
                return "exhausted"
            else:
                states.append(window["state"])
    if now - account["at"] > MAX_AGE or "stale" in states:
        return "stale"
    if states and all(state == "current" for state in states):
        return "available"
    return "unknown"


def build_status(samples, now):
    """Report each provider's free account equivalents per observed window.

    A reset invalidates the observation. It is never evidence of a full quota.
    An explicit held_until applies to the whole account, independent of usage.
    """
    if not _epoch(now):
        raise ValueError("invalid observation time")
    providers = {p: dict(accounts={}, capacity={}) for p in PROVIDERS}
    sessions, windows, holds = {}, {}, {}
    for sample in samples:
        if not isinstance(sample, dict):
            continue
        provider, name, at = sample.get("provider"), sample.get("account"), sample.get("at")
        if provider not in PROVIDERS or not _name(name) or not _epoch(at) or at > now:
            continue
        accounts = providers[provider]["accounts"]
        if name not in accounts:
            accounts[name] = dict(provider=provider, account=name, at=at, limits={}, sessions=[])
        account = accounts[name]
        account["at"] = max(at, account["at"])
        session = sample.get("session")
        if _name(session) and now - at <= SESSION_IDLE:
            key = provider, session
            if key not in sessions or at >= sessions[key][0]:
                sessions[key] = at, name
        key = provider, name
        until = sample.get("held_until")
        if _epoch(until) and (key not in holds or at >= holds[key][0]):
            holds[key] = at, until
        limits = sample.get("limits")
        if isinstance(limits, dict):
            for claim, row in limits.items():
                key = provider, name, claim
                if _name(claim) and (key not in windows or at >= windows[key][0]):
                    windows[key] = at, row

    for (provider, session), (_, name) in sorted(sessions.items()):
        providers[provider]["accounts"][name]["sessions"].append(session)
    for (provider, name), (_, until) in holds.items():
        if until > now:
            providers[provider]["accounts"][name]["held_until"] = until
    for (provider, name, claim), (at, row) in windows.items():
        providers[provider]["accounts"][name]["limits"][claim] = _window(row, at, now)

    for pool in providers.values():
        free = {}
        for account in pool["accounts"].values():
            account["state"] = _state(account, now)
            account["limits"] = {k: v for k, v in account["limits"].items() if v}
            if account["state"] == "held":
                continue
            for claim, window in account["limits"].items():
                if window["state"] == "current":
                    free.setdefault(claim, []).append(100 - window["used_percent"])
        pool["capacity"] = {k: dict(free=fsum(v) / 100, known=len(v)) for k, v in free.items()}
    return dict(at=now, providers=providers)


def account_for_session(status, provider, session):
    """Look up a recent association, even if the account is now unavailable."""
    if provider in PROVIDERS and _name(session):
        for account in status["providers"][provider]["accounts"].values():
            if session in account["sessions"]:
                return account
    return None


def validate_selection(status, provider, account):
    """Check one explicit new-session choice without moving or reserving anything."""
    if provider not in PROVIDERS:
        raise ValueError("unknown provider")
    accounts = status["providers"][provider]["accounts"]
    if not _name(account) or account not in accounts:
        raise ValueError("unknown account")
    selected = accounts[account]
    if selected["state"] != "available":
        raise ValueError(f"{provider} account {account} is {selected['state']}")
    return selected
