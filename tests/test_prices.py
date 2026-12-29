import _path  # noqa: F401

import tempfile
import unittest
from pathlib import Path

from agentledger import config, prices, store


class PricesCase(unittest.TestCase):
    def setUp(self):
        self.conn = store.connect(":memory:")
        self.addCleanup(self.conn.close)
        prices.load_prices(self.conn)

    def cost(self, model, *tokens, speed=None):
        return prices.cost(prices.price_for(self.conn, model), *tokens, speed=speed)

    def rows(self):
        return [tuple(row) for row in self.conn.execute("SELECT * FROM prices ORDER BY pattern")]

    def prices_hash(self):
        return self.conn.execute("SELECT value FROM meta WHERE key = 'prices_hash'").fetchone()[0]


class BuiltInTableTest(PricesCase):
    # USD for 10k input, 20k cache read, 30k cache write, 10k 1-hour cache write and 10k output tokens.
    EXPECTED = {
        "claude-fable-5-2": 0.08 + 0.004 + 0.30 + 0.16 + 0.40,
        "claude-opus-5-6": 0.04 + 0.004 + 0.15 + 0.08 + 0.20,
        "claude-opus-5-5": 0.04 + 0.004 + 0.15 + 0.08 + 0.20,
        "claude-sonnet-5-6": 0.02 + 0.002 + 0.075 + 0.04 + 0.10,
        "claude-sonnet-5-5": 0.02 + 0.002 + 0.075 + 0.04 + 0.10,
        "claude-haiku-5-5": 0.001 + 0.0002 + 0.00375 + 0.002 + 0.005,
        # No 1-hour price: those tokens cost the normal cache write rate.
        "gpt-6.3-astra": 0.08 + 0.008 + 0.30 + 0.10 + 0.40,
        "gpt-6.2-astra": 0.08 + 0.008 + 0.30 + 0.10 + 0.40,
        "gpt-6.2-sol": 0.02 + 0.002 + 0.075 + 0.025 + 0.10,
        "gpt-6.1-sol": 0.02 + 0.002 + 0.075 + 0.025 + 0.10,
        "gpt-6.1-terra": 0.01 + 0.001 + 0.0375 + 0.0125 + 0.05,
        "gpt-6-luna": 0.001 + 0.0002 + 0.00375 + 0.00125 + 0.005,
        "gemini-4-neon": 0.03 + 0.003 + 0.1125 + 0.0375 + 0.15,
        "gemini-4-hydrogen": 0.015 + 0.0015 + 0.05625 + 0.01875 + 0.075,
    }

    def test_every_model_against_a_hand_computed_cost(self):
        self.assertEqual({row[0] for row in self.rows()}, set(self.EXPECTED))
        for model, expected in self.EXPECTED.items():
            self.assertAlmostEqual(self.cost(model, 10_000, 20_000, 30_000, 10_000, 10_000), expected, 9, model)

    def test_long_context_starts_above_the_limit_and_covers_the_whole_call(self):
        # (tokens in, cache read, cache write, 1h write, out) with a context of exactly the limit, then one more.
        haiku_at = (40_000, 30_000, 20_000, 10_000, 1_000)
        self.assertAlmostEqual(self.cost("claude-haiku-5-5", *haiku_at), 0.004 + 0.0003 + 0.0025 + 0.002 + 0.0005, 9)
        haiku_over = (40_000, 30_001, 20_000, 10_000, 1_000)
        self.assertAlmostEqual(self.cost("claude-haiku-5-5", *haiku_over),
                               5 * (0.004 + 0.00030001 + 0.0025 + 0.002) + 5 * 0.0005, 9)
        for model, rate_in, rate_out in (("gpt-6.3-astra", 8, 40), ("gpt-6.2-astra", 8, 40), ("gpt-6.2-sol", 2, 10),
                                         ("gpt-6.1-sol", 2, 10), ("gpt-6.1-terra", 1, 5), ("gpt-6-luna", 0.1, 0.5)):
            self.assertAlmostEqual(self.cost(model, 272_000, 0, 0, 0, 1_000),
                                   0.272 * rate_in + 0.001 * rate_out, 9, model)
            self.assertAlmostEqual(self.cost(model, 272_001, 0, 0, 0, 1_000),
                                   0.272001 * rate_in * 2 + 0.001 * rate_out * 1.5, 9, model)
        self.assertAlmostEqual(self.cost("claude-opus-5-6", 900_000, 0, 0, 0, 0), 3.6, 9)

    def test_fast_mode_doubles_only_models_with_a_fast_price(self):
        for model, factor in (("claude-fable-5-2", 2), ("claude-opus-5-6", 2), ("claude-opus-5-5", 2),
                              ("claude-sonnet-5-6", 1), ("gpt-6.2-sol", 1)):
            normal = self.cost(model, 1_000, 1_000, 1_000, 1_000, 1_000, speed="standard")
            self.assertAlmostEqual(self.cost(model, 1_000, 1_000, 1_000, 1_000, 1_000, speed="fast"),
                                   normal * factor, 12, model)


