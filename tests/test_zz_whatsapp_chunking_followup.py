from __future__ import annotations

import unittest

# unittest discovery adds the tests directory to sys.path. This name reuses the
# already-loaded main suite instead of importing a second copy under tests.*.
from test_whatsapp_markdown import helpers


class WhatsAppChunkingFollowUpTests(unittest.TestCase):
    def test_code_block_split_has_no_marker_only_chunk(self) -> None:
        source = "```multiline code\nline 2 long enough to split here\n```"
        chunks = helpers.split_whatsapp_text(source, 16)

        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(chunk.strip("`\n\r\t ") for chunk in chunks))
        self.assertNotIn("``````", chunks)

    def test_inline_markers_are_balanced_across_chunks(self) -> None:
        for marker in ("*", "_", "~"):
            with self.subTest(marker=marker):
                chunks = helpers.split_whatsapp_text(
                    marker + ("streaming payload " * 6) + marker,
                    32,
                )
                self.assertGreater(len(chunks), 1)
                self.assertTrue(all(chunk.startswith(marker) for chunk in chunks))
                self.assertTrue(all(chunk.endswith(marker) for chunk in chunks))
                self.assertTrue(all(chunk.strip("*_~\n\r\t ") for chunk in chunks))

    def test_exact_output_at_the_length_limit(self) -> None:
        split = helpers.split_whatsapp_text
        self.assertEqual(split("a" * 16, 16), ["a" * 16])
        self.assertEqual(split("a" * 17, 16), ["a" * 16, "a"])
        self.assertEqual(split("a" * 32, 16), ["a" * 16] * 2)
        self.assertEqual(split("a" * 33, 16), ["a" * 16] * 2 + ["a"])
        self.assertEqual(split("a" * 17, 5), ["a" * 16, "a"], "limits below 16 are raised to 16")
        self.assertEqual(split("", 16), [])
        # Emoji with skin tone modifiers are never cut between their code points.
        self.assertEqual(split("👍🏽" * 10, 16), ["👍🏽" * 8, "👍🏽" * 2])

    def test_closing_markers_count_against_the_limit(self) -> None:
        split = helpers.split_whatsapp_text
        self.assertEqual(split("*" + "a" * 14 + "*", 16), ["*" + "a" * 14 + "*"])
        self.assertEqual(split("*" + "a" * 15 + "*", 16), ["*" + "a" * 14 + "*", "*a*"])
        self.assertEqual(split("ab*cd", 16), ["ab*cd"], "an unpaired marker stays literal text")

    def test_url_ends_keep_balanced_brackets_and_drop_prose_punctuation(self) -> None:
        split = helpers.split_whatsapp_text
        self.assertEqual(
            split("see https://example.com/path[1] ok", 20),
            ["see ", "https://example.com/path[1]", " ok"],
        )
        self.assertEqual(
            split("see https://example.com/p{1}. ok", 20),
            ["see ", "https://example.com/p{1}", ". ok"],
        )
        self.assertEqual(split("go https://example.com/x]", 16), ["go ", "https://example.com/x", "]"])
        self.assertEqual(split("x https://e.com/a_(b) y", 16), ["x ", "https://e.com/a_(b)", " y"])

    def test_nested_code_and_style_reopen_in_order(self) -> None:
        split = helpers.split_whatsapp_text
        self.assertEqual(
            split("*bold ```code``` tail*", 16),
            ["*bold ```cod```*", "*```e``` tail*"],
        )
        self.assertEqual(
            split("_" + "a" * 8 + " *" + "b" * 8 + "* " + "c" * 8 + "_", 16),
            ["_aaaaaaaa *bbb*_", "_*bbbbb* cccccc_", "_cc_"],
        )
        self.assertEqual(
            split("```" + "c" * 20 + "```", 16),
            ["```cccccccccc```", "```cccccccccc```"],
        )
        self.assertEqual(
            split("hello @Alice Smith there friend", 16, atomic_texts=["@Alice Smith"]),
            ["hello ", "@Alice Smith the", "re friend"],
        )


if __name__ == "__main__":
    unittest.main()
