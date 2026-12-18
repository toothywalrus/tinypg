"""Lesson 22: tinypg's scanner and parser on their own, and against what
PostgreSQL 19.0 made of the same statements (tools/record_parser.py)."""

import contextlib
import io
import os
import types
import unittest

from tinypg.cli import cmd_compare_parser
from tinypg.parser import NotInSubset, ParseError, out, parse, scan, tree

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_parser.json")


def shape(sql):
    """The first column's expression, with brackets around every operator."""
    def text(x):
        kids = [text(v) for v in (getattr(x, "lexpr", None), getattr(x, "rexpr", None)) if v]
        if kids:
            return "(" + f" {x.name[0]} ".join(kids if len(kids) == 2 else ["", *kids]).strip() + ")"
        if hasattr(x, "boolop"):
            return f"{x.boolop}[{' '.join(map(text, x.args))}]"
        return str(x.val) if hasattr(x, "val") else ".".join(x.fields)
    return text(parse(sql)[0].stmt.targetList[0].val)


class ScannerTest(unittest.TestCase):
    def kinds(self, sql):
        return [t.kind for t in scan(sql)[:-1]]

    def test_operators_stop_before_a_sign_and_a_comment(self):
        self.assertEqual([t.value for t in scan("a=-1 @- b*/**/c")[:-1]],
                         ["a", "=", "-", 1, "@-", "b", "*", "c"])

    def test_names_and_keywords(self):
        self.assertEqual([t.value for t in scan('Price "Price" "a""b"')[:-1]], ["price", "Price", 'a"b'])
        self.assertEqual(self.kinds("SELECT selects"), ["select", "IDENT"])

    def test_locations_count_bytes(self):
        self.assertEqual([t.location for t in scan("é é")], [0, 3, 5])


class GrammarTest(unittest.TestCase):
    def test_precedence(self):
        self.assertEqual(shape("SELECT a + b * c ^ 2"), "(a + (b * (c ^ 2)))")
        self.assertEqual(shape("SELECT a - b - c"), "((a - b) - c)")
        self.assertEqual(shape("SELECT 2 ^ 3 ^ 2"), "((2 ^ 3) ^ 2)")
        self.assertEqual(shape("SELECT -2 ^ 2"), "(-2 ^ 2)")
        self.assertEqual(shape("SELECT NOT a = b OR c"), "or[not[(a = b)] c]")

    def test_and_is_flat_from_the_left(self):
        self.assertEqual(shape("SELECT a AND b AND c"), "and[a b c]")
        self.assertEqual(shape("SELECT a AND (b AND c)"), "and[a and[b c]]")

    def test_errors(self):
        for sql, message, at in (("SELECT a = b = c", 'syntax error at or near "="', 13),
                                 ("SELECT 1 +", "syntax error at end of input", 10),
                                 ("SELECT 12ab", 'trailing junk after numeric literal at or near "12ab"', 7)):
            with self.assertRaises(ParseError) as e:
                parse(sql)
            self.assertEqual((str(e.exception), e.exception.location), (message, at))

    def test_outside_the_subset_is_not_an_error_of_the_text(self):
        for sql in ("SELECT (SELECT 1)", "INSERT INTO t VALUES (1)", "SELECT CASE WHEN a THEN b END"):
            with self.assertRaises(NotInSubset):
                parse(sql)

    def test_out_and_tree(self):
        self.assertIn('{A_EXPR :name ("\\<>") :lexpr', out(parse("SELECT a <> b")))
        self.assertEqual(tree(parse("SELECT -1")[0])[-1].strip(), "A_Const -1 @7")


class Postgres19ParserTest(unittest.TestCase):
    def test_every_recorded_statement(self):
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            status = cmd_compare_parser(types.SimpleNamespace(fixture=FIXTURE))
        self.assertEqual(status, 0, printed.getvalue())


if __name__ == "__main__":
    unittest.main()
