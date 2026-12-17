import contextlib
import io
import json
import random
import sqlite3
import tempfile
import unittest
from pathlib import Path

from sql_lineage import SqlError, trace
from sql_lineage.__main__ import main

SCHEMA = {
    "orders": ["id", "customer_id", "amount", "status"],
    "customers": ["id", "name", "country"],
    "refunds": ["order_id", "amount"],
}


def columns(sql, schema=SCHEMA):
    return [(name, sources) for name, sources, _ in trace(sql, schema).columns]


def one(sql, schema=SCHEMA):
    (_, sources), = columns(sql, schema)
    return sources


def doubts(sql, schema=None):
    return [str(d) for _, _, found in trace(sql, schema).columns for d in found]


class KindTests(unittest.TestCase):
    def test_a_rename_is_a_copy(self):
        self.assertEqual(columns("select id, (o.amount) as total from orders o"),
                         [("id", {"orders.id": "copied"}), ("total", {"orders.amount": "copied"})])

    def test_expressions_derive(self):
        for sql in ("amount + 1", "-amount", "cast(amount as decimal(10, 2))", "amount::int", "coalesce(amount, 0)",
                    "amount is not null", "amount between 1 and 2", "amount in (1, 2)", "amount not like '1%'",
                    "case amount when 1 then 'one' end", "convert(varchar(10), amount)", "dateadd(day, 1, amount)",
                    "extract(year from amount)", "left(amount, 2)", "row_number() over (order by amount)",
                    "lag(amount) over (order by 1 rows between 1 preceding and current row)", "amount is distinct from 3"):
            with self.subTest(sql):
                self.assertEqual(one(f"select {sql} as x from orders"), {"orders.amount": "derived"})

    def test_aggregates_win_over_derived_on_the_same_path(self):
        self.assertEqual(one("select round(sum(amount) / 2) from orders"), {"orders.amount": "aggregated"})
        self.assertEqual(one("with t as (select sum(amount + 1) as a from orders) select a / 2 from t"), {"orders.amount": "aggregated"})
        self.assertEqual(one("with t as (select amount * 2 as a from orders) select sum(a) from t"), {"orders.amount": "aggregated"})

    def test_a_window_keeps_what_it_sums_apart_from_what_it_sorts_by(self):
        self.assertEqual(one("select sum(amount) over (partition by customer_id order by id) from orders"),
                         {"orders.amount": "aggregated", "orders.customer_id": "derived", "orders.id": "derived"})

    def test_min_of_two_columns_is_not_an_aggregate(self):
        self.assertEqual(one("select min(id, amount) from orders"), {"orders.id": "derived", "orders.amount": "derived"})
        self.assertEqual(one("select min(amount) from orders"), {"orders.amount": "aggregated"})

    def test_filter_and_order_inside_an_aggregate(self):
        self.assertEqual(one("select sum(amount) filter (where status = 'paid') from orders"),
                         {"orders.amount": "aggregated", "orders.status": "aggregated"})
        self.assertEqual(one("select string_agg(status, ',') within group (order by id desc) from orders"),
                         {"orders.status": "aggregated", "orders.id": "derived"})
        self.assertEqual(one("select percentile_cont(0.5) within group (order by amount) from orders"), {"orders.amount": "aggregated"})

    def test_case_reads_its_conditions_too(self):
        self.assertEqual(one("select case when status = 'paid' then amount else 0 end from orders"),
                         {"orders.status": "derived", "orders.amount": "derived"})

    def test_count_star_and_literals_have_no_source(self):
        self.assertEqual(columns("select count(*), 'x' as tag, date '2026-03-01', current_date from orders"),
                         [("count(*)", {}), ("tag", {}), ("date '2026-03-01'", {}), ("current_date", {})])

    def test_the_stronger_kind_is_kept_when_a_column_arrives_twice(self):
        self.assertEqual(one("select amount - avg(amount) over () from orders"), {"orders.amount": "aggregated"})