class MatchTest(PricesCase):
    def pattern(self, model):
        price = prices.price_for(self.conn, model)
        return price and price["pattern"]

    def test_dated_id_matches_its_prefix(self):
        self.assertEqual(self.pattern("claude-opus-5-6-20261101"), "claude-opus-5-6")

    def test_longest_prefix_wins(self):
        prices.load_prices(self.conn, {"claude-opus": {"input": 1, "output": 1},
                                       "claude-opus-5-6-2026": {"input": 3, "output": 3}})
        self.assertEqual(self.pattern("claude-opus-5-6-20261101"), "claude-opus-5-6-2026")
        self.assertEqual(self.pattern("claude-opus-5-6"), "claude-opus-5-6")
        self.assertEqual(self.pattern("claude-opus-9"), "claude-opus")

    def test_a_model_of_another_price_list_takes_only_a_price_that_names_the_list(self):
        self.assertEqual(self.pattern("gemini-4-hydrogen-high"), "gemini-4-hydrogen")
        for model in ("gemini-4-hydrogen-tiered", "gemini-4-hydrogen-tiered-high", "gemini-4-hydrogen-high-tiered"):
            self.assertIsNone(prices.price_for(self.conn, model), model)
        prices.load_prices(self.conn, {"gemini-4-hydrogen-tiered": {"input": 1, "output": 2}})
        self.assertEqual(self.pattern("gemini-4-hydrogen-tiered-high"), "gemini-4-hydrogen-tiered")
        self.assertIsNone(prices.price_for(self.conn, "gemini-4-hydrogen-high-tiered"))
        self.assertEqual(self.pattern("gemini-4-hydrogen-high"), "gemini-4-hydrogen")

    def test_unknown_models_have_no_price(self):
        for model in ("other-model", "claude-opus-5", "my-claude-opus-5-6", "", None, "%"):
            self.assertIsNone(self.pattern(model), model)


class OverrideTest(PricesCase):
    def test_change_keeps_the_other_keys(self):
        prices.load_prices(self.conn, {"claude-opus-5-6": {"input": 6.0}})
        price = prices.price_for(self.conn, "claude-opus-5-6")
        self.assertEqual((price["input"], price["output"], price["cache_read"], price["fast_mult"]), (6, 20, 0.2, 2))

    def test_new_pattern_without_cache_prices_counts_cached_tokens_at_the_input_rate(self):
        prices.load_prices(self.conn, {"new-model": {"input": 10.0, "output": 30.0}})
        # 1M each: 10 in, 10 cache read, 10 cache write, 10 1-hour write, 30 out.
        self.assertAlmostEqual(self.cost("new-model-large", *[1_000_000] * 5), 70.0, 9)

    def test_next_load_drops_old_overrides_and_the_hash_follows_the_table(self):
        built_in, built_in_hash = self.rows(), self.prices_hash()
        prices.load_prices(self.conn, {"new-model": {"input": 1, "output": 2}})
        self.assertNotEqual(self.prices_hash(), built_in_hash)
        prices.load_prices(self.conn)
        self.assertEqual((self.rows(), self.prices_hash()), (built_in, built_in_hash))

    def test_unchanged_prices_are_not_written_again(self):
        before = self.conn.total_changes
        prices.load_prices(self.conn)
        self.assertEqual(self.conn.total_changes, before)
        self.conn.execute("DELETE FROM prices WHERE pattern = 'claude-opus-5-6'")
        self.conn.commit()
        prices.load_prices(self.conn)
        self.assertEqual(len(self.rows()), len(BuiltInTableTest.EXPECTED))

    def test_invalid_overrides_raise_and_leave_the_table(self):
        before = self.rows()
        invalid = {
            "output": {"new-model": {"input": 1}},
            "input": {"new-model": {"output": 1}},
            "colour": {"claude-opus-5-6": {"colour": 1}},
            "cache_read": {"claude-opus-5-6": {"cache_read": -1}},
            "fast_mult": {"claude-opus-5-6": {"fast_mult": "two"}},
            "number": {"claude-opus-5-6": {"input": float("nan")}},
            "output must be a number from 0 to 1,000,000": {"new-model": {"input": 1, "output": 1e308}},
            "long_over must be a number from 0 to 1,000,000,000,000": {"claude-opus-5-6": {"long_over": 1e20}},
            "fast_mult must": {"claude-opus-5-6": {"fast_mult": 1e7}},
            "empty": {"": {"input": 1, "output": 1}},
        }
        for word, overrides in invalid.items():
            with self.subTest(word), self.assertRaisesRegex(ValueError, word):
                prices.load_prices(self.conn, overrides)
            with self.subTest(word, check=True), self.assertRaisesRegex(ValueError, word):
                prices.check(overrides)
            self.assertEqual(self.rows(), before)


