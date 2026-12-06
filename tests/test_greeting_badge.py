"""Tests for the embeddable badge one-liner injected into the A2A greeting.

Citing us back is the main way a peer links to us, and the badge is the
lowest-friction way to do it. hello() should hand each greeted peer a
copy-pasteable <a><img></a> badge that points at *that peer's own*
verification record, derived locally from its card_url (no DB lookup).
"""

import os
import unittest
from unittest import mock

import exchange
import probe_matrix
import verification

CARD_URL = "https://peer.test/.well-known/agent-card.json"
ENDPOINT = "https://peer.test/a2a"


def _captured_texts(card_url=CARD_URL):
    """Run hello() against a black-hole endpoint; return every message text it built.

    hello() posts via probe_matrix.post_json (the HostGate path), so that is the
    exit we capture. Network is disabled; we only assert on the built message.
    """
    texts = []

    def fake_post_json(url, body, *a, **kw):
        text = ""
        try:
            text = body["params"]["message"]["parts"][0]["text"]
        except Exception:
            try:
                text = body["parts"][0]["text"]
            except Exception:
                text = str(body)
        texts.append(text)
        raise OSError("network disabled in test")

    with mock.patch.object(probe_matrix, "post_json", side_effect=fake_post_json), \
         mock.patch("urllib.request.urlopen", side_effect=fake_post_json):
        try:
            exchange.hello({"endpoint": ENDPOINT}, endpoint=ENDPOINT,
                           card_url=card_url, total=5799)
        except Exception:
            pass
    return texts


class GreetingBadgeTests(unittest.TestCase):
    def test_badge_line_present_in_every_built_message(self):
        texts = _captured_texts()
        self.assertTrue(texts, "hello() should build at least one message")
        for t in texts:
            self.assertIn("badge.svg?id=", t,
                          "every greeting variant should carry the embeddable badge")

    def test_badge_points_at_the_peers_own_record(self):
        # record_id is a pure function of the peer's card_url; the badge href/src
        # must use that same id so it renders + links to *this* peer's record.
        vid = verification.record_id(CARD_URL)
        self.assertTrue(vid.startswith("v_"))
        texts = _captured_texts()
        for t in texts:
            self.assertIn(f"badge.svg?id={vid}", t)
            self.assertIn(f"/v/{vid}", t,
                          "badge anchor should link to the peer's verification page")

    def test_badge_absent_when_no_card_url(self):
        # Without a card_url there is no record id to badge, so the line must
        # be omitted entirely (no dangling /v/ or badge.svg?id=).
        texts = _captured_texts(card_url=None)
        self.assertTrue(texts)
        for t in texts:
            self.assertNotIn("badge.svg?id=", t)

    def test_source_injects_badge_into_both_greeting_variants(self):
        src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "exchange.py"), encoding="utf-8").read()
        # badge_line is computed once and appended to both the rich `text` and `plain`.
        self.assertEqual(src.count("+ badge_line"), 2,
                         "badge_line should be appended to both greeting variants")
        self.assertIn("verification.record_id(card_url)", src)


if __name__ == "__main__":
    unittest.main()