class ScopeTests(unittest.TestCase):
    def test_ctes_read_the_ones_before_them(self):
        self.assertEqual(one("with a as (select amount as x from orders), b as (select x as y from a) select y as z from b"),
                         {"orders.amount": "copied"})

    def test_a_cte_can_shadow_the_table_it_reads(self):
        sql = "with orders as (select id, amount * 2 as amount from orders) select amount, id from orders"
        self.assertEqual(columns(sql), [("amount", {"orders.amount": "derived"}), ("id", {"orders.id": "copied"})])

    def test_an_inner_cte_shadows_an_outer_one_only_inside(self):
        sql = """with t as (select amount as v from orders)
                 select q.v, t.v as outer_v from (with t as (select name as v from customers) select v from t) q, t"""
        self.assertEqual(columns(sql), [("v", {"customers.name": "copied"}), ("outer_v", {"orders.amount": "copied"})])

    def test_a_qualified_table_is_never_a_cte(self):
        self.assertEqual(one("with orders as (select 1 as amount) select amount from dbo.orders"), {"dbo.orders.amount": "copied"})

    def test_an_alias_means_something_else_one_level_down(self):
        sql = "select t.name, t.n from (select t.name, t.id as n from customers t where t.country = 'PT') t"
        self.assertEqual(columns(sql), [("name", {"customers.name": "copied"}), ("n", {"customers.id": "copied"})])

    def test_a_correlated_subquery_sees_outward(self):
        lineage = trace("select (select sum(amount) from refunds where order_id = o.id and status = 'paid') as back from orders o", SCHEMA)
        self.assertEqual(lineage.columns[0][1], {"refunds.amount": "aggregated"})
        self.assertEqual(lineage.filters, {"refunds.order_id": ["where"], "orders.id": ["where"], "orders.status": ["where"]})

    def test_cte_column_list(self):
        self.assertEqual(columns("with a (x, y) as (select id, amount + 1 from orders) select y, x from a"),
                         [("y", {"orders.amount": "derived"}), ("x", {"orders.id": "copied"})])

    def test_self_join(self):
        self.assertEqual(columns("select a.id, b.amount from orders a join orders b on a.id = b.customer_id"),
                         [("id", {"orders.id": "copied"}), ("amount", {"orders.amount": "copied"})])

    def test_quoted_names_and_comments(self):
        sql = """select "Order Total", [from] -- not, a, column
                 /* nor
                    this */ from [Big Orders] as "o" where "o".[it's ""fine] = 'it''s -- text'"""
        lineage = trace(sql)
        self.assertEqual([c[:2] for c in lineage.columns],
                         [("Order Total", {"Big Orders.Order Total": "copied"}), ("from", {"Big Orders.from": "copied"})])
        self.assertEqual(list(lineage.filters), ['Big Orders.it\'s ""fine'])


class StarTests(unittest.TestCase):
    def test_star_expands_from_the_schema(self):
        self.assertEqual([c[0] for c in columns("select c.*, o.* from orders o join customers c on c.id = o.customer_id")],
                         ["id", "name", "country", "id", "customer_id", "amount", "status"])

    def test_star_over_a_cte_needs_no_schema(self):
        self.assertEqual(columns("with a as (select x, y + 1 as z from t) select * from a", None),
                         [("x", {"t.x": "copied"}), ("z", {"t.y": "derived"})])

    def test_using_gives_its_column_once_and_first(self):
        schema = {"a": ["p", "k"], "b": ["k", "q"]}
        self.assertEqual(columns("select * from a join b using (k)", schema),
                         [("k", {"a.k": "copied"}), ("p", {"a.p": "copied"}), ("q", {"b.q": "copied"})])
        self.assertEqual(one("select k from a right join b using (k)", schema), {"b.k": "copied"})
        self.assertEqual(one("select k from a full join b using (k)", schema), {"a.k": "derived", "b.k": "derived"})

    def test_star_without_a_schema_is_not_guessed_at(self):
        self.assertEqual(doubts("select * from t"), ["t.* cannot be expanded without the columns of t"])

    def test_a_name_still_passes_through_a_star_over_one_table(self):
        sql = "with a as (select * from orders), b as (select * from a) select amount from b"
        self.assertEqual((one(sql, None), doubts(sql)), ({"orders.amount": "copied"}, []))

    def test_but_not_through_a_star_over_two(self):
        sql = "with a as (select * from orders o, customers c) select amount from a"
        self.assertEqual((one(sql, None), doubts(sql)), ({}, ["amount could be o.amount or c.amount"]))

    def test_two_stars_in_one_cte_are_still_one_cte(self):
        sql = "with a as (select * from x join y using (k)), b as (select * from a) select z from b"
        self.assertEqual(doubts(sql), ["z could be x.z or y.z"])


