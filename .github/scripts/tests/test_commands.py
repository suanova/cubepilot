import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from repo_agent.commands import CommandError, parse_comment


class ParseCommentTests(unittest.TestCase):
    def test_cherrypick(self):
        cmd = parse_comment("/cherrypick release-2.0")
        self.assertEqual(cmd.kind, "cherrypick")
        self.assertEqual(cmd.targets, ["release-2.0"])

    def test_cherrypick_alias_and_multiple_targets(self):
        cmd = parse_comment("/cherry-pick release-2.0 release-2.1")
        self.assertEqual(cmd.kind, "cherrypick")
        self.assertEqual(cmd.targets, ["release-2.0", "release-2.1"])

    def test_cherrypick_quoted_targets(self):
        cmd = parse_comment('/cherry-pick "release-2.0" \'release-2.1\'')
        self.assertEqual(cmd.targets, ["release-2.0", "release-2.1"])

    def test_cherrypick_deduplicates_targets(self):
        cmd = parse_comment("/cherrypick release-2.0 release-2.0")
        self.assertEqual(cmd.targets, ["release-2.0"])

    def test_cherrypick_first_line_only(self):
        cmd = parse_comment("/cherrypick release-2.0\nignored lines")
        self.assertEqual(cmd.targets, ["release-2.0"])

    def test_cherrypick_leading_whitespace(self):
        cmd = parse_comment("  /cherrypick release-2.0")
        self.assertEqual(cmd.targets, ["release-2.0"])

    def test_cherrypick_missing_target(self):
        with self.assertRaises(CommandError):
            parse_comment("/cherrypick")

    def test_cherrypick_rejects_dash_target(self):
        with self.assertRaises(CommandError):
            parse_comment("/cherrypick -evil")

    def test_mention_quoted(self):
        cmd = parse_comment('@suanova-bot "finish the follow up we describe in the pr description"')
        self.assertEqual(cmd.kind, "task")
        self.assertEqual(cmd.trigger, "mention")
        self.assertEqual(cmd.instruction, "finish the follow up we describe in the pr description")

    def test_mention_quoted_multiline(self):
        cmd = parse_comment('@suanova-bot "line one\nline two"')
        self.assertEqual(cmd.instruction, "line one\nline two")

    def test_mention_single_quoted(self):
        cmd = parse_comment("@suanova-bot 'do the thing'")
        self.assertEqual(cmd.instruction, "do the thing")

    def test_mention_unquoted_multiline(self):
        cmd = parse_comment("@suanova-bot do the thing\nmore detail")
        self.assertEqual(cmd.instruction, "do the thing\nmore detail")

    def test_mention_unterminated_quote(self):
        with self.assertRaises(CommandError):
            parse_comment('@suanova-bot "unterminated')

    def test_mention_trailing_after_quote(self):
        with self.assertRaises(CommandError):
            parse_comment('@suanova-bot "hi" extra')

    def test_mention_empty(self):
        with self.assertRaises(CommandError):
            parse_comment("@suanova-bot")
        with self.assertRaises(CommandError):
            parse_comment('@suanova-bot ""')

    def test_mention(self):
        cmd = parse_comment("@suanova-bot why is CI failing?")
        self.assertEqual(cmd.kind, "task")
        self.assertEqual(cmd.trigger, "mention")
        self.assertEqual(cmd.instruction, "why is CI failing?")

    def test_mention_with_colon(self):
        cmd = parse_comment("@suanova-bot: fix the test")
        self.assertEqual(cmd.instruction, "fix the test")

    def test_mention_newline_before_quoted_instruction(self):
        cmd = parse_comment('@suanova-bot\n"fix the tests"')
        self.assertEqual(cmd.instruction, "fix the tests")

    def test_mention_with_leading_whitespace(self):
        cmd = parse_comment("  @suanova-bot explain this PR")
        self.assertEqual(cmd.trigger, "mention")
        self.assertEqual(cmd.instruction, "explain this PR")

    def test_agent_alias_is_not_supported(self):
        self.assertIsNone(parse_comment("@suanova-agent explain this PR"))

    def test_task_command_is_not_a_trigger(self):
        self.assertIsNone(parse_comment('/task "do the thing"'))

    def test_non_command(self):
        self.assertIsNone(parse_comment("hello world"))
        self.assertIsNone(parse_comment(""))

    def test_malformed_prefix_is_not_a_command(self):
        self.assertIsNone(parse_comment("/cherrypickx release-2.0"))
        self.assertIsNone(parse_comment("@suanova-bot-ci retry"))


if __name__ == "__main__":
    unittest.main()
