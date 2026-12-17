"""Offline tests for choosing and inserting a Loom."""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
import cover_letter  # noqa: E402
import looms  # noqa: E402

A, B = ("https://www.loom.com/share/" + c * 32 for c in "ab")
FILTERS = {"scoring": {}, "looms": {
    "outreach": {"url": A, "shows": "Outreach system.", "good_for": "lead gen."},
    "stock": {"url": B, "shows": "Stock system.", "good_for": "inventory."},
    "unlinked": {"shows": "No link yet.", "good_for": "nothing."}}}
HOOK = "Most lead lists go stale before anyone has the time to call them."
LETTER = f"{HOOK}\n\nWe built something close.\n\nSarvesh"


class TestLibrary(unittest.TestCase):
    def test_only_videos_with_a_valid_link_are_offered(self):
        bad = {"looms": {**FILTERS["looms"],
                         "evil": {"url": "https://evil.test/x", "shows": "x", "good_for": "x"}}}
        with self.assertLogs("looms", "WARNING"):
            text = looms.instructions(bad)
        self.assertIn("- outreach: Outreach system.", text)
        for hidden in ("unlinked", "evil", "loom.com"):
            self.assertNotIn(hidden, text)

    def test_no_videos_means_no_prompt_text(self):
        self.assertEqual(looms.instructions({}), "")

    def test_shipped_videos_are_complete(self):
        shipped = config.load_filters()
        self.assertEqual(len(looms.available(shipped)), 10)
        self.assertEqual(len({i["url"] for i in shipped["looms"].values()}), 10)
        for info in shipped["looms"].values():
            self.assertEqual(set(info), {"url", "shows", "good_for"})


class TestInsert(unittest.TestCase):
    def add(self, letter=LETTER, key="outreach", line="Here is how we did it."):
        return looms.add_to_letter(letter, key, line, FILTERS)

    def test_whole_link_is_in_the_first_180_characters(self):
        longest = "x" * looms.max_line(A)
        for line in ("Here is how we did it.", longest, "y" * 400):
            letter = self.add(line=line)
            self.assertIn(A, letter[:180])
            self.assertTrue(letter.endswith("\n\n" + LETTER))
        self.assertTrue(self.add(line=longest).startswith(longest))

    def test_no_match_leaves_letter_alone(self):
        for key in (None, "", "nope", "unlinked", ["outreach"]):
            self.assertEqual(self.add(key=key), LETTER)

    def test_unusable_line_falls_back(self):
        for line in (None, "", "see https://evil.test", "see loom.com/share/x", "x" * 400, "a\nb"):
            self.assertIn(f"{looms.DEFAULT_LINE}: {A}", self.add(line=line))

    def test_tool_names_with_a_dot_are_fine(self):
        self.assertIn(f"Like your Make.com flow: {A}", self.add(line="Like your Make.com flow"))


class TestDraft(unittest.TestCase):
    def draft(self, **reply):
        body = {"apply": True, "estimated_weeks": 1, "cover_letter": LETTER, **reply}
        resp = mock.Mock()
        resp.json.return_value = {"content": [{"type": "text", "text": json.dumps(body)}]}
        with mock.patch.object(config, "ANTHROPIC_API_KEY", "k"), \
                mock.patch("cover_letter.requests.post", return_value=resp) as post:
            result = cover_letter.draft({"id": "1", "title": "Lead gen"}, FILTERS)
        return result, post.call_args.kwargs["json"]["system"]

    def test_draft_includes_the_chosen_video(self):
        result, system = self.draft(loom="stock", loom_line="A stock system we built")
        self.assertIn("--- VIDEOS ---", system)
        self.assertIn(f"A stock system we built: {B}", result["cover_letter"])

    def test_a_letter_never_goes_out_without_a_video(self):
        for loom in (None, "", "nope", ["stock"]):
            result, _ = self.draft(loom=loom, loom_line="About some other video")
            self.assertTrue(result["cover_letter"].startswith(f"{looms.DEFAULT_LINE}: {A}"))
            self.assertIn("No video was chosen", result["notes"][0])        # and it waits for you
        self.assertIn(B, self.draft(loom=" Stock ", loom_line="A stock system")[0]["cover_letter"])

    def test_a_weak_match_is_linked_but_you_are_told(self):
        result, _ = self.draft(loom="stock", loom_line="A stock system we built", loom_gap="an AI phone agent.")
        self.assertIn(B, result["cover_letter"])
        self.assertEqual(len(result["notes"]), 1)
        self.assertIn("A better one would show: an AI phone agent.", result["notes"][0])
        self.assertNotIn("phone agent", result["cover_letter"])
        self.assertEqual(self.draft(loom="stock", loom_line="A stock system we built", loom_gap="")[0]["notes"], [])

    def test_no_videos_at_all_leaves_the_letter_alone(self):
        with mock.patch.dict(FILTERS, {"looms": {}}):
            result, _ = self.draft(loom=None)
        self.assertEqual((result["cover_letter"], result["notes"]), (LETTER, []))


if __name__ == "__main__":
    unittest.main()