class AmbiguityTests(unittest.TestCase):
    sql = "select name from orders o join customers c on c.id = o.customer_id"

    def test_a_bare_column_is_ambiguous_until_the_schema_settles_it(self):
        self.assertEqual(doubts(self.sql), ["name could be o.name or c.name"])
        self.assertEqual(one(self.sql), {"customers.name": "copied"})

    def test_half_a_schema_is_enough_when_the_known_table_has_it(self):
        self.assertEqual(one(self.sql, {"customers": SCHEMA["customers"]}), {"customers.name": "copied"})

    def test_half_a_schema_is_enough_when_the_known_table_lacks_it(self):
        self.assertEqual(one(self.sql, {"orders": SCHEMA["orders"]}), {"customers.name": "copied"})

    def test_a_column_both_tables_have_stays_ambiguous(self):
        self.assertEqual(doubts("select amount from orders o, refunds r", SCHEMA), ["amount could be o.amount or r.amount"])

    def test_two_output_columns_with_one_name(self):
        self.assertEqual(doubts("select id from (select o.id, c.id from orders o, customers c) q", SCHEMA),
                         ["id could be orders.id or customers.id"])
        self.assertEqual(doubts("with a as (select p.id, q.id from orders p, orders q), b as (select * from a) select id from b", SCHEMA),
                         ["id could be any of 2 columns called a.id"])

    def test_doubts_travel_outward_and_into_filters(self):
        sql = "with a as (select name as n from orders o, customers c) select upper(n) from a where n <> ''"
        lineage = trace(sql)
        self.assertEqual(doubts(sql), ["name could be o.name or c.name"])
        self.assertEqual([(clause, d.column) for clause, d in lineage.filter_doubts], [("where", "name")])


class UnionTests(unittest.TestCase):
    def test_columns_are_matched_by_position(self):
        sql = "select id as a, amount as b from orders union all select amount, order_id from refunds"
        self.assertEqual(columns(sql), [("a", {"orders.id": "copied", "refunds.amount": "copied"}),
                                        ("b", {"orders.amount": "copied", "refunds.order_id": "copied"})])

    def test_brackets_and_three_parts(self):
        sql = "(select id from orders) union (select id from customers union all select sum(amount) from refunds)"
        self.assertEqual(one(sql), {"orders.id": "copied", "customers.id": "copied", "refunds.amount": "aggregated"})

    def test_a_star_stops_the_matching_where_it_starts(self):
        sql = "with u as (select a, * from t union all select b, c from s) select a, c from u"
        self.assertEqual(columns(sql, None), [("a", {"t.a": "copied", "s.b": "copied"}), ("c", {})])
        self.assertEqual(doubts(sql), ["c comes through a * in a UNION, where columns go by position"])


class FilterTests(unittest.TestCase):
    def filters(self, sql, schema=SCHEMA):
        return trace(sql, schema).filters

    def test_each_clause(self):
        sql = """select c.name, sum(o.amount) as total from orders o left join customers c on c.id = o.customer_id
                 where o.status = 'paid' group by c.name having count(o.id) > 3"""
        self.assertEqual(self.filters(sql), {"customers.id": ["join"], "orders.customer_id": ["join"], "orders.status": ["where"],
                                             "customers.name": ["group by"], "orders.id": ["having"]})

    def test_a_filter_is_not_a_source(self):
        self.assertEqual(one("select amount from orders where status = 'paid'"), {"orders.amount": "copied"})

    def test_filters_deep_inside_still_count(self):
        sql = "with a as (select id from orders where status = 'paid') select n from (select id as n from a) q where n > 3"
        self.assertEqual(self.filters(sql), {"orders.status": ["where"], "orders.id": ["where"]})

    def test_a_cte_nobody_reads_does_not(self):
        self.assertEqual(self.filters("with a as (select id from orders where status = 'x') select name from customers"), {})

    def test_group_by_position_and_alias(self):
        for key in ("1", "day", "lower(status)"):
            with self.subTest(key):
                self.assertEqual(self.filters(f"select lower(status) as day, count(*) from orders group by {key}"), {"orders.status": ["group by"]})

    def test_order_by_matters_only_with_a_limit(self):
        self.assertEqual(self.filters("select id from orders order by amount"), {})
        for sql in ("select id from orders order by amount desc nulls last limit 5", "select top 5 id from orders order by amount",
                    "select id, -amount as worst from orders order by worst limit 5 offset 5", "select id, amount from orders order by 2 limit 1"):
            with self.subTest(sql):
                self.assertEqual(self.filters(sql), {"orders.amount": ["order by"]})

    def test_in_and_exists(self):
        self.assertEqual(self.filters("select id from customers where id in (select customer_id from orders where amount > 5)"),
                         {"orders.amount": ["where"], "customers.id": ["where"], "orders.customer_id": ["where"]})
        self.assertEqual(self.filters("select name from customers c where not exists (select 1 from orders where customer_id = c.id)"),
                         {"orders.customer_id": ["where"], "customers.id": ["where"]})


