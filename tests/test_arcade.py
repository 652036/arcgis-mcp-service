from __future__ import annotations

import unittest

from arcgis_pro_mcp.arcade import validate_safe_arcade_expression


class SafeArcadeTests(unittest.TestCase):
    def test_accepts_field_literals_operators_and_pure_functions(self) -> None:
        accepted = (
            "IIf(IsEmpty($feature.NAME), 'Unknown', Upper($feature.NAME))",
            '$feature["道路名称"]',
            "$feature['a//b']",
            "'https://example.com'",
            '"https://example.com/a;b?c={d}"',
            "'A;B'",
            "'a {b}'",
            "IIf(IsEmpty($feature.URL), 'https://example.com', $feature.URL)",
            r"'it\'s // ok'",
            r"'escaped backslash \\'",
            "'a' + 'b'",
            "Concatenate('http://a', ';', '{b}')",
        )
        for expression in accepted:
            with self.subTest(expression=expression):
                self.assertEqual(validate_safe_arcade_expression(expression), expression)

    def test_rejects_remote_dynamic_comments_blocks_and_malformed_strings(self) -> None:
        blocked = (
            "FeatureSetByPortalItem(Portal('https://example.test'), 'id')",
            "FeatureSetByPortalItem/* bypass */('id')",
            "Evaluate('FeatureSetByPortalItem(...)')",
            "var x = 1; return x",
            "$map.VALUE",
            "// comment",
            "'https://example.com' // trailing comment",
            "1 + 1 // don't fail",
            "/* block */ 1",
            "1 /* 'unterminated */ + 2",
            "1 */ 2",
            "1; 2",
            "{x}",
            "'ok' + {x}",
            "'unterminated",
            '"unterminated',
            r"'dangling escape \\",
            r"'escaped quote \'",
            "'line1\nline2'",
            "'a''b'",
            "'a' 'b'",
            '`hello ${$feature.NAME}`',
        )
        for expression in blocked:
            with self.subTest(expression=expression):
                with self.assertRaises(RuntimeError):
                    validate_safe_arcade_expression(expression)


if __name__ == "__main__":
    unittest.main()
