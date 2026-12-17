import argparse
import json
import sys
from pathlib import Path

from .lineage import trace
from .parser import SqlError
from .render import as_json, mermaid, text

FORMATS = {"text": text, "json": as_json, "mermaid": mermaid}


def read_schema(path):
    schema = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(schema, dict) or not all(isinstance(v, list) and all(isinstance(c, str) for c in v) for v in schema.values()):
        raise ValueError(f"{path} should map each table to a list of column names")
    return schema


def main(argv=None):
    p = argparse.ArgumentParser(prog="sql-lineage", description="Trace every column a query returns back to the table columns it was made from.")
    p.add_argument("query", help="a file holding one SELECT, or - to read standard input")
    p.add_argument("--schema", help='a JSON file like {"orders": ["id", "amount"]}')
    p.add_argument("--format", choices=FORMATS, default="text")
    args = p.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        sql = sys.stdin.read() if args.query == "-" else Path(args.query).read_text(encoding="utf-8-sig")
        lineage = trace(sql, read_schema(args.schema) if args.schema else None)
    except (SqlError, OSError, ValueError) as e:
        print(f"sql-lineage: {e}", file=sys.stderr)
        return 2
    print(FORMATS[args.format](lineage))
    return 0 if lineage.resolved else 1


if __name__ == "__main__":
    sys.exit(main())