class ErrorTests(unittest.TestCase):
    def test_errors_say_where(self):
        for sql, message in [
            ("select amout from orders", "line 1, column 8: there is no column called amout in orders"),
            ("select id,\n  o.amout\nfrom orders o", "line 2, column 3: orders has no column called amout"),
            ("select x.id from orders", "line 1, column 8: there is no table or alias called x here"),
            ("select orders.id from orders o", "line 1, column 8: there is no table or alias called orders here"),
            ("select id from orders where", "line 1, column 28: expected an expression, found the end"),
            ("select id orders where id = 1", "line 1, column 8: there is no column called id, and no FROM"),
            ("select 'abc from orders", "line 1, column 8: this string is never closed"),
            ("select 1 /* from orders", "line 1, column 10: this comment is never closed"),
            ("select id from orders o, customers o", "line 1, column 26: o is used twice in the same FROM"),
            ("select id from orders union select id, name from customers", "line 1, column 1: the parts of this UNION return 1 and 2 columns"),
            ("with a (x, y) as (select id from orders) select x from a", "line 1, column 6: a names 2 columns, which does not fit what its query returns"),
            ("select (select id, name from customers) from orders", "line 1, column 8: a subquery used as a value has to return one column"),
            ("select id from orders group by 2", "line 1, column 32: there is no output column 2"),
            ("with recursive a as (select 1) select * from a", "line 1, column 6: RECURSIVE is not supported"),
            ("select id from orders except select id from customers", "line 1, column 23: EXCEPT is not supported"),
            ("select id from orders; select 2", "line 1, column 24: expected the end of the query, found select"),
            ("select id a b from orders", "line 1, column 13: expected the end of the query, found b"),
            ("delete from orders", "line 1, column 1: expected SELECT or WITH, found delete"),
            ("select id ? 2 from orders", "line 1, column 11: cannot read '?'"),
        ]:
            with self.subTest(sql), self.assertRaises(SqlError) as caught:
                trace(sql, SCHEMA)
            self.assertEqual(str(caught.exception), message)


class CommandTests(unittest.TestCase):
    def run_(self, sql, *args, schema=None):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "q.sql")
            path.write_text(sql, encoding="utf-8")
            if schema is not None:
                Path(d, "s.json").write_text(json.dumps(schema))
                args = (*args, "--schema", str(Path(d, "s.json")))
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main([str(path), *args])
        return code, out.getvalue(), err.getvalue()

    def test_text(self):
        code, out, _ = self.run_("select country, count(*) as n from customers where id > 3 group by 1", schema=SCHEMA)
        self.assertEqual(code, 0)
        self.assertEqual(out, "country  copied  customers.country\nn        -       no source column\n\n"
                              "which rows come back depends on\n  customers.id       where\n  customers.country  group by\n")

    def test_json_and_the_exit_code_for_something_unresolved(self):
        code, out, _ = self.run_("select name, o.id from orders o, customers c", "--format", "json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["columns"], [
            {"name": "name", "sources": [], "unresolved": [{"column": "name", "reason": "ambiguous", "could_be": ["o.name", "c.name"]}]},
            {"name": "id", "sources": [{"column": "orders.id", "kind": "copied"}], "unresolved": []}])

    def test_mermaid(self):
        _, out, _ = self.run_("select sum(amount) as total from orders where status = 'x'", "--format", "mermaid")
        self.assertEqual(out.splitlines(), [
            "flowchart LR", '  subgraph n0["orders"]', '    n0c0["amount"]', '    n0c1["status (where)"]', "  end",
            '  subgraph n1["output"]', '    n1c2["total"]', "  end", "  n0c0 ==>|aggregated| n1c2"])

    def test_bad_input_exits_with_2(self):
        self.assertEqual(self.run_("select")[::2], (2, "sql-lineage: line 1, column 7: expected an expression, found the end\n"))
        self.assertEqual(self.run_("select 1", schema={"orders": "id"})[0], 2)


