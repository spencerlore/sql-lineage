# sql-lineage

Reads a SQL query and says where every column it returns came from: which table, which column,
and what happened to it on the way. It follows names through CTEs, subqueries, joins and unions.

It is for the question "if I change this column, what breaks?", without reading every CTE to
answer it. It does not connect to a database or run the query. It only reads the text.

## Use it

Needs Python 3.11 or newer and nothing else. From a copy of this repo:

```
pip install .
```

Or skip the install and run it from the repo folder as `python -m sql_lineage`.

There is a query over a made-up shop under `examples/`:

```
$ sql-lineage examples/revenue.sql --schema examples/schema.json
country        copied      customers.country
customers      -           no source column
revenue        aggregated  order_lines.quantity, order_lines.price
share_of_best  aggregated  order_lines.quantity, order_lines.price

which rows come back depends on
  orders.status         where
  order_lines.order_id  join
  orders.id             join
  orders.customer_id    group by, join
  customers.id          join
  customers.country     group by
```

The two halves are kept apart because they are easy to mix up. `orders.status` is nowhere in the
output, but change what goes in it and the revenue changes.

Each source is one of:

- `copied` passed through, or only renamed.
- `derived` went through an expression: arithmetic, a `CASE`, a cast, a function.
- `aggregated` went through something that adds up rows, at any point on the way.

If a column is used in more than one way, the last one on that list wins.

### The schema

`--schema` is a JSON file that maps each table to its columns. It is optional, but two things
need it: a `*`, and a column with no table in front of it when there is more than one table it
could be from. Without one, I say so and do not guess:

```
$ echo "select name, o.* from orders o join customers c on c.id = o.customer_id" | sql-lineage -
name  ?  name could be o.name or c.name
o.*   ?  o.* cannot be expanded without the columns of orders

which rows come back depends on
  customers.id        join
  orders.customer_id  join
```

Part of a schema helps too. If only `customers` is described and it has a `name`, that settles
it, because a database would have refused the query if `orders` had one as well.

### Other formats

`--format json` is for other programs. `--format mermaid` draws every step as a flowchart, which
GitHub shows as a picture in any markdown file:

```
$ echo "with paid as (select amount as a from orders where status = 'paid') select sum(a) as total from paid" | sql-lineage - --format mermaid
flowchart LR
  subgraph n0["orders"]
    n0c0["amount"]
    n0c1["status (where)"]
  end
  subgraph n1["paid"]
    n1c2["a"]
  end
  subgraph n2["output"]
    n2c3["total"]
  end
  n0c0 -->|copied| n1c2
  n1c2 ==>|aggregated| n2c3
```

The exit code is 0 when everything was traced, 1 when something was left unresolved, and 2 when
the query could not be read. Errors give the line and column:

```
$ echo "select o.amout from orders o" | sql-lineage - --schema examples/schema.json
sql-lineage: line 1, column 8: orders has no column called amout
```

## How it works

1. `parser.py` splits the text into tokens and reads them with a hand-written recursive descent
   parser. It keeps only what lineage needs. Operator precedence, for one, does not change which
   columns an expression reads, so it is ignored.
2. `lineage.py` turns that into a graph. Every table, CTE, subquery and the output is a node with
   columns, and every column knows the columns it was made from one step back. Names are looked up
   in the innermost query first and then outward, the way SQL does it.
3. Then it walks back from each output column to the tables and keeps the strongest thing that
   happened on any path.

## What it reads

One `SELECT`, with `WITH`, joins with `ON` or `USING`, subqueries in `FROM`, `IN`, `EXISTS` and as
single values, `CASE`, `CAST`, window functions, `GROUP BY`, `HAVING`, `ORDER BY`, `LIMIT`, `TOP`
and `UNION`. Names can be quoted as `"x"`, `[x]` or `` `x` ``.

## Limits

- Not read, and refused by name where I can: recursive CTEs, `INTERSECT`, `EXCEPT`, `NATURAL JOIN`,
  `LATERAL`, `QUALIFY`, `PIVOT`, named windows, functions in `FROM`, brackets round a join. Nothing
  but a query: no `INSERT`, `MERGE` or `CREATE VIEW`.
- Square brackets always quote a name, so an array subscript like `a[1]` is misread as an alias.
- It cannot see inside a view or a function. A view is a table as far as it knows.
- The list of aggregates is fixed. One it has not heard of, like a custom one, counts as `derived`.
- Names are compared without upper and lower case, even quoted ones.
- A CTE that uses its own name reads the table of that name, as the standard says. SQLite calls
  that an error.
- With no schema, a bare name inside a subquery is taken to belong to that subquery's own tables,
  even where it might be a column of the query outside.
- An `ORDER BY` only counts toward the rows when there is a `LIMIT` or `TOP` with it. `DISTINCT`
  and a plain `UNION` also drop rows, and I do not report those.

## Tests

```
python -m unittest discover -s tests
```

Besides the tests for each construct, there are 2,000 random queries that only rename columns,
through nested CTEs, subqueries and joins, so the right answer is known when the query is made.
Half of them are also run on SQLite, over tables whose values are their own column names.

## Licence

MIT
