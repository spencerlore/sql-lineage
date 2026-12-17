# Turns a parsed query into a graph of relations (tables, CTEs, subqueries, the output), where
# each column knows the columns it was made from, then walks it back to the tables.
from dataclasses import dataclass, field

from .parser import AGGREGATED, COPIED, DERIVED, Expr, Name, Position, Query, SqlError, Star, Sub, parse, unquote

KINDS = ("copied", "derived", "aggregated")


@dataclass(eq=False)
class Node:
    name: str
    kind: str  # table, cte, subquery or output
    columns: list = field(default_factory=list)
    known: bool = True  # False for a table the schema does not describe
    uses: list = field(default_factory=list)  # every relation this one reads
    filters: list = field(default_factory=list)  # (clause, inputs, doubts)


@dataclass(eq=False)
class Column:
    node: Node
    name: str
    inputs: dict = field(default_factory=dict)  # Column -> the strongest thing done to it
    doubts: list = field(default_factory=list)
    star: list | None = None  # a * that could not be expanded: the (alias, Node) pairs it covers
    implied: bool = False  # not written in the query, but asked for through such a *


@dataclass(frozen=True)
class Doubt:
    column: str
    reason: str  # ambiguous or star
    could_be: tuple = ()

    def __str__(self):
        if len(self.could_be) > 1 and len(set(self.could_be)) == 1:
            return f"{self.column} could be any of {len(self.could_be)} columns called {self.could_be[0]}"
        if self.reason == "ambiguous":
            return f"{self.column} could be {' or '.join(self.could_be)}"
        if self.could_be:
            return f"{self.column} cannot be expanded without the columns of {', '.join(self.could_be)}"
        if self.column == "*":
            return "* in a UNION cannot be matched up without the columns of every part"
        return f"{self.column} comes through a * in a UNION, where columns go by position"


def add(into, inputs, kind=COPIED):
    for column, k in inputs.items():
        into[column] = max(into.get(column, COPIED), k, kind)


def same(a, b):
    return a.lower() == b.lower()


def written(node, name):
    return [c for c in node.columns if c.star is None and not c.implied and same(c.name, name)]


def behind_stars(node):
    return list(dict.fromkeys(e for c in node.columns if c.star for e in c.star))


def has(node, name):
    """True, False, or None when there is no telling without a schema."""
    if not node.known:
        return None
    if written(node, name):
        return True
    answers = [has(n, name) for _, n in behind_stars(node)]
    answers += [None for c in node.columns if c.star == []]
    return True if True in answers else None if None in answers else False


def get(node, name):
    """The column of that name, or a Doubt when two of them have it."""
    found = written(node, name)
    if len(found) > 1:
        return Doubt(name, "ambiguous", tuple(f"{i.node.name}.{i.name}" for c in found for i in c.inputs))
    if found:
        return found[0]
    for c in node.columns:
        if c.implied and same(c.name, name):
            return c
    column = Column(node, name, implied=True)
    if node.kind != "table":
        through = None if any(c.star == [] for c in node.columns) else pick(name, behind_stars(node))
        if isinstance(through, Column):
            column.inputs[through] = COPIED
        else:
            column.doubts.append(through or Doubt(name, "star"))
    node.columns.append(column)
    return column


def pick(name, entries):
    """Finds a bare name among several relations. A relation known to have the column beats one
    that only might: if both had it, the database would refuse the query."""
    answers = [(alias, node, has(node, name)) for alias, node in entries]
    fits = [a for a in answers if a[2]] or [a for a in answers if a[2] is None]
    if len(fits) > 1:
        return Doubt(name, "ambiguous", tuple(f"{alias}.{name}" for alias, _, _ in fits))
    return get(fits[0][1], name) if fits else None


class Scope:
    """What the names in one SELECT can refer to. Looks outward when a name is not found here."""

    def __init__(self, outer=None):
        self.entries, self.full, self.merged, self.outer = [], {}, {}, outer

    def add(self, source, node):
        alias = source.alias or (source.table or "").split(".")[-1]
        if alias and any(same(alias, a) for a, _ in self.entries):
            raise SqlError(f"{alias} is used twice in the same FROM", source.at)
        self.entries.append((alias or node.name, node))
        if source.table and not source.alias:
            self.full[source.table.lower()] = node

    def table(self, name):
        for alias, node in self.entries:
            if same(alias, name):
                return node
        return self.full.get(name.lower()) or (self.outer.table(name) if self.outer else None)

    def find(self, name):
        if name.lower() in self.merged:
            return self.merged[name.lower()]
        found = pick(name, self.entries)
        return found or (self.outer.find(name) if self.outer else None)

    def sure(self, name):
        return name.lower() in self.merged or any(has(n, name) for _, n in self.entries)

    def merge(self, name, join, at):
        """USING (name): afterwards the bare name is one column, taken from the side that keeps its rows."""
        key, (alias, right) = name.lower(), self.entries[-1]
        left = self.merged.get(key) or pick(name, self.entries[:-1])
        if left is None or has(right, name) is False:
            raise SqlError(f"both sides of USING need a column called {name}", at)
        sides = [left, get(right, name)]
        self.merged[key] = {"right": sides[1], "full": sides}.get(join, left)
        return sides


