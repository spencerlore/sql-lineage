# Reads one SELECT statement into just enough of a tree to follow columns through it.
import re
from dataclasses import dataclass, field

TOKEN = re.compile(
    r"(?P<space>\s+|--[^\n]*|/\*.*?\*/)"
    r"|(?P<string>'(?:[^']|'')*')"
    r'|(?P<quoted>"(?:[^"]|"")+"|\[[^\]]+\]|`[^`]+`)'
    r"|(?P<number>\d+\.?\d*(?:[eE][+-]?\d+)?|\.\d+)"
    r"|(?P<word>[A-Za-z_\u0080-\U0010ffff][A-Za-z0-9_$\u0080-\U0010ffff]*)"
    r"|(?P<op><>|!=|>=|<=|\|\||::|[-+*/%=<>(),.;&|^~])", re.S)

# Words that end an expression or a table, so they are never taken for an alias or a column.
RESERVED = set("""SELECT FROM WHERE GROUP HAVING ORDER LIMIT OFFSET FETCH UNION INTERSECT EXCEPT ON USING JOIN INNER
    LEFT RIGHT FULL CROSS NATURAL OUTER AND OR NOT AS CASE WHEN THEN ELSE END IN IS BETWEEN LIKE ILIKE NULL DISTINCT
    ALL BY WITH WINDOW QUALIFY LATERAL VALUES PIVOT UNPIVOT TABLESAMPLE""".split())
UNSUPPORTED = {"INTERSECT", "EXCEPT", "FETCH", "NATURAL", "WINDOW", "QUALIFY", "LATERAL", "VALUES", "PIVOT", "UNPIVOT",
               "TABLESAMPLE", "RECURSIVE"}
CONSTANTS = {"NULL", "TRUE", "FALSE", "CURRENT_DATE", "CURRENT_TIME", "CURRENT_TIMESTAMP"}
AGGREGATES = set("""SUM COUNT COUNT_BIG AVG MIN MAX STRING_AGG GROUP_CONCAT LISTAGG ARRAY_AGG STDEV STDEVP STDDEV
    STDDEV_POP STDDEV_SAMP VAR VARP VARIANCE VAR_POP VAR_SAMP MEDIAN MODE ANY_VALUE BOOL_AND BOOL_OR
    APPROX_COUNT_DISTINCT PERCENTILE_CONT PERCENTILE_DISC""".split())
# Their first argument is a bare word like month, which would otherwise look like a column.
DATE_PART_FIRST = {"DATEADD", "DATEDIFF", "DATEDIFF_BIG", "DATEPART", "DATENAME", "DATETRUNC"}
OPERATORS = {"+", "-", "*", "/", "%", "=", "<", ">", "<>", "!=", ">=", "<=", "||", "&", "|", "^"}
FRAME = {"ROWS", "RANGE", "BETWEEN", "AND", "UNBOUNDED", "PRECEDING", "FOLLOWING", "CURRENT", "ROW"}

COPIED, DERIVED, AGGREGATED = 0, 1, 2


class SqlError(Exception):
    def __init__(self, message, at):
        super().__init__(f"line {at.line}, column {at.column}: {message}")
        self.message, self.line, self.column = message, at.line, at.column


@dataclass
class Token:
    kind: str
    text: str
    line: int
    column: int
    start: int

    @property
    def upper(self):
        return self.text.upper() if self.kind == "word" else ""


@dataclass
class Name:  # a column, with whatever was written in front of it
    parts: list
    at: Token


@dataclass
class Star:
    table: str | None
    at: Token


@dataclass
class Expr:  # what an expression does to the columns inside it: nothing (brackets), derives, aggregates
    kind: int
    parts: list


@dataclass
class Position:  # GROUP BY 2
    number: int
    at: Token


@dataclass
class Sub:
    query: "Query"
    how: str  # value, in or exists
    at: Token


@dataclass
class Source:
    table: str | None
    query: "Query | None"
    alias: str | None
    at: Token
    join: str = ""
    on: object = None
    using: list = field(default_factory=list)


@dataclass
class Select:
    items: list = field(default_factory=list)  # (expression, name)
    sources: list = field(default_factory=list)
    where: object = None
    group: list = field(default_factory=list)
    having: object = None


