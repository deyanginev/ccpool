"""Account capacity, placement and session attribution from normalized samples.

All times are Unix seconds. A sample can report only some windows. Each window
and session has its own observation time, with input order breaking ties.
"""
from math import fsum, isfinite
from sys import float_info

PROVIDERS = ("claude", "codex")
SHARED = ("five_hour", "seven_day")
MAX_AGE = 15 * 60
SESSION_IDLE = 60 * 60
WEEK_SECONDS = 7 * 86400
PACE_FLOOR = 0.5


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


def validate_threshold(threshold):
    if type(threshold) is not int or not 50 <= threshold <= 100:
        raise ValueError("threshold must be an integer from 50 to 100")
    return threshold


def parse_threshold(value):
    """Parse the CLI or environment setting without echoing its raw value."""
    return validate_threshold(int(value) if value.isascii() and value.isdigit() and len(value) <= 3 else None)


def weekly_pace(used, reset, now):
    """Return the bounded weekly free-share / time-left ratio.

    A missing or expired reset is neutral: it provides no usable weekly signal.
    """
    if not (_number(used) and 0 <= used <= 1 and _epoch(now) and _epoch(reset) and reset > now):
        return 1.0
    left = min(1.0, (reset - now) / WEEK_SECONDS)
    if left <= 0:
        return 1.0
    return max(0.0, min(1.0, (1.0 - float(used)) / left))


def placement_rank(used, capacity, sessions, pace, threshold=100):
    """Return ``(tier, negative_score)`` for sortable new-placement ranking.

    Tier 0 is under the soft threshold and on pace; tier 1 is at/over the
    threshold or below weekly pace; tier 2 is full or has no weekly headroom.
    """
    threshold = validate_threshold(threshold)
    if not (_number(used) and 0 <= used <= 1):
        raise ValueError("used must be a fraction from 0 to 1")
    if not (_number(capacity) and 0 <= capacity <= float_info.max):
        raise ValueError("capacity must be finite and non-negative")
    if type(sessions) is not int or not 0 <= sessions <= float_info.max:
        raise ValueError("sessions must be a non-negative integer")
    if not (_number(pace) and 0 <= pace <= 1):
        raise ValueError("pace must be a fraction from 0 to 1")
    score = (1.0 - used) * capacity * pace / (sessions + 1)
    if used >= 1 or pace <= 0:
        tier = 2
    elif used >= threshold / 100.0 or pace < PACE_FLOOR:
        tier = 1
    else:
        tier = 0
    return tier, -score


def _placement_windows(account):
    """Use the tightest nonweekly window, with a separate weekly pace factor."""
    weekly = None
    other = []
    for key, limit in account["limits"].items():
        if account["provider"] == "claude" and key not in SHARED:
            continue
        if key == "seven_day" or limit.get("window_minutes") == 10080:
            weekly = limit
        else:
            other.append(limit)
    # A weekly-only plan already pays for its weekly use in the headroom term.
    if not other:
        return weekly, None
    return max(other, key=lambda row: (row["used_percent"], -row["resets_at"])), weekly


def select_account(status, provider, *, session=None, threshold=100, capacities=None):
    """Recommend an eligible account from a build_status snapshot, without reserving it."""
    if provider not in PROVIDERS:
        raise ValueError("unknown provider")
    validate_threshold(threshold)
    if session is not None and not _name(session):
        raise ValueError("invalid session")
    capacities = capacities or {}
    # Only Claude identifies workers by appending an agent ID to the parent.
    parent = session.partition("/")[0] if provider == "claude" and session else None
    candidates = []
    for name, account in status["providers"][provider]["accounts"].items():
        if account["state"] != "available":
            continue
        sessions = account["sessions"]
        active = len({s.partition("/")[0] for s in sessions}) if provider == "claude" else len(sessions)
        # Pins take precedence over every soft preference, including weekly pace.
        affinity = 0 if session in sessions else 1 if parent in sessions else 2
        primary, weekly = _placement_windows(account)
        pace = weekly_pace(weekly["used_percent"] / 100, weekly["resets_at"], status["at"]) if weekly else 1.0
        tier, negative_score = placement_rank(
            primary["used_percent"] / 100, capacities.get(name, 1.0), active, pace, threshold)
        rank = (affinity, tier, negative_score, primary["resets_at"])
        result = dict(provider=provider, account=name, reason="pinned" if affinity < 2 else "ranked",
                      score=-negative_score, active_sessions=active, weekly_pace=pace)
        candidates.append((rank, result))
    if not candidates:
        raise ValueError("no eligible account")
    # min returns the first matching item, preserving source order on ties.
    return min(candidates, key=lambda entry: entry[0])[1]
