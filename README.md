# tinysql

A small SQL engine written from scratch in Python: it tokenizes, parses, binds and
executes `SELECT` queries over CSV files. No third-party dependencies, no pandas,
no sqlite — the parser, planner and executor are all in `tinysql.py`.

I built it to understand what a query engine actually does between the string and
the rows: how a tokenizer turns SQL into a stream of tokens, how a recursive
descent parser encodes operator precedence, how a hash join and a hash aggregate
work, and how NULL semantics leak into every comparison.

## What it supports

```sql
SELECT e.name, t.team, COUNT(*) AS n
FROM employees e
LEFT JOIN teams t ON e.team_id = t.id
WHERE e.salary BETWEEN 90000 AND 140000
  AND e.city IN ('Toronto', 'Vancouver')
GROUP BY e.name, t.team
HAVING COUNT(*) >= 1
ORDER BY n DESC, e.name
LIMIT 10;
```

- Projections with expressions and aliases, `*` and `table.*`
- `INNER JOIN` and `LEFT JOIN` with an `ON` predicate
- `WHERE` with `AND` / `OR` / `NOT`, comparison operators, `IN`, `BETWEEN`,
  `LIKE` (`%` and `_`), `IS [NOT] NULL`
- Arithmetic (`+ - * / %`) with SQL precedence, unary minus, string `||`
- Aggregates `COUNT` (including `COUNT(*)` and `DISTINCT`), `SUM`, `AVG`, `MIN`, `MAX`
- `GROUP BY`, `HAVING`, multi-key `ORDER BY` (ASC/DESC), `LIMIT`

## Usage

```bash
python3 tinysql.py --table employees=employees.csv --table teams=teams.csv \
  "SELECT t.team, AVG(e.salary) AS avg_salary
     FROM employees e JOIN teams t ON e.team_id = t.id
    GROUP BY t.team ORDER BY avg_salary DESC"
```

```
team      avg_salary
--------  ----------
Platform  127500.0
Infra     98000.0
```

As a library:

```python
import tinysql

names, rows = tinysql.query(
    "SELECT city, COUNT(*) AS n FROM employees GROUP BY city ORDER BY n DESC",
    {"employees": tinysql.load_csv("employees.csv")},
)
```

## Design notes

- **Tokenizer** (`tokenize`): single pass, tracks byte positions so every parse
  error can point at the offending token. Handles `--` comments and `''` escapes.
- **Parser** (`Parser`): recursive descent, one method per precedence level
  (`or -> and -> not -> predicate -> additive -> multiplicative -> unary -> primary`).
  Predicates (`IN`, `BETWEEN`, `LIKE`, `IS NULL`) sit below `NOT` so
  `x NOT IN (...)` and `NOT x IS NULL` parse the way SQL says they should.
- **Execution** (`Executor`): row-at-a-time over in-memory dicts. Joins are
  nested-loop over the right side; aggregates are a hash map keyed by the
  `GROUP BY` tuple. Every row carries both bare (`name`) and qualified
  (`e.name`) keys, so binding stays simple and ambiguity is resolved by
  qualification.
- **NULL semantics**: an empty CSV cell is `NULL`. Comparisons against `NULL`
  are false, `COUNT(col)` skips nulls, `COUNT(*)` counts rows, `AVG`/`SUM`
  ignore nulls, and `IS NULL` is the only way to test for one.
- **Errors**: `ParseError` carries the position and a `near` snippet,
  `BindError` covers unknown tables/columns, and both derive from `SQLError`.

## Tests

```bash
python3 -m pytest -q test_tinysql.py
# 44 passed
```

The suite covers the tokenizer (comments, escapes, unterminated literals), the
parser (precedence, aliases, joins, error positions), projections and predicates,
inner/left joins, aggregates with and without grouping, `HAVING`, multi-key
sorting, NULL handling, error paths, and the CSV/CLI layer end to end.

## Limitations

Deliberately out of scope: subqueries, `UNION`, `UPDATE`/`INSERT`, `CASE`,
window functions, indexes, and any optimisation beyond hash aggregation. Joins
are nested-loop, so they are O(n*m) — fine for the CSV-sized inputs this is meant
for. `DISTINCT` in the select list is parsed but ignored; `COUNT(DISTINCT ...)`
is supported.