@dataclass
class Query:
    at: Token
    ctes: list = field(default_factory=list)  # (name token, column names, Query)
    branches: list = field(default_factory=list)  # Select, or a Query in brackets
    order: list = field(default_factory=list)
    limited: bool = False


def tokenize(sql):
    tokens, i, line, start = [], 0, 1, 0
    while i < len(sql):
        m = TOKEN.match(sql, i)
        here = Token("end", sql[i], line, i - start + 1, i)
        if not m or (m.lastgroup == "op" and sql.startswith("/*", i)):
            unclosed = {"'": "string", '"': "quoted name", "[": "quoted name", "`": "quoted name", "/": "comment"}.get(sql[i])
            raise SqlError(f"this {unclosed} is never closed" if unclosed else f"cannot read {sql[i]!r}", here)
        if m.lastgroup != "space":
            tokens.append(Token(m.lastgroup, m.group(), line, i - start + 1, i))
        newlines = m.group().count("\n")
        if newlines:
            line, start = line + newlines, i + m.group().rindex("\n") + 1
        i = m.end()
    tokens.append(Token("end", "", line, i - start + 1, i))
    return tokens


def unquote(token):
    if token.kind != "quoted":
        return token.text
    return token.text[1:-1].replace('""', '"') if token.text[0] == '"' else token.text[1:-1]