class Builder:
    def __init__(self, schema):
        self.schema = {t.lower(): cols for t, cols in (schema or {}).items()}
        self.tables = {}

    def table(self, name):
        key = name.lower()
        if key not in self.tables:
            node = self.tables[key] = Node(name, "table", known=key in self.schema)
            node.columns = [Column(node, c) for c in self.schema.get(key, [])]
        return self.tables[key]

    def relation(self, name, kind, query, ctes, outer, renamed=(), at=None):
        node = Node(name, kind)
        node.columns = self.query(query, node, ctes, outer)
        if renamed:
            if any(c.star is not None for c in node.columns) or len(renamed) != len(node.columns):
                raise SqlError(f"{name} names {len(renamed)} columns, which does not fit what its query returns", at)
            for c, new in zip(node.columns, renamed):
                c.name = new
        return node

    def query(self, q, node, ctes, outer):
        ctes, seen = dict(ctes), set()
        for at, renamed, inner in q.ctes:
            name = unquote(at)
            if name.lower() in seen:
                raise SqlError(f"there are two CTEs called {name}", at)
            seen.add(name.lower())
            ctes[name.lower()] = self.relation(name, "cte", inner, ctes, outer, renamed, at)
        scope, branches = None, []
        for b in q.branches:
            if isinstance(b, Query):
                branches.append(self.query(b, node, ctes, outer))
            else:
                columns, scope = self.select(b, node, ctes, outer)
                branches.append(columns)
        columns = branches[0] if len(branches) == 1 else self.union(branches, node, q.at)
        if q.limited:  # without a limit the order changes nothing about which rows come back
            scope = scope if len(branches) == 1 and scope else Scope()
            self.clause("order by", q.order, node, scope, ctes, columns, alias_first=True)
        return columns

    def union(self, branches, node, at):
        stars = [i for b in branches for i, c in enumerate(b) if c.star is not None]
        if not stars and len({len(b) for b in branches}) > 1:
            raise SqlError(f"the parts of this UNION return {' and '.join(str(len(b)) for b in branches)} columns", at)
        out = []
        for row in zip(*(b[:min(stars)] if stars else b for b in branches)):
            merged = Column(node, row[0].name)
            for c in row:
                add(merged.inputs, c.inputs)
                merged.doubts += c.doubts
            out.append(merged)
        if stars:
            out.append(Column(node, "*", doubts=[Doubt("*", "star")], star=[]))
        return out

    def select(self, s, node, ctes, outer):
        scope = Scope(outer)
        for src in s.sources:
            if src.query:
                child = self.relation(src.alias or "subquery", "subquery", src.query, ctes, outer)
            else:
                child = ctes.get(src.table.lower()) or self.table(src.table)
            node.uses.append(child)
            scope.add(src, child)
            for name in src.using:
                inputs, doubts = {}, []
                for side in scope.merge(name, src.join, src.at):
                    self.take(side, COPIED, inputs, doubts)
                node.filters.append(("join", inputs, doubts))
        columns = []
        for e, name in s.items:
            if isinstance(e, Star):
                columns += self.star(e, node, scope)
            else:
                column = Column(node, name)
                self.read(e, COPIED, node, scope, ctes, column.inputs, column.doubts)
                columns.append(column)
        self.clause("join", [x.on for x in s.sources if x.on], node, scope, ctes)
        self.clause("where", [s.where] if s.where else [], node, scope, ctes)
        self.clause("group by", s.group, node, scope, ctes, columns)
        self.clause("having", [s.having] if s.having else [], node, scope, ctes, columns)
        return columns, scope

    def star(self, star, node, scope):
        if star.table:
            child = scope.table(star.table)
            if not child:
                raise SqlError(f"there is no table or alias called {star.table} here", star.at)
            return self.expand(star.table, child, node)
        if not scope.entries:
            raise SqlError("there is no FROM for this * to read", star.at)
        out = []
        for name in scope.merged:  # USING columns come first, and once
            column = Column(node, name)
            self.take(scope.merged[name], COPIED, column.inputs, column.doubts)
            column.name = next((c.name for c in column.inputs), name)
            out.append(column)
        for alias, child in scope.entries:
            out += [c for c in self.expand(alias, child, node) if c.star is not None or c.name.lower() not in scope.merged]
        return out

    def expand(self, alias, child, node):
        if not child.known:
            return [Column(node, f"{alias}.*", doubts=[Doubt(f"{alias}.*", "star", (child.name,))], star=[(alias, child)])]
        out = []
        for c in child.columns:
            if c.star is not None:
                out.append(Column(node, f"{alias}.*", doubts=list(c.doubts), star=[] if c.star == [] else [(alias, child)]))
            elif not c.implied:
                out.append(Column(node, c.name, {c: COPIED}))
        return out

    def clause(self, name, expressions, node, scope, ctes, columns=None, alias_first=False):
        for e in expressions:
            inputs, doubts = {}, []
            self.read(e, COPIED, node, scope, ctes, inputs, doubts, columns or [], alias_first)
            node.filters.append((name, inputs, doubts))

    def read(self, e, kind, node, scope, ctes, inputs, doubts, columns=(), alias_first=False):
        """Adds every column an expression reads to inputs, with what is done to it."""
        if isinstance(e, Expr):
            for part in e.parts:
                self.read(part, max(kind, e.kind), node, scope, ctes, inputs, doubts, columns, alias_first)
        elif isinstance(e, Sub):
            child = self.relation("subquery", "subquery", e.query, ctes, scope)
            node.uses.append(child)
            if e.how == "exists":
                return
            if e.how == "value" and len(child.columns) != 1:
                raise SqlError("a subquery used as a value has to return one column", e.at)
            for c in child.columns:
                add(inputs, {c: kind})
        elif isinstance(e, Position):
            if not 1 <= e.number <= len(columns):
                raise SqlError(f"there is no output column {e.number}", e.at)
            add(inputs, columns[e.number - 1].inputs)
            doubts += columns[e.number - 1].doubts
        else:
            # GROUP BY and friends can use a name given in the select list
            alias = [c for c in columns if len(e.parts) == 1 and c.star is None and same(c.name, e.parts[0])]
            if alias and (alias_first or not scope.sure(e.parts[0])):
                add(inputs, alias[0].inputs, kind)
                doubts += alias[0].doubts
            else:
                self.take(self.resolve(e, scope), kind, inputs, doubts)

    def resolve(self, e, scope):
        *table, name = e.parts
        if not table:
            found = scope.find(name)
            if not found:
                where = ", ".join(a for a, _ in scope.entries)
                raise SqlError(f"there is no column called {name}" + (f" in {where}" if where else ", and no FROM"), e.at)
            return found
        node = scope.table(".".join(table))
        if not node:
            raise SqlError(f"there is no table or alias called {'.'.join(table)} here", e.at)
        if has(node, name) is False:
            raise SqlError(f"{node.name} has no column called {name}", e.at)
        return get(node, name)

    def take(self, found, kind, inputs, doubts):
        if isinstance(found, list):  # both sides of a FULL JOIN ... USING
            for side in found:
                self.take(side, max(kind, DERIVED), inputs, doubts)
        elif isinstance(found, Doubt):
            doubts.append(found)
        else:
            add(inputs, {found: kind})


