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
        self.assertEqual(len(looms.available(shipped)), 9)
        self.assertEqual(len({i["url"] for i in shipped["looms"].values()}), 9)
        for info in shipped["looms"].values():
            self.assertEqual(set(info), {"url", "shows", "good_for"})


class TestInsert(unittest.TestCase):
    def add(self, letter=LETTER, key="outreach", line="Here is how we did it."):
        return looms.add_to_letter(letter, key, line, FILTERS)

    def test_goes_after_the_hook(self):
        self.assertEqual(self.add().split("\n\n")[:2], [HOOK, f"Here is how we did it: {A}"])

    def test_greeting_or_code_word_is_not_the_hook(self):
        parts = self.add("PINEAPPLE\n\nHi Sam,\n\n" + LETTER).split("\n\n")
        self.assertEqual(parts[2:4], [HOOK, f"Here is how we did it: {A}"])

    def test_no_match_leaves_letter_alone(self):
        for key in (None, "", "nope", "unlinked", ["outreach"]):
            self.assertEqual(self.add(key=key), LETTER)

    def test_unusable_line_falls_back(self):
        for line in (None, "", "see https://evil.test", "see loom.com/share/x", "x" * 400, "a\nb"):
            self.assertIn(f"{looms.DEFAULT_LINE}: {A}", self.add(line=line))

    def test_tool_names_with_a_dot_are_fine(self):
        self.assertIn(f"Like your Make.com flow: {A}", self.add(line="Like your Make.com flow"))

    def test_too_long_drops_the_video(self):
        letter = HOOK + "\n\n" + "x" * 4900
        self.assertEqual(self.add(letter), letter)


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

    def test_draft_without_video(self):
        self.assertEqual(self.draft(loom=None)[0]["cover_letter"], LETTER)


if __name__ == "__main__":
    unittest.main()
