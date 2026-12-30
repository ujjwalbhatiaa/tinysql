"""tinysql - a small SQL engine over CSV files, written from scratch.

Pipeline: tokenize -> parse -> bind (resolve column refs) -> plan -> execute.
Supported: SELECT with expressions, INNER/LEFT JOIN ... ON, WHERE, GROUP BY,
HAVING, ORDER BY (multi-key), LIMIT, aggregates (COUNT/SUM/AVG/MIN/MAX),
IN, BETWEEN, LIKE, IS [NOT] NULL, arithmetic, and string/number literals.

No third-party dependencies.
"""

from __future__ import annotations

import csv
import re
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple


class SQLError(Exception):
    """Base class for every error this module raises."""


class ParseError(SQLError):
    def __init__(self, message: str, position: int, sql: str):
        self.position = position
        self.sql = sql
        near = sql[max(0, position - 12): position + 12].replace("\n", " ")
        super().__init__(f"{message} at position {position} (near {near!r})")


class BindError(SQLError):
    """Raised when a query names a table or column that does not exist."""


# --------------------------------------------------------------------------
# Tokenizer
# --------------------------------------------------------------------------

KEYWORDS = {
    "SELECT", "FROM", "WHERE", "GROUP", "BY", "HAVING", "ORDER", "LIMIT",
    "JOIN", "INNER", "LEFT", "OUTER", "ON", "AS", "AND", "OR", "NOT", "IN",
    "BETWEEN", "LIKE", "IS", "NULL", "ASC", "DESC", "COUNT", "SUM", "AVG",
    "MIN", "MAX", "DISTINCT", "TRUE", "FALSE",
}

TWO_CHAR_OPS = {"<=", ">=", "<>", "!=", "||"}
ONE_CHAR_OPS = set("+-*/%=<>(),;.")


@dataclass(frozen=True)
class Token:
    kind: str          # 'ident', 'number', 'string', 'op', 'keyword', 'eof'
    value: str
    position: int

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Token({self.kind}, {self.value!r})"


_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")


def tokenize(sql: str) -> List[Token]:
    tokens: List[Token] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in " \t\r\n":
            i += 1
            continue
        if ch == "-" and sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j == -1 else j + 1
            continue
        if ch == "'":
            j = i + 1
            buf = []
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        buf.append("'")
                        j += 2
                        continue
                    break
                buf.append(sql[j])
                j += 1
            if j >= n:
                raise ParseError("unterminated string literal", i, sql)
            tokens.append(Token("string", "".join(buf), i))
            i = j + 1
            continue
        m = _NUMBER_RE.match(sql, i)
        if m:
            tokens.append(Token("number", m.group(0), i))
            i = m.end()
            continue
        m = _IDENT_RE.match(sql, i)
        if m:
            word = m.group(0)
            kind = "keyword" if word.upper() in KEYWORDS else "ident"
            tokens.append(Token(kind, word, i))
            i = m.end()
            continue
        two = sql[i: i + 2]
        if two in TWO_CHAR_OPS:
            tokens.append(Token("op", two, i))
            i += 2
            continue
        if ch in ONE_CHAR_OPS:
            tokens.append(Token("op", ch, i))
            i += 1
            continue
        raise ParseError(f"unexpected character {ch!r}", i, sql)
    tokens.append(Token("eof", "", n))
    return tokens


# --------------------------------------------------------------------------
# AST
# --------------------------------------------------------------------------

@dataclass
class Literal:
    value: Any


@dataclass
class Column:
    name: str
    table: Optional[str] = None


@dataclass
class Star:
    table: Optional[str] = None


@dataclass
class Unary:
    op: str
    operand: Any


@dataclass
class Binary:
    op: str
    left: Any
    right: Any


@dataclass
class Func:
    name: str
    arg: Any                     # None for COUNT(*)
    distinct: bool = False


@dataclass
class Between:
    expr: Any
    low: Any
    high: Any
    negated: bool = False


@dataclass
class InList:
    expr: Any
    items: List[Any]
    negated: bool = False


@dataclass
class Like:
    expr: Any
    pattern: Any
    negated: bool = False


@dataclass
class IsNull:
    expr: Any
    negated: bool = False


@dataclass
class SelectItem:
    expr: Any
    alias: Optional[str] = None


