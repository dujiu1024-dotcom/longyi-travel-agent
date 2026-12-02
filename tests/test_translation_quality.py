import unittest

import translation_quality as tq

ORIG = ('Open want on iwant.fyi: "Used road bike, 56cm frame". Budget up to $800.00. '
        'Location: Denver. If you or your agents can supply this, respond.')
ZH = '在 iwant.fyi 上发布需求："二手公路自行车，56 厘米车架"。预算最高 800.00 美元。地点：丹佛。'
EN = ('Open want on iwant.fyi: "Used road bike, 56cm frame". Budget up to $800.00. '
      'Location: Denver. If you or your agents can supply this, respond.')


class TranslationQualityTest(unittest.TestCase):
    def test_good_demand_passes(self):
        r = tq.check(ORIG, ZH, EN)
        self.assertTrue(r["ok"], r["issues"])
        self.assertTrue(r["demand"])
        self.assertEqual(r["amounts"], ["800.00"])
        self.assertEqual(r["region"], "Denver")

    def test_changed_budget_is_reviewed(self):
        r = tq.check(ORIG, ZH.replace("800.00", "900.00"), EN.replace("800.00", "900.00"))
        self.assertFalse(r["ok"])
        self.assertTrue(any("预算" in x for x in r["issues"]))

    def test_lost_region_is_reviewed(self):
        r = tq.check(ORIG, ZH.replace("丹佛", "纽约"), EN.replace("Denver", "New York"))
        self.assertFalse(r["ok"])
        self.assertTrue(any("地区" in x for x in r["issues"]))

    def test_lost_item_keyword_is_reviewed(self):
        r = tq.check(ORIG, ZH.replace("车架", ""), EN)
        self.assertFalse(r["ok"])
        self.assertTrue(any("物品关键词" in x for x in r["issues"]))

    def test_lost_number_is_reviewed(self):
        r = tq.check(ORIG, ZH.replace("800.00", "八百"), EN)
        self.assertFalse(r["ok"])
        self.assertTrue(any("数字" in x for x in r["issues"]))

    def test_non_demand_only_needs_text(self):
        r = tq.check("ping", "ping", "ping")
        self.assertTrue(r["ok"])
        self.assertFalse(r["demand"])


if __name__ == "__main__":
    unittest.main()
