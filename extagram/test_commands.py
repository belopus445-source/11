import unittest

from .commands import CommandError, SpamRequest, is_exact_command, parse_spam


class CommandParserTests(unittest.TestCase):
    def test_spam_command(self) -> None:
        self.assertEqual(parse_spam(".spam hi .3"), SpamRequest("hi", 3))

    def test_spam_keeps_punctuation_and_newlines(self) -> None:
        request = parse_spam(".SPAM wait...\nnow .2")
        self.assertEqual(request, SpamRequest("wait...\nnow", 2))

    def test_count_limit(self) -> None:
        with self.assertRaises(CommandError):
            parse_spam(".spam hi .6", max_count=5)

    def test_zero_count_is_rejected(self) -> None:
        with self.assertRaises(CommandError):
            parse_spam(".spam hi .0")

    def test_other_commands_do_not_parse_as_spam(self) -> None:
        self.assertIsNone(parse_spam(".id"))
        self.assertTrue(is_exact_command(" .ID ", ".id"))


if __name__ == "__main__":
    unittest.main()