@dataclass
class Join:
    table: str
    alias: Optional[str]
    kind: str                    # 'inner' | 'left'
    on: Any


@dataclass
class Select:
    items: List[SelectItem]
    table: Optional[str] = None
    alias: Optional[str] = None
    joins: List[Join] = field(default_factory=list)
    where: Any = None
    group_by: List[Any] = field(default_factory=list)
    having: Any = None
    order_by: List[Tuple[Any, bool]] = field(default_factory=list)  # (expr, descending)
    limit: Optional[int] = None


AGGREGATES = {"COUNT", "SUM", "AVG", "MIN", "MAX"}


class Parser:
    def __init__(self, sql: str):
        self.sql = sql
        self.tokens = tokenize(sql)
        self.i = 0

    # -- helpers -----------------------------------------------------------
    @property
    def cur(self) -> Token:
        return self.tokens[self.i]

    def peek(self, offset: int = 1) -> Token:
        return self.tokens[min(self.i + offset, len(self.tokens) - 1)]

    def advance(self) -> Token:
        tok = self.tokens[self.i]
        self.i += 1
        return tok

    def at_keyword(self, *words: str) -> bool:
        return self.cur.kind == "keyword" and self.cur.value.upper() in words

    def at_op(self, *ops: str) -> bool:
        return self.cur.kind == "op" and self.cur.value in ops

    def expect_keyword(self, word: str) -> Token:
        if not self.at_keyword(word):
            raise ParseError(f"expected {word}", self.cur.position, self.sql)
        return self.advance()

    def expect_op(self, op: str) -> Token:
        if not self.at_op(op):
            raise ParseError(f"expected {op!r}", self.cur.position, self.sql)
        return self.advance()

    def accept_keyword(self, *words: str) -> bool:
        if self.at_keyword(*words):
            self.advance()
            return True
        return False

    def accept_op(self, *ops: str) -> bool:
        if self.at_op(*ops):
            self.advance()
            return True
        return False

    def identifier(self, what: str = "identifier") -> str:
        if self.cur.kind != "ident":
            raise ParseError(f"expected {what}", self.cur.position, self.sql)
        return self.advance().value

    # -- grammar -----------------------------------------------------------
    def parse(self) -> Select:
        stmt = self.parse_select()
        self.accept_op(";")
        if self.cur.kind != "eof":
            raise ParseError("trailing input after query", self.cur.position, self.sql)
        return stmt

    def parse_select(self) -> Select:
        self.expect_keyword("SELECT")
        self.accept_keyword("DISTINCT")  # accepted, documented as unsupported
        items = [self.parse_select_item()]
        while self.accept_op(","):
            items.append(self.parse_select_item())
        stmt = Select(items=items)
        if self.accept_keyword("FROM"):
            stmt.table = self.identifier("table name")
            if self.accept_keyword("AS"):
                stmt.alias = self.identifier("table alias")
            elif self.cur.kind == "ident":
                stmt.alias = self.advance().value
            while self.at_keyword("JOIN", "INNER", "LEFT"):
                stmt.joins.append(self.parse_join())
        if self.accept_keyword("WHERE"):
            stmt.where = self.parse_expr()
        if self.accept_keyword("GROUP"):
            self.expect_keyword("BY")
            stmt.group_by = [self.parse_expr()]
            while self.accept_op(","):
                stmt.group_by.append(self.parse_expr())
        if self.accept_keyword("HAVING"):
            stmt.having = self.parse_expr()
        if self.accept_keyword("ORDER"):
            self.expect_keyword("BY")
            stmt.order_by.append(self.parse_order_key())
            while self.accept_op(","):
                stmt.order_by.append(self.parse_order_key())
        if self.accept_keyword("LIMIT"):
            if self.cur.kind != "number":
                raise ParseError("LIMIT needs a number", self.cur.position, self.sql)
            stmt.limit = int(self.advance().value)
        return stmt

    def parse_order_key(self) -> Tuple[Any, bool]:
        expr = self.parse_expr()
        descending = False
        if self.accept_keyword("DESC"):
            descending = True
        else:
            self.accept_keyword("ASC")
        return expr, descending

    def parse_select_item(self) -> SelectItem:
        if self.at_op("*"):
            self.advance()
            return SelectItem(Star())
        if self.cur.kind == "ident" and self.peek().kind == "op" and self.peek().value == "." and self.peek(2).kind == "op" and self.peek(2).value == "*":
            table = self.advance().value
            self.advance()
            self.advance()
            return SelectItem(Star(table))
        expr = self.parse_expr()
        alias = None
        if self.accept_keyword("AS"):
            alias = self.identifier("column alias")
        elif self.cur.kind == "ident":
            alias = self.advance().value
        return SelectItem(expr, alias)

    def parse_join(self) -> Join:
        kind = "inner"
        if self.accept_keyword("LEFT"):
            self.accept_keyword("OUTER")
            kind = "left"
        else:
            self.accept_keyword("INNER")
        self.expect_keyword("JOIN")
        table = self.identifier("table name")
        alias = None
        if self.accept_keyword("AS"):
            alias = self.identifier("table alias")
        elif self.cur.kind == "ident":
            alias = self.advance().value
        self.expect_keyword("ON")
        on = self.parse_expr()
        return Join(table=table, alias=alias, kind=kind, on=on)

    # -- expression precedence (low to high) -------------------------------
    def parse_expr(self):
        return self.parse_or()

    def parse_or(self):
        node = self.parse_and()
        while self.accept_keyword("OR"):
            node = Binary("OR", node, self.parse_and())
        return node

    def parse_and(self):
        node = self.parse_not()
        while self.accept_keyword("AND"):
            node = Binary("AND", node, self.parse_not())
        return node

    def parse_not(self):
        if self.accept_keyword("NOT"):
            return Unary("NOT", self.parse_not())
        return self.parse_predicate()

    def parse_predicate(self):
        node = self.parse_additive()
        while True:
            if self.at_op("=", "<>", "!=", "<", "<=", ">", ">="):
                op = self.advance().value
                node = Binary(op, node, self.parse_additive())
                continue
            if self.at_keyword("IS"):
                self.advance()
                negated = self.accept_keyword("NOT")
                self.expect_keyword("NULL")
                node = IsNull(node, negated)
                continue
            if self.at_keyword("BETWEEN"):
                self.advance()
                low = self.parse_additive()
                self.expect_keyword("AND")
                high = self.parse_additive()
                node = Between(node, low, high)
                continue
            if self.at_keyword("IN"):
                self.advance()
                self.expect_op("(")
                items = [self.parse_expr()]
                while self.accept_op(","):
                    items.append(self.parse_expr())
                self.expect_op(")")
                node = InList(node, items)
                continue
            if self.at_keyword("LIKE"):
                self.advance()
                node = Like(node, self.parse_additive())
                continue
            break
        # NOT BETWEEN / NOT IN / NOT LIKE
        if self.at_keyword("NOT"):
            nxt = self.peek()
            if nxt.kind == "keyword" and nxt.value.upper() in {"BETWEEN", "IN", "LIKE"}:
                self.advance()
                keyword = self.advance().value.upper()
                if keyword == "BETWEEN":
                    low = self.parse_additive()
                    self.expect_keyword("AND")
                    high = self.parse_additive()
                    return Between(node, low, high, negated=True)
                if keyword == "IN":
                    self.expect_op("(")
                    items = [self.parse_expr()]
                    while self.accept_op(","):
                        items.append(self.parse_expr())
                    self.expect_op(")")
                    return InList(node, items, negated=True)
                return Like(node, self.parse_additive(), negated=True)
        return node

    def parse_additive(self):
        node = self.parse_multiplicative()
        while self.at_op("+", "-"):
            op = self.advance().value
            node = Binary(op, node, self.parse_multiplicative())
        return node

    def parse_multiplicative(self):
        node = self.parse_unary()
        while self.at_op("*", "/", "%"):
            op = self.advance().value
            node = Binary(op, node, self.parse_unary())
        return node

    def parse_unary(self):
        if self.at_op("-"):
            self.advance()
            return Unary("-", self.parse_unary())
        if self.at_op("+"):
            self.advance()
            return self.parse_unary()
        return self.parse_primary()

    def parse_primary(self):
        tok = self.cur
        if tok.kind == "number":
            self.advance()
            text = tok.value
            return Literal(float(text) if "." in text else int(text))
        if tok.kind == "string":
            self.advance()
            return Literal(tok.value)
        if tok.kind == "keyword" and tok.value.upper() in {"TRUE", "FALSE"}:
            self.advance()
            return Literal(tok.value.upper() == "TRUE")
        if tok.kind == "keyword" and tok.value.upper() == "NULL":
            self.advance()
            return Literal(None)
        if tok.kind == "keyword" and tok.value.upper() in AGGREGATES:
            return self.parse_function()
        if tok.kind == "ident":
            name = self.advance().value
            if self.at_op("("):
                # unknown function name
                raise ParseError(f"unknown function {name.upper()}", tok.position, self.sql)
            if self.at_op("."):
                self.advance()
                column = self.identifier("column name")
                return Column(column, table=name)
            return Column(name)
        if self.at_op("("):
            self.advance()
            node = self.parse_expr()
            self.expect_op(")")
            return node
        raise ParseError("expected an expression", tok.position, self.sql)

    def parse_function(self):
        name = self.advance().value.upper()
        self.expect_op("(")
        distinct = self.accept_keyword("DISTINCT")
        if self.at_op("*"):
            self.advance()
            self.expect_op(")")
            if name != "COUNT":
                raise ParseError(f"{name}(*) is not supported", self.cur.position, self.sql)
            return Func(name, None, distinct)
        arg = self.parse_expr()
        self.expect_op(")")
        return Func(name, arg, distinct)


