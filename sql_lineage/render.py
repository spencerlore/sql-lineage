import json

from .lineage import KINDS


def text(lineage):
    rows = []
    for name, sources, doubts in lineage.columns:
        mine = [(kind, ", ".join(s for s, k in sources.items() if k == kind)) for kind in KINDS if kind in sources.values()]
        mine += [("?", str(d)) for d in doubts]
        mine = mine or [("-", "no source column")]
        rows += [(name if i == 0 else "", *row) for i, row in enumerate(mine)]
    out = table(rows)
    if lineage.filters or lineage.filter_doubts:
        out += ["", "which rows come back depends on"]
        out += table([("  " + column, ", ".join(clauses)) for column, clauses in lineage.filters.items()]
                     + [("  ?", f"{d} ({clause})") for clause, d in lineage.filter_doubts])
    return "\n".join(out)


def table(rows):
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return ["  ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip() for r in rows]


def as_json(lineage):
    doubt = lambda d: {"column": d.column, "reason": d.reason, "could_be": list(d.could_be)}
    return json.dumps({
        "columns": [{"name": name, "sources": [{"column": s, "kind": k} for s, k in sources.items()],
                     "unresolved": [doubt(d) for d in doubts]} for name, sources, doubts in lineage.columns],
        "filters": [{"column": column, "clauses": clauses} for column, clauses in lineage.filters.items()],
        "unresolved_filters": [{"clause": clause, **doubt(d)} for clause, d in lineage.filter_doubts],
    }, indent=2, ensure_ascii=False)


def mermaid(lineage):
    """Every relation as a box of columns, left to right. Only columns the answer needs are drawn."""
    wanted, clauses = {}, {}

    def want(column):
        if column not in wanted:
            wanted[column] = True
            for c in column.inputs:
                want(c)

    for c in lineage.output.columns:
        want(c)
    for node in lineage.nodes:
        for clause, inputs, _ in node.filters:
            for c in inputs:
                want(c)
                if clause not in clauses.setdefault(c, []):
                    clauses[c].append(clause)
    clean = lambda s: s.replace('"', "#quot;")
    ids, lines = {}, ["flowchart LR"]
    for n, node in enumerate(lineage.nodes):
        mine = [c for c in node.columns if c in wanted]
        if mine:
            lines.append(f'  subgraph n{n}["{clean(node.name)}"]')
            for c in mine:
                ids[c] = f"n{n}c{len(ids)}"
                label = c.name + (f" ({', '.join(clauses[c])})" if c in clauses else "") + (" ?" if c.doubts else "")
                lines.append(f'    {ids[c]}["{clean(label)}"]')
            lines.append("  end")
    arrow = {"copied": "-->", "derived": "-.->", "aggregated": "==>"}
    for c in ids:
        for source, kind in c.inputs.items():
            lines.append(f"  {ids[source]} {arrow[KINDS[kind]]}|{KINDS[kind]}| {ids[c]}")
    return "\n".join(lines)