class RandomRenames(unittest.TestCase):
    """Columns renamed at random through CTEs, subqueries, joins and stars. Every answer is known by
    construction, and checked a second way where it can be: each table holds one row whose values
    are the columns' own full names, so SQLite returns the right answer as data."""

    tables = {f"t{n}": [f"t{n}_{c}" for c in "abc"] for n in range(4)}
    words = ["id", "name", "total", "t1", "day", "t2_a"]

    def relation(self, rnd, ctes, depth):
        """SQL for something to select from, and its columns as (name, source)."""
        pick = rnd.random()
        if ctes and pick < 0.35:
            return rnd.choice(list(ctes.items()))
        if depth and pick < 0.75:
            sql, cols = self.query(rnd, ctes, depth - 1)
            return f"({sql})", cols
        name = rnd.choice([t for t in self.tables if t not in ctes])
        return name, [(c, f"{name}.{c}") for c in self.tables[name]]

    def query(self, rnd, ctes, depth):
        ctes, head = dict(ctes), []
        for _ in range(rnd.choice([0, 0, 1, 2]) if depth else 0):
            if self.hide:  # a table or an outer CTE can lose its name to this one
                name = rnd.choice(["t0", "t1", "x", "y", "z"])
            else:
                self.count += 1
                name = f"c{self.count}"
            if name in [h.split()[0] for h in head]:
                continue
            sql, cols = self.query(rnd, ctes, depth - 1)
            ctes[name] = cols
            head.append(f"{name} as ({sql})")
        picked = rnd.sample(["p", "q", "r"], rnd.choice([1, 1, 2, 3]))
        sides = [(alias, *self.relation(rnd, ctes, depth)) for alias in picked]
        pool = [(alias, name, source) for alias, _, cols in sides for name, source in cols]
        if rnd.random() < 0.25 and len({n for _, n, _ in pool}) == len(pool):
            items, cols = "*", [(n, s) for _, n, s in pool]
        else:
            items, cols = [], []
            for new in rnd.sample(self.words, rnd.randint(1, 4)):
                alias, name, source = rnd.choice(pool)
                bare = [n for _, n, _ in pool].count(name) == 1 and rnd.random() < 0.5
                items.append(f"{name if bare else f'{alias}.{name}'} as {new}")
                cols.append((new, source))
            items = ", ".join(items)
        sql = f"select {items} from " + " cross join ".join(f"{rel} as {alias}" for alias, rel, _ in sides)
        return (f"with {', '.join(head)} " if head else "") + sql, cols

    def check(self, sql, cols):
        want = [(name, {source: "copied"}) for name, source in cols]
        self.assertEqual(columns(sql, self.tables), want)
        # Without the schema it may have to say it does not know, but it must never be wrong.
        for (name, sources, found), right in zip(trace(sql).columns, want):
            if name.endswith("*"):
                break
            if not found:
                self.assertEqual((name, sources), right)

    def test_against_sqlite(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        for t, cols in self.tables.items():
            db.execute(f"create table {t} ({', '.join(cols)})")
            db.execute(f"insert into {t} values ({', '.join('?' * len(cols))})", [f"{t}.{c}" for c in cols])
        rnd, self.hide, self.count = random.Random(7), False, 0
        for n in range(1000):
            sql, cols = self.query(rnd, {}, 2)  # one level deeper and a few pass SQLite's limit of 64 tables
            with self.subTest(n=n, sql=sql):
                self.assertEqual(list(db.execute(sql).fetchone()), [source for _, source in cols])
                self.check(sql, cols)

    # SQLite will not let a CTE read the table it hides, so here the construction is the only check.
    def test_with_names_that_hide_each_other(self):
        rnd, self.hide = random.Random(11), True
        for n in range(1000):
            sql, cols = self.query(rnd, {}, 3)
            with self.subTest(n=n, sql=sql):
                self.check(sql, cols)


if __name__ == "__main__":
    unittest.main()
