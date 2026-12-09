"""``tests/yamlmini.py`` itself: every construct it claims to read, and every one it
refuses.

The point of these tests is not that the parser is general -- it is not -- but that
the four config files in this repo are read *exactly* as written, and that anything
outside that subset fails loudly instead of being mis-read. A parser that quietly
swallowed a tab or an anchor would let ``tests/test_ha_automation.py`` pass on a
file Home Assistant then rejects.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from tests import yamlmini


class MappingTests(unittest.TestCase):
    def test_a_flat_mapping(self):
        self.assertEqual(yamlmini.loads("a: 1\nb: two\n"), {"a": 1, "b": "two"})

    def test_nested_mappings(self):
        text = "outer:\n  inner: value\n  deeper:\n    leaf: yes please\n"
        self.assertEqual(
            yamlmini.loads(text),
            {"outer": {"inner": "value", "deeper": {"leaf": "yes please"}}},
        )

    def test_a_key_with_nothing_after_it_is_null(self):
        self.assertEqual(yamlmini.loads("a:\nb: 1\n"), {"a": None, "b": 1})

    def test_an_inline_comment_is_stripped_from_an_unquoted_value(self):
        self.assertEqual(yamlmini.loads("a: 1 # one\n"), {"a": 1})

    def test_a_hash_inside_a_quoted_scalar_is_not_a_comment(self):
        self.assertEqual(yamlmini.loads('a: "1 # not a comment"\n'),
                         {"a": "1 # not a comment"})

    def test_full_line_comments_and_blank_lines_are_ignored(self):
        text = "# leading\n\na: 1\n\n  # indented comment\nb: 2\n"
        self.assertEqual(yamlmini.loads(text), {"a": 1, "b": 2})

    def test_a_leading_document_marker_is_allowed(self):
        self.assertEqual(yamlmini.loads("---\na: 1\n"), {"a": 1})

    def test_an_empty_document_is_none(self):
        self.assertIsNone(yamlmini.loads(""))
        self.assertIsNone(yamlmini.loads("# only a comment\n"))


class SequenceTests(unittest.TestCase):
    def test_a_sequence_of_scalars(self):
        self.assertEqual(yamlmini.loads("a:\n  - one\n  - two\n"),
                         {"a": ["one", "two"]})

    def test_a_sequence_of_mappings_with_continuation_lines(self):
        text = (
            "trigger:\n"
            "  - platform: webhook\n"
            "    webhook_id: abc\n"
            "    local_only: true\n"
        )
        self.assertEqual(
            yamlmini.loads(text),
            {"trigger": [{"platform": "webhook", "webhook_id": "abc",
                          "local_only": True}]},
        )

    def test_a_sequence_nested_inside_a_sequence_item(self):
        text = (
            "receivers:\n"
            "  - name: phone\n"
            "    webhook_configs:\n"
            "      - url_file: /run/secret\n"
            "        send_resolved: true\n"
        )
        self.assertEqual(
            yamlmini.loads(text),
            {"receivers": [{"name": "phone", "webhook_configs": [
                {"url_file": "/run/secret", "send_resolved": True}]}]},
        )

    def test_a_sequence_at_the_same_indent_as_its_key(self):
        self.assertEqual(yamlmini.loads("a:\n- one\n- two\n"), {"a": ["one", "two"]})

    def test_a_quoted_scalar_with_a_colon_is_not_a_key(self):
        self.assertEqual(yamlmini.loads("a:\n  - 'host:9093'\n"),
                         {"a": ["host:9093"]})

    def test_an_item_with_nothing_after_the_dash_is_null(self):
        self.assertEqual(yamlmini.loads("a:\n  -\n"), {"a": [None]})


class ScalarTests(unittest.TestCase):
    def test_scalars_keep_their_type(self):
        parsed = yamlmini.loads(
            "yes: true\nno: false\nnothing: null\ntilde: ~\n"
            "count: 1600\nnegative: -3\nratio: 0.5\nword: disable\n"
        )
        self.assertEqual(
            parsed,
            {"yes": True, "no": False, "nothing": None, "tilde": None,
             "count": 1600, "negative": -3, "ratio": 0.5, "word": "disable"},
        )

    def test_a_duration_is_text_not_a_number(self):
        self.assertEqual(yamlmini.loads("repeat_interval: 12h\n"),
                         {"repeat_interval": "12h"})

    def test_single_quotes_escape_by_doubling(self):
        self.assertEqual(yamlmini.loads("a: 'it''s fine'\n"), {"a": "it's fine"})

    def test_double_quotes_keep_the_hash_and_the_colon(self):
        self.assertEqual(yamlmini.loads('a: "x: y # z"\n'), {"a": "x: y # z"})

    def test_a_template_in_a_quoted_scalar_is_text(self):
        text = 'message: "{{ trigger.json.status }}"\n'
        self.assertEqual(yamlmini.loads(text),
                         {"message": "{{ trigger.json.status }}"})


class BlockScalarTests(unittest.TestCase):
    def test_a_literal_block_keeps_newlines_and_adds_a_final_one(self):
        text = "a: |\n  line one\n  line two\nb: 1\n"
        self.assertEqual(yamlmini.loads(text),
                         {"a": "line one\nline two\n", "b": 1})

    def test_a_folded_block_joins_with_spaces(self):
        text = "a: >\n  one\n  two\nb: 1\n"
        self.assertEqual(yamlmini.loads(text), {"a": "one two\n", "b": 1})

    def test_the_strip_marker_drops_the_final_newline(self):
        self.assertEqual(yamlmini.loads("a: |-\n  x\n")["a"], "x")
        self.assertEqual(yamlmini.loads("a: >-\n  x\n  y\n")["a"], "x y")

    def test_a_block_scalar_ends_at_the_next_key(self):
        text = "a: >-\n  kept\nb:\n  nested: 1\n"
        self.assertEqual(yamlmini.loads(text), {"a": "kept", "b": {"nested": 1}})


class RefusedTests(unittest.TestCase):
    def assertRefused(self, text, fragment):
        with self.assertRaises(yamlmini.YamlError) as caught:
            yamlmini.loads(text)
        self.assertIn(fragment, str(caught.exception).lower())

    def test_a_tab_is_refused(self):
        self.assertRefused("a:\n\tb: 1\n", "tab")

    def test_a_flow_sequence_is_refused(self):
        self.assertRefused("targets: ['a:1', 'b:2']\n", "flow")

    def test_a_flow_mapping_is_refused(self):
        self.assertRefused("labels: {a: b}\n", "flow")

    def test_an_anchor_is_refused(self):
        self.assertRefused("a: &anchor value\n", "anchor")

    def test_an_alias_is_refused(self):
        self.assertRefused("a: *anchor\n", "alias")

    def test_a_second_document_is_refused(self):
        self.assertRefused("a: 1\n---\nb: 2\n", "multiple documents")

    def test_a_duplicate_key_is_refused(self):
        self.assertRefused("a: 1\na: 2\n", "duplicate key")

    def test_a_quoted_key_is_refused(self):
        self.assertRefused('"a": 1\n', "quoted key")

    def test_a_line_without_a_colon_is_refused(self):
        self.assertRefused("a: 1\nnonsense\n", "expected")

    def test_inconsistent_indentation_is_refused(self):
        self.assertRefused("a:\n    deep: 1\n  shallower: 2\n", "indentation")

    def test_a_sequence_where_a_key_belongs_is_refused(self):
        self.assertRefused("a: 1\n- two\n", "sequence item")

    def test_an_unterminated_quote_is_refused(self):
        self.assertRefused('a: "open\n', "unterminated")

    def test_a_colon_in_a_plain_value_is_refused(self):
        self.assertRefused("a: one: two\n", "quote it")

    def test_a_colon_in_a_quoted_value_is_fine(self):
        self.assertEqual(yamlmini.loads('a: "one: two"\n'), {"a": "one: two"})


class RepoFileTests(unittest.TestCase):
    """The config files this parser exists for."""

    FILES = (
        "grafana/provisioning/datasources/garmin.yml",
        "grafana/provisioning/dashboards/garmin.yml",
        "monitoring/alertmanager.yml",
        "monitoring/prometheus.yml.example",
        "ha/garmin_alerts.yaml",
        # Phase 10: the CI workflow itself is YAML the runner has to parse, so it is
        # parsed here too -- a stray tab or a bad indent fails a test instead of a push.
        ".github/workflows/ci.yml",
        ".github/dependabot.yml",
    )

    def test_every_repo_config_file_parses(self):
        for name in self.FILES:
            with self.subTest(name):
                parsed = yamlmini.load(name)
                self.assertIsInstance(parsed, dict, name)

    def test_load_and_loads_agree(self):
        name = "monitoring/alertmanager.yml"
        self.assertEqual(yamlmini.load(name),
                         yamlmini.loads(Path(name).read_text()))


if __name__ == "__main__":
    unittest.main()