class Parser:
    def __init__(self, sql):
        self.tokens, self.i = tokenize(sql), 0

    @property
    def now(self):
        return self.tokens[self.i]

    def peek(self, n=1):
        return self.tokens[min(self.i + n, len(self.tokens) - 1)]

    def is_(self, *words):
        return self.now.upper in words or (self.now.kind == "op" and self.now.text in words)

    def take(self, *words):
        if self.is_(*words):
            self.i += 1
            return self.tokens[self.i - 1]
        return None

    def expect(self, word):
        return self.take(word) or self.fail(f"expected {word}")

    def fail(self, wanted):
        if self.now.upper in UNSUPPORTED:
            raise SqlError(f"{self.now.upper} is not supported", self.now)
        found = "the end" if self.now.kind == "end" else self.now.text
        raise SqlError(f"{wanted}, found {found}", self.now)

    def identifier(self, what):
        if self.now.kind == "quoted" or (self.now.kind == "word" and self.now.upper not in RESERVED):
            self.i += 1
            return self.tokens[self.i - 1]
        self.fail(f"expected {what}")

    def listed(self, read):
        out = [read()]
        while self.take(","):
            out.append(read())
        return out

    def bracketed(self, read):
        self.expect("(")
        out = read()
        self.expect(")")
        return out

    # ---------- queries ----------
    def statement(self):
        if not self.is_("SELECT", "WITH", "("):
            self.fail("expected SELECT or WITH")
        query = self.query()
        self.take(";")
        if self.now.kind != "end":
            self.fail("expected the end of the query")
        return query

    def query(self):
        q = Query(self.now)
        if self.take("WITH"):
            if self.is_("RECURSIVE") and self.peek().upper != "AS":
                self.fail("")
            q.ctes = self.listed(self.cte)
        q.branches.append(self.branch(q))
        while self.take("UNION"):
            self.take("ALL", "DISTINCT")
            q.branches.append(self.branch(q))
        if self.take("ORDER"):
            self.expect("BY")
            q.order = self.listed(lambda: self.sorted(self.key()))
        if self.take("LIMIT"):
            q.limited = True
            self.listed(self.expression)
        if self.take("OFFSET"):
            q.limited = True
            self.expression()
            self.take("ROW", "ROWS")
        return q

    def cte(self):
        name = self.identifier("a name for the CTE")
        columns = self.bracketed(self.names) if self.is_("(") else []
        self.expect("AS")
        return name, columns, self.bracketed(self.query)

    def names(self):
        return self.listed(lambda: unquote(self.identifier("a column name")))

    def branch(self, query):
        if self.is_("("):
            return self.bracketed(self.query)
        self.expect("SELECT")
        s = Select()
        if self.is_("TOP") and (self.peek().kind == "number" or self.peek().text == "("):
            self.i += 1
            self.operand()
            query.limited = True
        self.take("DISTINCT", "ALL")
        s.items = self.listed(self.item)
        if self.take("FROM"):
            s.sources.append(self.source())
            while join := self.join():
                s.sources.append(self.source(join))
        if self.take("WHERE"):
            s.where = self.expression()
        if self.take("GROUP"):
            self.expect("BY")
            s.group = self.listed(self.key)
        if self.take("HAVING"):
            s.having = self.expression()
        return s

    def item(self):
        first = self.i
        if at := self.take("*"):
            return Star(None, at), "*"
        n = 0  # t.* and s.t.*
        while self.peek(n).kind in ("word", "quoted") and self.peek(n + 1).text == ".":
            n += 2
        if n and self.peek(n).text == "*":
            at, parts = self.now, [unquote(self.peek(k)) for k in range(0, n, 2)]
            self.i += n + 1
            return Star(".".join(parts), at), "*"
        e = self.expression()
        last = self.i
        if self.take("AS"):
            return e, unquote(self.identifier("an alias"))
        if self.now.kind == "quoted" or (self.now.kind == "word" and self.now.upper not in RESERVED):
            return e, unquote(self.identifier("an alias"))
        return e, e.parts[-1] if isinstance(e, Name) else self.text(first, last)

    def text(self, first, last):
        out = ""
        for prev, t in zip([None, *self.tokens[first:last]], self.tokens[first:last]):
            out += (" " if prev and prev.start + len(prev.text) < t.start else "") + t.text
        return out

    def join(self):
        if self.take(","):
            return "cross"
        if self.take("JOIN"):
            return "inner"
        if word := self.take("INNER", "CROSS", "LEFT", "RIGHT", "FULL"):
            self.take("OUTER")
            self.expect("JOIN")
            return word.upper.lower()
        return None

    def source(self, join=""):
        at = self.now
        table = query = None
        if self.is_("("):
            if self.peek().upper not in ("SELECT", "WITH") and self.peek().text != "(":
                raise SqlError("brackets round a join are not supported", at)
            query = self.bracketed(self.query)
        else:
            parts = [unquote(self.identifier("a table"))]
            while self.take("."):
                parts.append(unquote(self.identifier("a table")))
            table = ".".join(parts)
            if self.is_("("):
                raise SqlError("a function in FROM is not supported", at)
        named = self.take("AS")
        alias = None
        if named or self.now.kind == "quoted" or (self.now.kind == "word" and self.now.upper not in RESERVED):
            alias = unquote(self.identifier("an alias"))
        s = Source(table, query, alias, at, join)
        if join and join != "cross":
            if self.take("USING"):
                s.using = self.bracketed(self.names)
            else:
                self.expect("ON")
                s.on = self.expression()
        return s

    # ---------- expressions ----------
    # Precedence does not change which columns an expression reads, so operators are read in a
    # flat row: a BETWEEN b AND c + 1 is simply derived from a, b and c.
    def expression(self):
        parts, row = [self.operand()], False
        while True:
            if self.take("IS"):
                self.take("NOT")
                if self.take("DISTINCT"):
                    self.expect("FROM")
                    parts.append(self.operand())
                elif not self.take("NULL", "TRUE", "FALSE"):
                    self.fail("expected NULL")
            elif self.take("::"):
                self.type_()
            elif self.is_("NOT", "IN", "BETWEEN", "LIKE", "ILIKE"):
                if self.take("NOT") and not self.is_("IN", "BETWEEN", "LIKE", "ILIKE"):
                    self.fail("expected IN, BETWEEN or LIKE")
                if at := self.take("IN"):
                    self.expect("(")
                    parts += [Sub(self.query(), "in", at)] if self.is_("SELECT", "WITH") else self.listed(self.expression)
                    self.expect(")")
                else:
                    self.i += 1
                    parts.append(self.operand())
            elif self.is_("AND", "OR", *OPERATORS):
                self.i += 1
                parts.append(self.operand())
            else:
                break
            row = True
        return Expr(DERIVED, parts) if row else parts[0]

    def operand(self):
        t = self.now
        if self.take("NOT", "-", "+", "~"):
            return Expr(DERIVED, [self.operand()])
        if t.kind in ("number", "string"):
            self.i += 1
            return Expr(DERIVED, [])
        if self.take("("):
            if self.is_("SELECT", "WITH"):
                inner = Sub(self.query(), "value", t)
            else:
                row = self.listed(self.expression)
                inner = row[0] if len(row) == 1 else Expr(DERIVED, row)
            self.expect(")")
            return inner
        if self.take("CASE"):
            return self.case()
        if t.upper == "EXISTS" and self.peek().text == "(":
            self.i += 1
            return Sub(self.bracketed(self.query), "exists", t)
        if t.upper in CONSTANTS and self.peek().text != ".":
            self.i += 1
            return Expr(DERIVED, [])
        if t.kind == "word" and t.upper not in RESERVED and self.peek().kind == "string":  # DATE '2026-03-01'
            self.i += 2
            return Expr(DERIVED, [])
        if t.upper in ("LEFT", "RIGHT") and self.peek().text == "(":
            self.i += 1
            return self.call(t.upper)
        parts = [unquote(self.identifier("an expression"))]
        while self.take("."):
            parts.append(unquote(self.identifier("a column")))
        return self.call(parts[-1].upper()) if self.is_("(") else Name(parts, t)

    def case(self):
        parts = [] if self.is_("WHEN") else [self.expression()]
        if not self.is_("WHEN"):
            self.fail("expected WHEN")
        while self.take("WHEN"):
            parts.append(self.expression())
            self.expect("THEN")
            parts.append(self.expression())
        if self.take("ELSE"):
            parts.append(self.expression())
        self.expect("END")
        return Expr(DERIVED, parts)

    def type_(self):
        self.identifier("a type")
        while self.now.kind == "word" and self.now.upper in ("PRECISION", "VARYING", "UNSIGNED"):
            self.i += 1
        if self.take("("):
            while not self.take(")"):
                if self.now.kind != "number" and not self.is_(",", "MAX"):
                    self.fail("expected a length")
                self.i += 1

    def call(self, name):
        self.expect("(")
        args, extra = [], []
        if name in ("CAST", "TRY_CAST"):
            args.append(self.expression())
            self.expect("AS")
            self.type_()
        elif name == "EXTRACT":
            self.identifier("a date part")
            self.expect("FROM")
            args.append(self.expression())
        elif not self.is_(")"):
            if name in ("CONVERT", "TRY_CONVERT"):
                self.type_()
                self.expect(",")
            elif name in DATE_PART_FIRST and self.now.kind == "word" and self.peek().text == ",":
                self.i += 2
            if not self.take("*"):
                self.take("DISTINCT", "ALL")
                args = self.listed(self.expression)
            extra += self.ordering()
        self.expect(")")
        if self.is_("WITHIN") and self.peek().upper == "GROUP":
            self.i += 2
            # string_agg is only sorted by this; a percentile is made of it
            (extra if args and not name.startswith("PERCENTILE") else args).extend(self.bracketed(self.ordering))
        if self.is_("FILTER") and self.peek().text == "(":
            self.i += 2
            self.expect("WHERE")
            args.append(self.expression())
            self.expect(")")
        # min(a, b) and max(a, b) pick between columns of one row in SQLite
        adds_up = name in AGGREGATES and not (name in ("MIN", "MAX") and len(args) > 1)
        if self.take("OVER"):
            if not self.is_("("):
                raise SqlError("named windows are not supported", self.now)
            extra += self.bracketed(self.window)
        body = Expr(AGGREGATED if adds_up else DERIVED, args)
        return Expr(DERIVED, [body, *extra]) if extra else body

    def ordering(self):
        if not self.take("ORDER"):
            return []
        self.expect("BY")
        return self.listed(lambda: self.sorted(self.expression()))

    def window(self):
        out = []
        if self.take("PARTITION"):
            self.expect("BY")
            out += self.listed(self.expression)
        out += self.ordering()
        while self.is_(*FRAME) or (self.now.kind == "number" and self.peek().upper in FRAME):
            self.i += 1
        return out

    def key(self):
        if self.now.kind == "number" and self.now.text.isdigit():
            self.i += 1
            return Position(int(self.tokens[self.i - 1].text), self.tokens[self.i - 1])
        return self.expression()

    def sorted(self, e):
        self.take("ASC", "DESC")
        if self.take("NULLS") and not self.take("FIRST", "LAST"):
            self.fail("expected FIRST or LAST")
        return e


def parse(sql):
    return Parser(sql).statement()