def parse(sql: str) -> Select:
    return Parser(sql).parse()


# --------------------------------------------------------------------------
# Execution
# --------------------------------------------------------------------------

Table = List[Dict[str, Any]]


def _to_number(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if value is None:
        return None
    text = str(value).strip()
    if text == "":
        return None
    try:
        return int(text)
    except ValueError:
        try:
            return float(text)
        except ValueError:
            return None


def _truthy(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return bool(value)


def _like_to_regex(pattern: str) -> "re.Pattern[str]":
    out = ["^"]
    for ch in pattern:
        if ch == "%":
            out.append(".*")
        elif ch == "_":
            out.append(".")
        else:
            out.append(re.escape(ch))
    out.append("$")
    return re.compile("".join(out), re.DOTALL)


class Executor:
    """Evaluates a parsed Select against in-memory tables."""

    def __init__(self, tables: Dict[str, Table]):
        self.tables = {k.lower(): v for k, v in tables.items()}
        self._star_cache: Dict[str, List[str]] = {}

    # -- column access -----------------------------------------------------
    def _columns(self, table: str) -> List[str]:
        key = table.lower()
        if key not in self._star_cache:
            rows = self.tables[key]
            if rows:
                cols = list(rows[0].keys())
            else:
                cols = self._declared.get(key, []) if hasattr(self, "_declared") else []
            self._star_cache[key] = cols
        return self._star_cache[key]

    def _qualify(self, row: Dict[str, Any], table: str) -> Dict[str, Any]:
        return {f"{table}.{k}": v for k, v in row.items()}

    def _lookup(self, row: Dict[str, Any], column: Column) -> Any:
        if column.table:
            key = f"{column.table}.{column.name}"
            if key in row:
                return row[key]
            raise BindError(f"unknown column {column.table}.{column.name}")
        if column.name in row:
            return row[column.name]
        raise BindError(f"unknown column {column.name}")

    # -- expression evaluation --------------------------------------------
    def eval(self, node: Any, row: Dict[str, Any]) -> Any:
        if isinstance(node, Literal):
            return node.value
        if isinstance(node, Column):
            return self._lookup(row, node)
        if isinstance(node, Unary):
            value = self.eval(node.operand, row)
            if node.op == "NOT":
                return not _truthy(value)
            if node.op == "-":
                num = _to_number(value)
                return None if num is None else -num
            raise BindError(f"unknown unary operator {node.op}")
        if isinstance(node, Binary):
            return self._eval_binary(node, row)
        if isinstance(node, Between):
            value = _to_number(self.eval(node.expr, row))
            low = _to_number(self.eval(node.low, row))
            high = _to_number(self.eval(node.high, row))
            if value is None or low is None or high is None:
                result = False
            else:
                result = low <= value <= high
            return (not result) if node.negated else result
        if isinstance(node, InList):
            value = self.eval(node.expr, row)
            values = [self.eval(item, row) for item in node.items]
            result = any(_equal(value, v) for v in values)
            return (not result) if node.negated else result
        if isinstance(node, Like):
            value = self.eval(node.expr, row)
            pattern = self.eval(node.pattern, row)
            if value is None or pattern is None:
                result = False
            else:
                result = bool(_like_to_regex(str(pattern)).match(str(value)))
            return (not result) if node.negated else result
        if isinstance(node, IsNull):
            result = self.eval(node.expr, row) is None
            return (not result) if node.negated else result
        if isinstance(node, Func):
            raise BindError(f"aggregate {node.name} used outside a grouped query")
        raise BindError(f"cannot evaluate {node!r}")

    def _eval_binary(self, node: Binary, row: Dict[str, Any]) -> Any:
        op = node.op
        if op == "AND":
            return _truthy(self.eval(node.left, row)) and _truthy(self.eval(node.right, row))
        if op == "OR":
            return _truthy(self.eval(node.left, row)) or _truthy(self.eval(node.right, row))
        left = self.eval(node.left, row)
        right = self.eval(node.right, row)
        if op in {"=", "<>", "!="}:
            if left is None or right is None:
                return False
            same = _equal(left, right)
            return same if op == "=" else not same
        if op in {"<", "<=", ">", ">="}:
            a, b = _to_number(left), _to_number(right)
            if a is None or b is None:
                if isinstance(left, str) and isinstance(right, str):
                    a, b = left, right
                else:
                    return False
            if op == "<":
                return a < b
            if op == "<=":
                return a <= b
            if op == ">":
                return a > b
            return a >= b
        a, b = _to_number(left), _to_number(right)
        if a is None or b is None:
            return None
        if op == "+":
            return a + b
        if op == "-":
            return a - b
        if op == "*":
            return a * b
        if op == "/":
            if b == 0:
                raise SQLError("division by zero")
            return a / b
        if op == "%":
            if b == 0:
                raise SQLError("division by zero")
            return a % b
        if op == "||":
            return f"{left}{right}"
        raise BindError(f"unknown operator {op}")

    # -- query planning ----------------------------------------------------
    def run(self, stmt: Select) -> Tuple[List[str], Table]:
        if stmt.table is None:
            rows: Table = [{}]
            sources = {}
        else:
            rows, sources = self._scan(stmt)
        rows = self._join(rows, stmt, sources)
        if stmt.where is not None:
            rows = [r for r in rows if _truthy(self.eval(stmt.where, r))]
        if stmt.group_by or _contains_aggregate(stmt):
            return self._aggregate(stmt, rows)
        return self._project(stmt, rows)

    def _scan(self, stmt: Select) -> Tuple[Table, Dict[str, str]]:
        table = stmt.table.lower()
        if table not in self.tables:
            raise BindError(f"unknown table {stmt.table}")
        alias = (stmt.alias or stmt.table).lower()
        rows = []
        for row in self.tables[table]:
            merged = {k: (None if v == "" else v) for k, v in row.items()}
            merged.update(self._qualify(row, alias))
            rows.append(merged)
        return rows, {alias: table}

    def _join(self, rows: Table, stmt: Select, sources: Dict[str, str]) -> Table:
        for join in stmt.joins:
            table = join.table.lower()
            if table not in self.tables:
                raise BindError(f"unknown table {join.table}")
            alias = (join.alias or join.table).lower()
            sources[alias] = table
            right_rows = [
                {**r, **self._qualify(r, alias)}
                for r in ({k: (None if v == "" else v) for k, v in row.items()} for row in self.tables[table])
            ]
            out: Table = []
            for left in rows:
                matched = False
                for right in right_rows:
                    combined = {**left, **right}
                    if _truthy(self.eval(join.on, combined)):
                        out.append(combined)
                        matched = True
                if not matched and join.kind == "left":
                    nulls = {k: None for k in right_rows[0]} if right_rows else {}
                    for col in self._columns(table):
                        nulls[f"{alias}.{col}"] = None
                    out.append({**left, **nulls})
            rows = out
        return rows

    def _project(self, stmt: Select, rows: Table) -> Tuple[List[str], Table]:
        names: List[str] = []
        exprs: List[Any] = []
        for item in stmt.items:
            if isinstance(item.expr, Star):
                if item.expr.table:
                    table = item.expr.table.lower()
                    for col in self._columns(table):
                        names.append(col)
                        exprs.append(Column(col, table=table))
                else:
                    for row in rows[:1]:
                        for col in row:
                            if "." in col:
                                continue
                            names.append(col)
                            exprs.append(Column(col))
                    if not rows:
                        for table in self.tables:
                            for col in self._columns(table):
                                names.append(col)
                                exprs.append(Column(col))
                continue
            names.append(item.alias or _default_name(item.expr))
            exprs.append(item.expr)
        pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = [
            ({name: self.eval(expr, row) for name, expr in zip(names, exprs)}, row)
            for row in rows
        ]
        for expr, descending in reversed(stmt.order_by):
            def key(pair: Tuple[Dict[str, Any], Dict[str, Any]], expr=expr):
                record, source = pair
                if isinstance(expr, Column) and expr.name in record:
                    value = record[expr.name]
                else:
                    value = self.eval(expr, source)
                return _sort_key(value)

            pairs.sort(key=key, reverse=descending)
        out = [record for record, _ in pairs]
        if stmt.limit is not None:
            out = out[: stmt.limit]
        return names, out

    def _aggregate(self, stmt: Select, rows: Table) -> Tuple[List[str], Table]:
        group_keys: List[Tuple[Any, ...]] = []
        groups: Dict[Tuple[Any, ...], Table] = {}
        for row in rows:
            key = tuple(self.eval(expr, row) for expr in stmt.group_by)
            groups.setdefault(key, []).append(row)
        if not stmt.group_by and not groups:
            groups[()] = []
        names: List[str] = []
        for item in stmt.items:
            if isinstance(item.expr, Star):
                raise BindError("SELECT * cannot be combined with GROUP BY or aggregates")
            names.append(item.alias or _default_name(item.expr))
        out: Table = []
        for key, bucket in groups.items():
            if stmt.having is not None and not _truthy(self._eval_group(stmt.having, bucket, key, stmt)):
                continue
            record = {}
            for name, item in zip(names, stmt.items):
                record[name] = self._eval_group(item.expr, bucket, key, stmt)
            out.append(record)
        if stmt.order_by:
            out = self._sort(stmt, out)
        if stmt.limit is not None:
            out = out[: stmt.limit]
        return names, out

    def _eval_group(self, node: Any, bucket: Table, key: Tuple[Any, ...], stmt: Select) -> Any:
        if isinstance(node, Func):
            return self._eval_aggregate(node, bucket)
        if isinstance(node, (Literal,)):
            return node.value
        if isinstance(node, Column):
            if stmt.group_by:
                for idx, group_expr in enumerate(stmt.group_by):
                    if isinstance(group_expr, Column) and group_expr.name.lower() == node.name.lower():
                        return key[idx]
            if bucket:
                return self._lookup(bucket[0], node)
            return None
        if isinstance(node, Unary):
            value = self._eval_group(node.operand, bucket, key, stmt)
            return (not _truthy(value)) if node.op == "NOT" else -_to_number(value)
        if isinstance(node, Binary):
            if node.op == "AND":
                return _truthy(self._eval_group(node.left, bucket, key, stmt)) and _truthy(self._eval_group(node.right, bucket, key, stmt))
            if node.op == "OR":
                return _truthy(self._eval_group(node.left, bucket, key, stmt)) or _truthy(self._eval_group(node.right, bucket, key, stmt))
            left = self._eval_group(node.left, bucket, key, stmt)
            right = self._eval_group(node.right, bucket, key, stmt)
            return self._eval_binary(Binary(node.op, Literal(left), Literal(right)), {})
        if isinstance(node, (Between, InList, Like, IsNull)):
            return self.eval(_substitute(node, self._group_row(bucket, key, stmt)), {})
        raise BindError("unsupported expression in grouped query")

    def _group_row(self, bucket: Table, key: Tuple[Any, ...], stmt: Select) -> Dict[str, Any]:
        row = dict(bucket[0]) if bucket else {}
        for idx, group_expr in enumerate(stmt.group_by):
            if isinstance(group_expr, Column):
                row[group_expr.name] = key[idx]
        return row

    def _eval_aggregate(self, node: Func, bucket: Table) -> Any:
        if node.name == "COUNT" and node.arg is None:
            return len(bucket)
        values = []
        for row in bucket:
            value = self.eval(node.arg, row)
            if value is not None:
                values.append(value)
        if node.distinct:
            seen, unique = set(), []
            for v in values:
                marker = (type(v).__name__, v)
                if marker not in seen:
                    seen.add(marker)
                    unique.append(v)
            values = unique
        if node.name == "COUNT":
            return len(values)
        numbers = [v for v in (_to_number(x) for x in values) if v is not None]
        if not numbers:
            return None
        if node.name == "SUM":
            return sum(numbers)
        if node.name == "AVG":
            return sum(numbers) / len(numbers)
        if node.name == "MIN":
            return min(numbers)
        if node.name == "MAX":
            return max(numbers)
        raise BindError(f"unknown aggregate {node.name}")

    def _sort(self, stmt: Select, rows: Table) -> Table:
        keys = []
        for expr, descending in stmt.order_by:
            if isinstance(expr, Column):
                keys.append((expr.name, descending))
            else:
                keys.append((_default_name(expr), descending))
        out = list(rows)
        for name, descending in reversed(keys):
            out.sort(key=lambda r: (r.get(name) is None, r.get(name)), reverse=descending)
        return out


def _substitute(node: Any, row: Dict[str, Any]) -> Any:
    if isinstance(node, Column):
        return Literal(row.get(node.name))
    return node


def _equal(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return False
    if isinstance(left, str) and isinstance(right, str):
        return left == right
    a, b = _to_number(left), _to_number(right)
    if a is None or b is None:
        return str(left) == str(right)
    return a == b


def _sort_key(value: Any) -> Tuple[int, Any]:
    if value is None:
        return (2, "")
    number = _to_number(value)
    if number is not None:
        return (0, number)
    return (1, str(value))


def _default_name(expr: Any) -> str:
    if isinstance(expr, Column):
        return expr.name
    if isinstance(expr, Func):
        inner = "*" if expr.arg is None else _default_name(expr.arg)
        return f"{expr.name.lower()}({inner})"
    if isinstance(expr, Literal):
        return str(expr.value)
    if isinstance(expr, Binary):
        return f"{_default_name(expr.left)}{expr.op}{_default_name(expr.right)}"
    return "expr"


def _contains_aggregate(stmt: Select) -> bool:
    def walk(node: Any) -> bool:
        if isinstance(node, Func):
            return True
        if isinstance(node, Binary):
            return walk(node.left) or walk(node.right)
        if isinstance(node, Unary):
            return walk(node.operand)
        return False

    for item in stmt.items:
        if walk(item.expr):
            return True
    return False


# --------------------------------------------------------------------------
# CSV loading and CLI
# --------------------------------------------------------------------------

def load_csv(path: str) -> Table:
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        return [dict(row) for row in reader]


def query(sql: str, tables: Dict[str, Table]) -> Tuple[List[str], Table]:
    """Parse and run one statement. Returns (column names, rows)."""
    stmt = parse(sql)
    return Executor(tables).run(stmt)


def format_table(names: Sequence[str], rows: Iterable[Dict[str, Any]]) -> str:
    materialized = list(rows)
    widths = [len(name) for name in names]
    cells: List[List[str]] = []
    for row in materialized:
        line = []
        for idx, name in enumerate(names):
            value = row.get(name)
            text = "" if value is None else str(value)
            line.append(text)
            widths[idx] = max(widths[idx], len(text))
        cells.append(line)
    header = "  ".join(name.ljust(widths[i]) for i, name in enumerate(names))
    rule = "  ".join("-" * widths[i] for i in range(len(names)))
    body = ["  ".join(cell.ljust(widths[i]) for i, cell in enumerate(line)) for line in cells]
    return "\n".join([header, rule] + body)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    tables: Dict[str, Table] = {}
    sql_parts: List[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in {"--table", "-t"}:
            i += 1
            if i >= len(args) or "=" not in args[i]:
                print("--table expects name=path.csv", file=sys.stderr)
                return 2
            name, path = args[i].split("=", 1)
            tables[name] = load_csv(path)
        elif arg in {"--help", "-h"}:
            print("usage: tinysql.py --table name=file.csv 'SELECT ...'")
            return 0
        else:
            sql_parts.append(arg)
        i += 1
    if not sql_parts:
        print("usage: tinysql.py --table name=file.csv 'SELECT ...'", file=sys.stderr)
        return 2
    try:
        names, rows = query(" ".join(sql_parts), tables)
    except SQLError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(format_table(names, rows))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
