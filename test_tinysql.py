"""Tests for tinysql. Run with: python -m pytest -q test_tinysql.py"""

import io
import os
import tempfile
import unittest

import tinysql


EMPLOYEES = [
    {"id": "1", "name": "Ada", "team_id": "10", "salary": "120000", "city": "Toronto"},
    {"id": "2", "name": "Grace", "team_id": "10", "salary": "135000", "city": "Vancouver"},
    {"id": "3", "name": "Linus", "team_id": "20", "salary": "98000", "city": "Toronto"},
    {"id": "4", "name": "Margaret", "team_id": "30", "salary": "150000", "city": ""},
    {"id": "5", "name": "Ken", "team_id": "40", "salary": "", "city": "Calgary"},
]

TEAMS = [
    {"id": "10", "team": "Platform"},
    {"id": "20", "team": "Infra"},
    {"id": "30", "team": "Research"},
]


def run(sql):
    return tinysql.query(sql, {"employees": EMPLOYEES, "teams": TEAMS})


def rows(sql):
    _, data = run(sql)
    return data


class TokenizerTests(unittest.TestCase):
    def test_splits_basic_tokens(self):
        tokens = tinysql.tokenize("SELECT a, 'b c' FROM t WHERE x >= 3")
        kinds = [t.kind for t in tokens]
        self.assertEqual(kinds[0], "keyword")
        self.assertIn("string", kinds)
        self.assertEqual([t.value for t in tokens if t.kind == "op"], [",", ">="])

    def test_comments_are_skipped(self):
        tokens = tinysql.tokenize("SELECT 1 -- trailing comment\n")
        self.assertEqual([t.value for t in tokens if t.kind != "eof"], ["SELECT", "1"])

    def test_escaped_quote_in_string(self):
        tokens = tinysql.tokenize("SELECT 'it''s'")
        self.assertEqual([t.value for t in tokens if t.kind == "string"], ["it's"])

    def test_unterminated_string_raises(self):
        with self.assertRaises(tinysql.ParseError):
            tinysql.tokenize("SELECT 'oops")


class ParserTests(unittest.TestCase):
    def test_star_projection(self):
        stmt = tinysql.parse("SELECT * FROM employees")
        self.assertEqual(stmt.table, "employees")
        self.assertEqual(len(stmt.items), 1)

    def test_table_alias_without_as(self):
        stmt = tinysql.parse("SELECT e.name FROM employees e")
        self.assertEqual(stmt.alias, "e")

    def test_where_precedence_and_binds_tighter_than_or(self):
        stmt = tinysql.parse("SELECT name FROM employees WHERE a = 1 OR b = 2 AND c = 3")
        self.assertIsInstance(stmt.where, tinysql.Binary)
        self.assertEqual(stmt.where.op, "OR")
        self.assertEqual(stmt.where.right.op, "AND")

    def test_join_parsing(self):
        stmt = tinysql.parse(
            "SELECT e.name FROM employees e LEFT JOIN teams t ON e.team_id = t.id"
        )
        self.assertEqual(len(stmt.joins), 1)
        self.assertEqual(stmt.joins[0].kind, "left")
        self.assertEqual(stmt.joins[0].table, "teams")

    def test_order_limit_group(self):
        stmt = tinysql.parse(
            "SELECT city, COUNT(*) AS n FROM employees GROUP BY city "
            "HAVING COUNT(*) > 1 ORDER BY n DESC LIMIT 5"
        )
        self.assertEqual(len(stmt.group_by), 1)
        self.assertIsNotNone(stmt.having)
        self.assertEqual(stmt.limit, 5)
        self.assertTrue(stmt.order_by[0][1])

    def test_error_reports_position(self):
        with self.assertRaises(tinysql.ParseError) as ctx:
            tinysql.parse("SELECT FROM employees")
        self.assertGreater(ctx.exception.position, 0)
        self.assertIn("expected an expression", str(ctx.exception))

    def test_trailing_input_is_an_error(self):
        with self.assertRaises(tinysql.ParseError):
            tinysql.parse("SELECT * FROM employees garbage garbage")

    def test_unknown_function_rejected(self):
        with self.assertRaises(tinysql.ParseError):
            tinysql.parse("SELECT median(salary) FROM employees")


