"""Learn relative Claude plan sizes from proxy responses or an offline replay."""
from __future__ import annotations

from math import isfinite

HISTORY_DAYS = 7

# List price, $ per million tokens: input, output, cache read. Cache writes are
# 1.25x input (5 min) and 2x (1 hour). A proxy for what the limit charges, not
# the limit's own weights -- those are unpublished; this only has to rank plans.
PRICES = {"fable": (8, 40, 0.2), "mythos": (8, 40, 0.2), "opus": (4, 20, 0.2),
          "sonnet": (2, 10, 0.1), "haiku": (0.1, 0.5, 0.01)}
MIN_POINTS = 0.05  # below this an account's estimate is noise


def dollars(model: str | None, u: dict) -> float:
    fam = next((f for f in PRICES if model and f in model), "opus")
    inp, out, read = PRICES[fam]
    cc = u.get("cache_creation") or {}
    w5 = cc.get("ephemeral_5m_input_tokens", u.get("cache_creation_input_tokens", 0) or 0)
    w1 = cc.get("ephemeral_1h_input_tokens", 0)
    return ((u.get("input_tokens") or 0) * inp + (w5 or 0) * inp * 1.25
            + (w1 or 0) * inp * 2 + (u.get("cache_read_input_tokens") or 0) * read
            + (u.get("output_tokens") or 0) * out) / 1e6


class Estimator:
    """One running maximum per five-hour window prevents counting concurrent
    responses that arrive out of order as multiple increases in usage.
    """

    def __init__(self):
        self.totals = {}  # account -> [dollars, points]
        self.steps = {}   # account -> [reset, peak utilization, pending dollars]

    def learn(self, acct, model, limits, usage):
        try:
            window = limits["five_hour"]
            used, reset = float(window["utilization"]), float(window["reset"])
            if not (0 <= used <= 1 and 0 < reset < 253402300800):
                return
            spent = dollars(model, usage) if usage else 0.0
            if not isfinite(spent) or spent < 0:
                return
        except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
            return
        step = self.steps.get(acct)
        if not step or reset != step[0]:
            self.steps[acct] = [reset, used, 0.0]
            return
        step[2] += spent
        if used > step[1]:
            total = self.totals.setdefault(acct, [0.0, 0.0])
            total[0] += step[2]
            total[1] += used - step[1]
            step[1], step[2] = used, 0.0

    def util_now(self, acct, now):
        step = self.steps.get(acct)
        return step[1] if step and step[0] > now else 0.0

    def capacity(self, acct):
        """Use the median learned weight until there is enough spend evidence."""
        amount, points = self.totals.get(acct, (0.0, 0.0))
        if points >= MIN_POINTS and amount > 0 and isfinite(amount / points):
            return amount / points
        known = sorted(d / p for d, p in self.totals.values()
                       if p >= MIN_POINTS and d > 0 and isfinite(d / p))
        return known[len(known) // 2] if known else 1.0