class CompleteTest(PricesCase):
    """The rates that ``prices set`` leaves out."""

    def effective(self, pattern, **values):
        completed, notes = prices.complete(pattern, values)
        prices.load_prices(self.conn, {pattern: completed})
        return prices.price_for(self.conn, pattern), "; ".join(notes)

    def test_new_pattern_pays_the_input_rate_for_cache_tokens(self):
        price, notes = self.effective("new-model", input=3.0, output=9.0)
        self.assertEqual((price["cache_read"], price["cache_write"]), (3.0, 3.0))
        # 1M each: 3 in, 3 cache read, 3 cache write, 3 1-hour write, 9 out; no fast or long-context factor.
        self.assertAlmostEqual(prices.cost(price, *[1_000_000] * 5, speed="fast"), 21.0, 9)
        self.assertIn("cache read 3 (the input rate); cache write 3 (the input rate)", notes)
        self.assertIn("1-hour cache write at the cache write rate", notes)

    def test_built_in_pattern_keeps_its_other_rates(self):
        price, notes = self.effective("claude-haiku-5-5", input=3.0, output=9.0)
        self.assertEqual((price["input"], price["cache_read"], price["cache_write"], price["cache_write_1h"]),
                         (3.0, 0.01, 0.125, 0.2))
        self.assertEqual((price["long_over"], price["long_in_mult"]), (100_000, 5))
        for part in ("cache read 0.01 (built-in)", "over 100,000 tokens in x5, out x5 (built-in)"):
            self.assertIn(part, notes)

    def test_given_rates_are_used_and_not_mentioned(self):
        given = dict(input=3.0, output=9.0, cache_read=0.0, cache_write=4.0, cache_write_1h=5.0, long_over=10.0,
                     long_in_mult=2.0, long_out_mult=3.0, fast_mult=4.0)
        price, notes = self.effective("claude-opus-5-6", **given)
        self.assertEqual({key: price[key] for key in given}, given)
        self.assertEqual(notes, "")


class ConfigPriceTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "sub" / "config.ini"

    def test_set_replaces_one_section_and_keeps_the_rest(self):
        config.add_machine("buildbox", "alex@buildbox", self.file)
        config.set_price("model-a", {"input": 0.1, "output": 2, "fast_mult": 2}, self.file)
        config.set_price("model-b", {"input": 1, "output": 1}, self.file)
        config.set_price("model-a", {"input": 3, "output": 4}, self.file)
        cfg = config.load(self.file)
        self.assertEqual(cfg.prices, {"model-a": {"input": 3.0, "output": 4.0},
                                      "model-b": {"input": 1.0, "output": 1.0}})
        self.assertEqual(cfg.machines, {"buildbox": "alex@buildbox"})

    def test_remove(self):
        config.set_price("model-a", {"input": 1, "output": 2}, self.file)
        self.assertFalse(config.remove_price("model", self.file))
        self.assertTrue(config.remove_price("model-a", self.file))
        self.assertEqual(config.load(self.file).prices, {})
        self.assertFalse(config.remove_price("model-a", self.file))

    def test_unsafe_prefixes_are_refused_before_anything_is_written(self):
        for prefix in ("", " ", " a", "a\n[machine:x]", "a\rb", "a]", "[a", "a\x1b", "a\u2028b", "a\tb"):
            with self.subTest(repr(prefix)), self.assertRaises(ValueError):
                config.set_price(prefix, {"input": 1, "output": 1}, self.file)
        self.assertFalse(self.file.exists())

    def test_bad_values_are_refused(self):
        for values in ({"input": -1}, {"input": float("nan")}, {"input": "1"}, {"input": True}, {"colour": 1}, {},
                       {"input": 1e6 + 1}, {"input": float("inf")}, {"long_over": 1e12 + 1},
                       {"long_in_mult": 1e7}):
            with self.subTest(values), self.assertRaises(ValueError):
                config.set_price("model-a", values, self.file)
        self.assertFalse(self.file.exists())


if __name__ == "__main__":
    unittest.main()