class SelectTests(unittest.TestCase):
    def test_select_all_rows(self):
        names, data = run("SELECT * FROM employees")
        self.assertIn("name", names)
        self.assertEqual(len(data), 5)

    def test_projection_and_alias(self):
        data = rows("SELECT name AS who, salary FROM employees LIMIT 2")
        self.assertEqual(list(data[0].keys()), ["who", "salary"])
        self.assertEqual(data[0]["who"], "Ada")

    def test_qualified_column(self):
        data = rows("SELECT e.name FROM employees e LIMIT 1")
        self.assertEqual(data[0]["name"], "Ada")

    def test_where_numeric_comparison(self):
        data = rows("SELECT name FROM employees WHERE salary > 100000")
        self.assertEqual(sorted(r["name"] for r in data), ["Ada", "Grace", "Margaret"])

    def test_where_string_equality(self):
        data = rows("SELECT name FROM employees WHERE city = 'Toronto'")
        self.assertEqual(sorted(r["name"] for r in data), ["Ada", "Linus"])

    def test_arithmetic_expression(self):
        data = rows("SELECT name, salary / 12 AS monthly FROM employees WHERE name = 'Ada'")
        self.assertAlmostEqual(data[0]["monthly"], 10000.0)

    def test_in_list(self):
        data = rows("SELECT name FROM employees WHERE city IN ('Calgary', 'Vancouver')")
        self.assertEqual(sorted(r["name"] for r in data), ["Grace", "Ken"])

    def test_not_in_list(self):
        data = rows("SELECT name FROM employees WHERE city NOT IN ('Toronto') AND city IS NOT NULL")
        self.assertEqual(sorted(r["name"] for r in data), ["Grace", "Ken"])

    def test_like_pattern(self):
        data = rows("SELECT name FROM employees WHERE name LIKE 'M%'")
        self.assertEqual([r["name"] for r in data], ["Margaret"])

    def test_between(self):
        data = rows("SELECT name FROM employees WHERE salary BETWEEN 98000 AND 135000")
        self.assertEqual(sorted(r["name"] for r in data), ["Ada", "Grace", "Linus"])

    def test_is_null(self):
        data = rows("SELECT name FROM employees WHERE salary IS NULL")
        self.assertEqual([r["name"] for r in data], ["Ken"])

    def test_order_by_two_keys(self):
        data = rows("SELECT city, name FROM employees WHERE city <> '' ORDER BY city ASC, name DESC")
        self.assertEqual([r["city"] for r in data], ["Calgary", "Toronto", "Toronto", "Vancouver"])
        self.assertEqual(data[1]["name"], "Linus")

    def test_order_by_desc_numeric(self):
        data = rows("SELECT name FROM employees WHERE salary IS NOT NULL ORDER BY salary DESC LIMIT 3")
        self.assertEqual([r["name"] for r in data], ["Margaret", "Grace", "Ada"])

    def test_limit_zero(self):
        self.assertEqual(rows("SELECT name FROM employees LIMIT 0"), [])


class JoinTests(unittest.TestCase):
    def test_inner_join(self):
        data = rows(
            "SELECT e.name, t.team FROM employees e JOIN teams t ON e.team_id = t.id"
        )
        self.assertEqual(len(data), 4)
        self.assertEqual(sorted(r["team"] for r in data), ["Infra", "Platform", "Platform", "Research"])

    def test_left_join_keeps_unmatched(self):
        data = rows(
            "SELECT e.name, t.team FROM employees e LEFT JOIN teams t ON e.team_id = t.id"
        )
        self.assertEqual(len(data), 5)
        missing = [r for r in data if r["team"] is None]
        self.assertEqual([r["name"] for r in missing], ["Ken"])

    def test_join_then_filter(self):
        data = rows(
            "SELECT e.name FROM employees e JOIN teams t ON e.team_id = t.id "
            "WHERE t.team = 'Platform' ORDER BY e.name"
        )
        self.assertEqual([r["name"] for r in data], ["Ada", "Grace"])