class Lineage:
    """columns: (name, {"table.column": kind}, doubts) in order. filters: {"table.column": [clauses]}."""

    def __init__(self, output):
        self.output, self.seen = output, {}
        self.nodes = []  # inputs before whatever reads them
        self.collect(output)
        self.columns = [(c.name, {f"{s.node.name}.{s.name}": KINDS[k] for s, k in self.sources(c)[0].items()},
                         self.sources(c)[1]) for c in output.columns]
        self.filters, self.filter_doubts = {}, []
        for node in self.nodes:
            for clause, inputs, doubts in node.filters:
                for c in inputs:
                    for s in self.sources(c)[0]:
                        clauses = self.filters.setdefault(f"{s.node.name}.{s.name}", [])
                        if clause not in clauses:
                            clauses.append(clause)
                for d in [*doubts, *(d for c in inputs for d in self.sources(c)[1])]:
                    if (clause, d) not in self.filter_doubts:
                        self.filter_doubts.append((clause, d))

    def collect(self, node):
        if node not in self.nodes:
            for n in node.uses:
                self.collect(n)
            if node not in self.nodes:
                self.nodes.append(node)

    def sources(self, column):
        """The table columns behind a column, each with the strongest thing done to it on any way there."""
        if column not in self.seen:
            found, doubts = {}, list(dict.fromkeys(column.doubts))
            if column.node.kind == "table":
                found[column] = COPIED
            for c, kind in column.inputs.items():
                inner, more = self.sources(c)
                add(found, inner, kind)
                doubts += [d for d in more if d not in doubts]
            self.seen[column] = found, doubts
        return self.seen[column]

    @property
    def resolved(self):
        return not self.filter_doubts and not any(doubts for _, _, doubts in self.columns)


def trace(sql, schema=None):
    output = Builder(schema).relation("output", "output", parse(sql), {}, None)
    return Lineage(output)
