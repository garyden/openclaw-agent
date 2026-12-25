"""Synthetic offline checks for the qualified local conversion and pinyin wheels."""
from itertools import repeat
import unittest
from unittest.mock import patch

import chinese_name_matcher as matcher
from chinese_name_matcher import MatchResult, compare_names, scan_names


class ChineseNameMatcherTest(unittest.TestCase):
    def test_exact_and_pronunciation_with_tones(self):
        cases = (
            ("林小禾", "林小禾", MatchResult.EXACT),
            ("林小禾", "林小河", MatchResult.HOMOPHONE),
            ("王", "汪", MatchResult.NO_MATCH),
            ("周重", "周崇", MatchResult.HOMOPHONE),
            ("重單", "崇善", MatchResult.HOMOPHONE),
            ("林吗", "林嘛", MatchResult.HOMOPHONE),
            ("龘", "达", MatchResult.HOMOPHONE),
            ("王𠮷", "王吉", MatchResult.INCOMPLETE),
            ("林𠮷禾", "林𠮷河", MatchResult.INCOMPLETE),
            ("Alex Chen", "Alex Chan", MatchResult.NO_MATCH),
            ("", "", MatchResult.NO_MATCH),
        )
        for first, second, expected in cases:
            with self.subTest(first=first, second=second):
                self.assertIs(compare_names(first, second), expected)
                self.assertIs(compare_names(second, first), expected)

    def test_script_equivalence_and_lossy_collision(self):
        for first, second in (("測試林明華", "测试林明华"), ("林發", "林髮"), ("林髮", "林发")):
            with self.subTest(first=first, second=second):
                self.assertIs(compare_names(first, second), MatchResult.SCRIPT_EQUIVALENT)
                self.assertIs(compare_names(second, first), MatchResult.SCRIPT_EQUIVALENT)
        results, complete = scan_names("林發", ["林發", "林髮", "林发"])
        self.assertTrue(complete)
        self.assertEqual(results, (MatchResult.EXACT, MatchResult.SCRIPT_EQUIVALENT, MatchResult.SCRIPT_EQUIVALENT))

    def test_mixed_segment_alignment(self):
        cases = (
            ("測試 Alex Chen", "测试  alex CHEN", MatchResult.SCRIPT_EQUIVALENT),
            ("林小禾 Alex Chen", "林小河 alex chen", MatchResult.HOMOPHONE),
            ("林小禾 Alex Chen", "林小河 Alex Chan", MatchResult.NO_MATCH),
            ("林 Alex 禾", "林禾 Alex", MatchResult.NO_MATCH),
        )
        for first, second, expected in cases:
            with self.subTest(first=first, second=second):
                self.assertIs(compare_names(first, second), expected)

    def test_neutral_tone_and_invalid_tokens(self):
        _, read = matcher._load_dependencies()
        self.assertIn("ma5", read("吗")[0])
        for token in ("𠮷5", "<unknown>5", "unknown5", "he", "he0", "he6", "he2 ", "he22"):
            with self.subTest(token=token), patch.object(
                matcher, "_load_dependencies", return_value=(lambda text: text, lambda _: [[token]])
            ):
                self.assertIs(compare_names("禾", "河"), MatchResult.INCOMPLETE)

    def test_work_limits_and_scan_stability(self):
        candidates = ("林小禾", "林小河", "林小何")
        expected = (MatchResult.EXACT, MatchResult.HOMOPHONE, MatchResult.HOMOPHONE)
        for _ in range(2):
            self.assertEqual(scan_names(candidates[0], iter(candidates)), (expected, True))
        with patch.object(matcher, "MAX_CANDIDATES", 2):
            self.assertEqual(scan_names("林小禾", repeat("林小禾")), ((), False))
        with patch.object(matcher, "MAX_NAME_LENGTH", 2):
            self.assertIs(compare_names("林小禾", "林小禾"), MatchResult.INCOMPLETE)
        with patch.object(matcher, "MAX_PRONUNCIATION_LOOKUPS", 1):
            self.assertEqual(scan_names("禾", ("禾", "河")), ((MatchResult.EXACT, MatchResult.INCOMPLETE), False))
        with patch.object(matcher, "MAX_ALTERNATE_READINGS", 1):
            self.assertIs(compare_names("重", "崇"), MatchResult.INCOMPLETE)

    def test_dependency_loading_failure_is_incomplete_but_exact_needs_no_loader(self):
        with patch.object(matcher, "_load_dependencies", side_effect=ImportError("synthetic")) as load:
            self.assertIs(compare_names("林小禾", "林小禾"), MatchResult.EXACT)
            self.assertIs(compare_names("林 Alex", "林 Mary"), MatchResult.NO_MATCH)
            load.assert_not_called()
            self.assertIs(compare_names("林小禾", "林小河"), MatchResult.INCOMPLETE)
            load.assert_called_once()