class AggregateTests(unittest.TestCase):
    def test_count_star(self):
        data = rows("SELECT COUNT(*) AS n FROM employees")
        self.assertEqual(data[0]["n"], 5)

    def test_count_skips_nulls(self):
        data = rows("SELECT COUNT(salary) AS n FROM employees")
        self.assertEqual(data[0]["n"], 4)

    def test_sum_avg_min_max(self):
        data = rows("SELECT SUM(salary) AS s, AVG(salary) AS a, MIN(salary) AS lo, MAX(salary) AS hi FROM employees")
        self.assertEqual(data[0]["s"], 503000)
        self.assertAlmostEqual(data[0]["a"], 125750.0)
        self.assertEqual(data[0]["lo"], 98000)
        self.assertEqual(data[0]["hi"], 150000)

    def test_count_distinct(self):
        data = rows("SELECT COUNT(DISTINCT city) AS n FROM employees")
        self.assertEqual(data[0]["n"], 3)  # Toronto, Vancouver, Calgary; empty cell is NULL

    def test_group_by_with_count(self):
        data = rows("SELECT city, COUNT(*) AS n FROM employees GROUP BY city ORDER BY n DESC, city")
        self.assertEqual(data[0]["city"], "Toronto")
        self.assertEqual(data[0]["n"], 2)

    def test_having_filters_groups(self):
        data = rows(
            "SELECT city, COUNT(*) AS n FROM employees GROUP BY city HAVING COUNT(*) > 1"
        )
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["city"], "Toronto")

    def test_group_by_join(self):
        data = rows(
            "SELECT t.team, COUNT(*) AS n FROM employees e JOIN teams t ON e.team_id = t.id "
            "GROUP BY t.team ORDER BY t.team"
        )
        self.assertEqual(
            [(r["team"], r["n"]) for r in data],
            [("Infra", 1), ("Platform", 2), ("Research", 1)],
        )

    def test_aggregate_over_empty_input(self):
        data = rows("SELECT COUNT(*) AS n FROM employees WHERE salary > 1000000")
        self.assertEqual(data[0]["n"], 0)


class ErrorTests(unittest.TestCase):
    def test_unknown_table(self):
        with self.assertRaises(tinysql.BindError):
            run("SELECT * FROM nope")

    def test_unknown_column(self):
        with self.assertRaises(tinysql.BindError):
            run("SELECT missing FROM employees")

    def test_division_by_zero(self):
        with self.assertRaises(tinysql.SQLError):
            run("SELECT salary / 0 FROM employees")


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, newline="")
        self.tmp.write("name,city\nAda,Toronto\nKen,Calgary\n")
        self.tmp.close()

    def tearDown(self):
        os.unlink(self.tmp.name)

    def test_load_csv_and_query(self):
        table = tinysql.load_csv(self.tmp.name)
        names, data = tinysql.query("SELECT name FROM people WHERE city = 'Calgary'", {"people": table})
        self.assertEqual(names, ["name"])
        self.assertEqual(data, [{"name": "Ken"}])

    def test_format_table_aligns_columns(self):
        text = tinysql.format_table(["a", "bb"], [{"a": "1", "bb": "2"}, {"a": "333", "bb": ""}])
        lines = text.splitlines()
        self.assertEqual(len(lines), 4)
        self.assertTrue(set(lines[1]) == {"-", " "})

    def test_main_reports_error_exit_code(self):
        self.assertEqual(tinysql.main(["--table", f"people={self.tmp.name}", "SELECT nope FROM people"]), 1)

    def test_main_prints_rows(self):
        buffer = io.StringIO()
        import contextlib

        with contextlib.redirect_stdout(buffer):
            code = tinysql.main(["--table", f"people={self.tmp.name}", "SELECT name FROM people ORDER BY name"])
        self.assertEqual(code, 0)
        self.assertIn("Ada", buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
