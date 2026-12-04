"""Tests for the server-side unclassified (`other`) split counts.

The cards page used to page through every `other` card (four requests) just to
fill in four counts (total / no_description / skill / domain). _other_split()
computes them in one pass server-side, and /api/other-counts serves them, so
the page makes a single cheap call instead.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import server  # noqa: E402


class HasDescTests(unittest.TestCase):
    """_has_desc mirrors the client hasDesc(): either locale description counts."""

    def test_either_description_field_counts(self):
        self.assertTrue(server._has_desc({"description": "hello"}))
        self.assertTrue(server._has_desc({"description_zh": "你好"}))

    def test_both_empty_is_no_description(self):
        self.assertFalse(server._has_desc({}))
        self.assertFalse(server._has_desc({"description": "", "description_zh": "  "}))

    def test_none_and_whitespace_only_are_empty(self):
        self.assertFalse(server._has_desc({"description": None}))
        self.assertFalse(server._has_desc({"description": "   \n "}))


class OtherSplitTests(unittest.TestCase):
    """_other_split: one pass over the `other` bucket, tallyOther() precedence."""

    CARDS = [
        # non-other categories must be ignored entirely
        {"slug": "in-dev", "category": "dev", "description": "x"},
        # other + description + skill -> skill
        {"slug": "a", "category": "other", "description": "has desc",
         "description_zh": "", "skills": ["s"]},
        # other + description, no skill -> domain
        {"slug": "b", "category": "other", "description": "desc only",
         "skills": []},
        # other + description_zh only, skill list -> skill
        {"slug": "c", "category": "other", "description": "",
         "description_zh": "仅中文描述", "skills": ["s1", "s2"]},
        # other + no description at all -> no_description
        {"slug": "d", "category": "other", "description": "",
         "description_zh": "  ", "skills": ["ignored"]},
        # other + missing description field -> no_description
        {"slug": "e", "category": "other", "skills": []},
    ]

    def setUp(self):
        self._orig = server._grid_doc
        server._grid_doc = lambda: {"updated": "2026-01-01T00:00:00Z",
                                    "cards": [dict(c) for c in self.CARDS]}

    def tearDown(self):
        server._grid_doc = self._orig

    def _split(self):
        return server._other_split()

    def test_total_counts_only_other(self):
        self.assertEqual(self._split()["total"], 5)  # 6 minus the dev card

    def test_no_description_precedence_over_skill(self):
        # A card with no description is no_description even if it has skills.
        s = self._split()
        self.assertEqual(s["no_description"], 2)  # d, e

    def test_skill_precedence_over_domain(self):
        s = self._split()
        self.assertEqual(s["skill"], 2)  # a, c

    def test_domain_is_the_remainder(self):
        s = self._split()
        self.assertEqual(s["domain"], 1)  # b

    def test_split_sums_to_total(self):
        s = self._split()
        self.assertEqual(s["no_description"] + s["skill"] + s["domain"],
                         s["total"])

    def test_matches_client_tally_other(self):
        # Server split must equal the client tallyOther() over the same rows.
        other = [c for c in self.CARDS if (c.get("category") or "other") == "other"]

        def client_has_desc(c):
            return bool(str(c.get("description") or "").strip()
                        or str(c.get("description_zh") or "").strip())

        out = {"total": len(other), "no_description": 0, "skill": 0, "domain": 0}
        for c in other:
            if not client_has_desc(c):
                out["no_description"] += 1
            elif (c.get("skills") or []):
                out["skill"] += 1
            else:
                out["domain"] += 1
        self.assertEqual(self._split(), out)


class OtherCountsRouteTests(unittest.TestCase):
    """The /api/other-counts handler serializes the split under 'other'."""

    def setUp(self):
        self._orig = server._grid_doc
        server._grid_doc = lambda: {
            "updated": "2026-01-01T00:00:00Z",
            "cards": [
                {"slug": "a", "category": "other", "description": "d", "skills": ["s"]},
                {"slug": "b", "category": "other", "description": "", "skills": []},
                {"slug": "c", "category": "dev", "description": "ignored"},
            ],
        }

    def tearDown(self):
        server._grid_doc = self._orig

    def test_handler_serves_other_split(self):
        captured = {}

        def fake_json(code, obj, extra=None, head=False):
            captured["code"] = code
            captured["obj"] = obj
            return (code, obj)

        h = server.Handler.__new__(server.Handler)
        h._json = fake_json
        h._other_counts(False)
        self.assertEqual(captured["code"], 200)
        obj = captured["obj"]
        self.assertIn("other", obj)
        self.assertIn("updated", obj)
        self.assertEqual(obj["other"]["total"], 2)   # only the `other` cards
        self.assertEqual(obj["other"]["skill"], 1)   # a
        self.assertEqual(obj["other"]["domain"], 0)
        self.assertEqual(obj["other"]["no_description"], 1)  # b


if __name__ == "__main__":
    unittest.main()