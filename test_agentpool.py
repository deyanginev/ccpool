"""Synthetic, offline checks for the shared capacity engine."""
import copy
import json
import unittest

from agentpool import (MAX_AGE, SESSION_IDLE, account_for_session, build_status,
                       placement_rank, select_account, validate_selection,
                       validate_threshold, weekly_pace)

NOW = 1_800_000_000


def window(used, reset=NOW + 3600, **extra):
    return dict(used_percent=used, resets_at=reset, **extra)


def sample(name="work", provider="claude", at=NOW, **fields):
    return dict(account=name, provider=provider, at=at, **fields)


class AgentPoolTests(unittest.TestCase):
    def test_capacity_is_per_provider_and_window(self):
        rows = [
            sample(limits={"five_hour": window(12.5), "seven_day": window(100)}),
            sample("home", limits={"five_hour": window(50), "other": window(5)}),
            sample(provider="codex", limits={"five_hour": window(80, window_minutes=300)}),
        ]
        pools = build_status(iter(rows), NOW)["providers"]
        self.assertEqual(pools["claude"]["capacity"], {
            "five_hour": {"free": 1.375, "known": 2},
            "seven_day": {"free": 0, "known": 1},
            "other": {"free": .95, "known": 1},
        })
        self.assertEqual(pools["codex"]["capacity"], {"five_hour": {"free": .2, "known": 1}})
        self.assertEqual(pools["codex"]["accounts"]["work"]["limits"]["five_hour"]["window_minutes"], 300)

    def test_latest_per_window_independent_of_order(self):
        rows = [
            sample(at=NOW - 3, limits={"five_hour": window(100), "seven_day": window(1)}),
            sample(at=NOW - 2, limits={"seven_day": window(100)}),
            sample(at=NOW - 1, limits={"five_hour": window(20)}),
            sample(limits={}),
        ]
        status = build_status(rows, NOW)
        self.assertEqual(status, build_status(reversed(rows), NOW))
        work = status["providers"]["claude"]["accounts"]["work"]
        self.assertEqual(work["at"], NOW)
        self.assertEqual(work["limits"]["five_hour"]["used_percent"], 20)
        self.assertEqual(work["limits"]["seven_day"]["at"], NOW - 2)
        with self.assertRaisesRegex(ValueError, "exhausted"):
            validate_selection(status, "claude", "work")

    def test_idle_sessions_move_only_within_their_provider(self):
        rows = [
            sample("new", session="s"),
            sample("old", session="s", at=NOW - 1),
            sample("old", session="gone", at=NOW - SESSION_IDLE - 1),
            sample("old", session="idle", at=NOW - SESSION_IDLE),
            sample("other", "codex", session="s"),
        ]
        status = build_status(rows, NOW)
        self.assertEqual(account_for_session(status, "claude", "s")["account"], "new")
        self.assertEqual(account_for_session(status, "codex", "s")["account"], "other")
        self.assertEqual(account_for_session(status, "claude", "idle")["sessions"], ["idle"])
        self.assertIsNone(account_for_session(status, "claude", "gone"))
        self.assertIsNone(account_for_session(status, "unknown", "s"))

    def test_missing_stale_and_reset_do_not_create_capacity(self):
        rows = [
            sample("edge", at=NOW - MAX_AGE, limits={"five_hour": window(30)}),
            sample("old", at=NOW - MAX_AGE - 1, limits={"five_hour": window(10)}),
            sample("old", limits={"seven_day": window(20)}),
            sample("reset", limits={"five_hour": window(100, NOW)}),
            sample("missing"),
            sample("model", limits={"seven_day_opus": window(90)}),
        ]
        status = build_status(rows, NOW)
        pool = status["providers"]["claude"]
        self.assertEqual(pool["capacity"]["five_hour"], {"free": .7, "known": 1})
        self.assertEqual(pool["accounts"]["reset"]["limits"]["five_hour"]["state"], "reset")
        self.assertEqual(validate_selection(status, "claude", "edge")["account"], "edge")
        for name in ("old", "reset", "missing", "model", "absent"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_selection(status, "claude", name)

    def test_active_hold_survives_partial_update_and_expires(self):
        rows = [
            sample(held_until=NOW + 1, at=NOW - 1),
            sample(limits={"five_hour": window(10)}, session="ongoing"),
        ]
        status = build_status(rows, NOW)
        self.assertEqual(status["providers"]["claude"]["capacity"], {})
        self.assertEqual(account_for_session(status, "claude", "ongoing")["held_until"], NOW + 1)
        with self.assertRaisesRegex(ValueError, "held"):
            validate_selection(status, "claude", "work")
        self.assertEqual(validate_selection(build_status(rows, NOW + 1), "claude", "work")["state"],
                         "available")

    def test_selection_is_explicit_and_read_only(self):
        rows = [
            sample(limits={"five_hour": window(95), "seven_day_opus": window(100)}),
            sample("home", limits={"five_hour": window(0)}),
        ]
        original = copy.deepcopy(rows)
        status = build_status(rows, NOW)
        before = copy.deepcopy(status)
        self.assertEqual(validate_selection(status, "claude", "work")["account"], "work")
        for provider, name in (("codex", "work"), ("unknown", "work"), ("claude", "")):
            with self.assertRaises(ValueError):
                validate_selection(status, provider, name)
        self.assertEqual(status, before)
        self.assertEqual(rows, original)

    def test_invalid_records_are_ignored_and_invalid_quota_fails_closed(self):
        bad = [None, [], sample(at=True), sample(at=NOW + 1), sample(at=float("nan")),
               sample(provider=[]), sample(" "), sample("a\nb"), sample([])]
        self.assertEqual(build_status(bad, NOW), build_status([], NOW))
        for value in (None, {}, [], window(-1), window(101), window(True), window("5"),
                      window(float("inf")), window(1, float("nan")), window(1, 10**400)):
            rows = [
                sample(at=NOW - 1, limits={"five_hour": window(0)}),
                sample(limits={"five_hour": value, "seven_day": window(0)}, token="secret"),
            ]
            status = build_status(rows, NOW)
            self.assertNotIn("secret", json.dumps(status, allow_nan=False))
            self.assertNotIn("five_hour", status["providers"]["claude"]["capacity"])
            with self.assertRaises(ValueError):
                validate_selection(status, "claude", "work")

    def test_pace_rank_and_threshold_are_bounded(self):
        self.assertEqual(validate_threshold(57), 57)
        for value in (49, 101, True, 57.0):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_threshold(value)
        self.assertAlmostEqual(weekly_pace(.9, NOW + 7 * 86400, NOW), .1)
        self.assertAlmostEqual(weekly_pace(.9, NOW + 3.5 * 86400, NOW), .2)
        self.assertEqual(weekly_pace(.9, NOW, NOW), 1.0)
        self.assertEqual(weekly_pace(10**400, NOW + 100, NOW), 1.0)
        self.assertEqual(placement_rank(.4, 2, 1, 1, 57), (0, -.6))
        self.assertEqual(placement_rank(.57, 2, 0, 1, 57)[0], 1)
        self.assertAlmostEqual(placement_rank(.57, 2, 0, 1, 57)[1], -.86)
        self.assertEqual(placement_rank(1, 2, 0, 1), (2, 0.0))
        with self.assertRaises(ValueError):
            placement_rank(10**400, 1, 0, 1)

    def test_exact_session_pin_and_claude_child_inheritance(self):
        limits = {"five_hour": window(20), "seven_day": window(20)}
        rows = [
            sample("a", limits=limits), sample("a", session="root"),
            sample("b", limits=limits), sample("b", session="root/child"),
        ]
        status = build_status(rows, NOW)
        self.assertEqual(select_account(status, "claude", session="root/child")["account"], "b")
        self.assertEqual(select_account(status, "claude", session="root/grandchild")["account"], "a")
        # Codex does not infer a root from a child session.
        codex = build_status([
            sample("a", "codex", session="root", limits={"500m": window(20, window_minutes=500)}),
            sample("b", "codex", limits={"500m": window(20, window_minutes=500)}),
        ], NOW)
        self.assertEqual(select_account(codex, "codex", session="root/child")["reason"], "ranked")

    def test_rank_uses_flat_capacity_and_distinct_claude_roots(self):
        rows = [
            sample("a", limits={"five_hour": window(20), "seven_day": window(20)}, session="r1"),
            sample("a", limits={}, session="r1/child"),
            sample("b", limits={"five_hour": window(40), "seven_day": window(20)}),
        ]
        status = build_status(rows, NOW)
        selected = select_account(status, "claude", capacities={"a": 4, "b": 1})
        self.assertEqual(selected["account"], "a")
        self.assertEqual(selected["active_sessions"], 1)
        self.assertAlmostEqual(selected["score"], 1.6)

    def test_codex_considers_dynamic_secondary_windows_and_weekly_only_once(self):
        rows = [
            sample("near", "codex", limits={
                "500m": window(10, window_minutes=500),
                "1000m": window(90, window_minutes=1000),
                "10080m": window(10, NOW + 7 * 86400, window_minutes=10080),
            }),
            sample("free", "codex", limits={
                "500m": window(20, window_minutes=500),
                "1000m": window(20, window_minutes=1000),
                "10080m": window(10, NOW + 7 * 86400, window_minutes=10080),
            }),
        ]
        status = build_status(rows, NOW)
        selected = select_account(status, "codex")
        self.assertEqual(selected["account"], "free")
        self.assertAlmostEqual(selected["weekly_pace"], .9)
        weekly_only = build_status([
            sample("weekly", "codex", limits={
                "10080m": window(90, NOW + 7 * 86400, window_minutes=10080)
            })
        ], NOW)
        selected = select_account(weekly_only, "codex")
        self.assertEqual(selected["weekly_pace"], 1.0)
        self.assertAlmostEqual(selected["score"], .1)

    def test_weekly_pace_cannot_tier_a_nearly_full_account_above_an_empty_one(self):
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                status = build_status([
                    sample("busy", provider, limits={"five_hour": window(99)}),
                    sample("spare", provider, limits={
                        "five_hour": window(0), "seven_day": window(51, NOW + 7 * 86400)}),
                ], NOW)
                selected = select_account(status, provider)
                self.assertEqual(selected["account"], "spare")
                self.assertAlmostEqual(selected["score"], .49)

    def test_freshness_pacing_and_eligible_pins_outrank_raw_headroom(self):
        rows = [
            sample("stale", "codex", at=NOW - MAX_AGE - 1, limits={"five_hour": window(0)}),
            sample("reset", "codex", limits={"five_hour": window(0, NOW)}),
            sample("held", "codex", session="blocked", held_until=NOW + 20,
                   limits={"five_hour": window(0)}),
            sample("fast", "codex", session="current", limits={
                "five_hour": window(5), "seven_day": window(90, NOW + 7 * 86400)}),
            sample("steady", "codex", limits={"five_hour": window(90)}),
        ]
        status = build_status(rows, NOW)
        before = copy.deepcopy(status)
        self.assertEqual(select_account(status, "codex", session="blocked")["account"], "steady")
        pinned = select_account(status, "codex", session="current")
        self.assertEqual((pinned["account"], pinned["reason"]), ("fast", "pinned"))
        self.assertAlmostEqual(pinned["weekly_pace"], .1)
        self.assertEqual(status, before)

    def test_reset_order_then_source_order_breaks_ties(self):
        rows = [
            sample("late", limits={"five_hour": window(20, NOW + 200), "seven_day": window(20)}),
            sample("soon", limits={"five_hour": window(20, NOW + 100), "seven_day": window(20)}),
        ]
        status = build_status(rows, NOW)
        self.assertEqual(select_account(status, "claude")["account"], "soon")
        same = build_status([
            sample("first", limits={"five_hour": window(20), "seven_day": window(20)}),
            sample("second", limits={"five_hour": window(20), "seven_day": window(20)}),
        ], NOW)
        self.assertEqual(select_account(same, "claude")["account"], "first")

    def test_no_eligible_account_and_status_remains_unchanged(self):
        status = build_status([
            sample("held", held_until=NOW + 100,
                   limits={"five_hour": window(1), "seven_day": window(1)}),
            sample("full", limits={"five_hour": window(100), "seven_day": window(1)}),
        ], NOW)
        before = copy.deepcopy(status)
        with self.assertRaises(ValueError):
            select_account(status, "claude")
        with self.assertRaises(ValueError):
            select_account(status, "codex")
        self.assertEqual(status, before)


if __name__ == "__main__":
    unittest.main()
