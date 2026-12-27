# Generate Mermaid ER diagrams from the Tomato AI Platform SQLAlchemy ORM models.
# Reads app/db/models.py, resolves mixin columns (like Row) and ForeignKey targets,
# and outputs a Mermaid Markdown file plus a standalone interactive HTML viewer
# under docs/erd/.

import ast
import pathlib

PROJECT_DIR = pathlib.Path(__file__).resolve().parent.parent
FILES = [
    PROJECT_DIR / "app" / "db" / "models.py",
]
OUT_DIR = PROJECT_DIR / "docs" / "erd"
OUT_HTML = OUT_DIR / "er_by_file.html"

TYPE_MAP = {
    "int": "int",
    "BigInteger": "bigint",
    "str": "string",
    "String": "string",
    "Text": "text",
    "float": "float",
    "bool": "bool",
    "datetime": "datetime",
    "DateTime": "datetime",
    "dict": "json",
    "list": "json",
    "JSON": "json",
}


# Convert a string into a safe Mermaid entity or attribute identifier.
def sanitize(name: str) -> str:
    return str(name).replace(".", "_").replace(" ", "_").replace("-", "_")


# Extract the simple base class names listed in a class definition.
def get_base_names(cls: ast.ClassDef) -> list[str]:
    names = []
    for base in cls.bases:
        if isinstance(base, ast.Name):
            names.append(base.id)
        elif isinstance(base, ast.Attribute):
            names.append(base.attr)
    return names


# Determine whether a class is a SQLAlchemy DeclarativeBase ORM model (excluding Base itself).
def is_sqlalchemy_model(cls: ast.ClassDef) -> bool:
    bases = set(get_base_names(cls))
    if "DeclarativeBase" in bases:
        return False
    if "Base" in bases:
        return True
    return any(
        isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "__tablename__" for t in n.targets)
        for n in cls.body
    )


# Extract the __tablename__ string value from a model class if defined.
def extract_tablename(cls: ast.ClassDef) -> str | None:
    for node in cls.body:
        if isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "__tablename__" for t in node.targets):
                if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                    return node.value.value
    return None


# Unwrap a Mapped[T] (and optional T | None) annotation into a Mermaid field type string.
def annotation_type(ann: ast.AST | None) -> str:
    if ann is None:
        return "string"
    if isinstance(ann, ast.Subscript) and isinstance(ann.value, ast.Name) and ann.value.id == "Mapped":
        ann = ann.slice
    if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
        parts = [annotation_type(ann.left), annotation_type(ann.right)]
        for p in parts:
            if p != "none":
                return p
    if isinstance(ann, ast.Name):
        if ann.id == "None":
            return "none"
        return TYPE_MAP.get(ann.id, ann.id.lower())
    if isinstance(ann, ast.Constant) and ann.value is None:
        return "none"
    return "string"


# Inspect a mapped_column(...) call for explicit SQL type, PK/UK flags, and ForeignKey target.
def parse_mapped_column(call: ast.Call | None) -> tuple[str | None, bool, bool, str | None]:
    if not isinstance(call, ast.Call):
        return None, False, False, None
    func = call.func
    if not (isinstance(func, ast.Name) and func.id == "mapped_column"):
        return None, False, False, None

    col_type = None
    fk_target = None
    is_pk = False
    is_uk = False

    for arg in call.args:
        if isinstance(arg, ast.Call) and isinstance(arg.func, ast.Name):
            if arg.func.id == "ForeignKey" and arg.args:
                first = arg.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    fk_target = first.value
            elif arg.func.id in TYPE_MAP:
                col_type = TYPE_MAP[arg.func.id]
        elif isinstance(arg, ast.Name) and arg.id in TYPE_MAP:
            col_type = TYPE_MAP[arg.id]

    for kw in call.keywords:
        if kw.arg == "primary_key" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
            is_pk = True
        elif kw.arg == "unique" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
            is_uk = True

    return col_type, is_pk, is_uk, fk_target


# Collect column names declared inside __table_args__ UniqueConstraint(...) definitions.
def extract_unique_constraints(cls: ast.ClassDef) -> set[str]:
    unique_cols = set()
    for node in cls.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "__table_args__" for t in node.targets
        ):
            items = node.value.elts if isinstance(node.value, (ast.Tuple, ast.List)) else [node.value]
            for item in items:
                if (
                    isinstance(item, ast.Call)
                    and isinstance(item.func, ast.Name)
                    and item.func.id == "UniqueConstraint"
                ):
                    for arg in item.args:
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                            unique_cols.add(arg.value)
    return unique_cols


# Extract column definitions and foreign-key relationships from a class or mixin.
def extract_class_columns(cls: ast.ClassDef) -> tuple[list[dict], list[tuple[str, str, bool]]]:
    cols = []
    fks = []
    table_uniques = extract_unique_constraints(cls)

    for node in cls.body:
        if not isinstance(node, ast.AnnAssign) or not isinstance(node.target, ast.Name):
            continue
        name = node.target.id
        if name.startswith("_"):
            continue
        ftype = annotation_type(node.annotation)
        col_type, is_pk, is_uk, fk_target = parse_mapped_column(node.value)
        if col_type:
            ftype = col_type
        if name in table_uniques:
            is_uk = True

        keys = []
        if is_pk:
            keys.append("PK")
        if fk_target:
            keys.append("FK")
            fks.append((name, fk_target, is_pk))
        elif is_uk:
            keys.append("UK")

        cols.append({"name": name, "type": ftype, "keys": ",".join(keys)})
    return cols, fks


# Parse all configured Python model files and return model metadata and table-to-class map.
def parse_models(paths: list[pathlib.Path]) -> tuple[dict, dict, dict]:
    models = {}
    file_to_models = {}
    table_to_model = {}

    for path in paths:
        if not path.exists():
            continue
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path))
        classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
        fname = path.name

        for cls in tree.body:
            if not isinstance(cls, ast.ClassDef) or not is_sqlalchemy_model(cls):
                continue

            cols = []
            fks = []
            seen_cols = set()
            # Inherit columns from local mixins (e.g. Row) before own columns
            for base_name in get_base_names(cls):
                if base_name in classes and base_name != "Base":
                    m_cols, m_fks = extract_class_columns(classes[base_name])
                    for c in m_cols:
                        if c["name"] not in seen_cols:
                            cols.append(c)
                            seen_cols.add(c["name"])
                    fks.extend(m_fks)

            own_cols, own_fks = extract_class_columns(cls)
            for c in own_cols:
                if c["name"] not in seen_cols:
                    cols.append(c)
                    seen_cols.add(c["name"])
            fks.extend(own_fks)

            tname = extract_tablename(cls) or cls.name.lower()
            table_to_model[tname] = cls.name
            models[cls.name] = {"table": tname, "columns": cols, "fks": fks}
            file_to_models.setdefault(fname, []).append(cls.name)

    return models, file_to_models, table_to_model


# Build a Mermaid erDiagram block for the given list of model names.
def build_mermaid(section_models: list[str], models: dict, table_to_model: dict) -> str:
    edges = set()
    for m in section_models:
        src_entity = sanitize(m)
        for field_name, target_spec, is_pk in models[m]["fks"]:
            target_table = target_spec.split(".", 1)[0]
            target_model = table_to_model.get(target_table, target_table)
            tgt_entity = sanitize(target_model)
            # PK-backed FK (e.g. TeamPolicy.team_id) represents 1-to-0..1; others are 1-to-many
            rel = "||--o|" if is_pk and len([c for c in models[m]["columns"] if "PK" in c["keys"]]) == 1 else "||--o{"
            edges.add((tgt_entity, rel, src_entity, field_name))

    lines = ["erDiagram"]
    for left, rel, right, label in sorted(edges):
        lines.append(f"    {left} {rel} {right} : {sanitize(label)}")

    declared = {sanitize(m) for m in section_models}
    placeholders = {
        ent
        for left, _, right, _ in edges
        for ent in (left, right)
        if ent not in declared
    }

    for m in section_models:
        s_name = sanitize(m)
        lines.append(f"    {s_name} {{")
        for col in models[m]["columns"][:30]:
            suffix = f" {col['keys']}" if col["keys"] else ""
            lines.append(f"        {col['type']} {sanitize(col['name'])}{suffix}")
        if len(models[m]["columns"]) > 30:
            lines.append("        %% ... (truncated attributes)")
        lines.append("    }")

    for ph in sorted(placeholders):
        lines.append(f"    {ph} {{ }}")

    return "\n".join(lines)


# Generate per-file Mermaid Markdown diagrams and a combined HTML ERD viewer.
def main() -> None:
    models, file_to_models, table_to_model = parse_models(FILES)
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    sections = []
    for fname in sorted(file_to_models):
        section_models = file_to_models[fname]
        mermaid_block = build_mermaid(section_models, models, table_to_model)
        md_path = OUT_DIR / f"{fname}.md"
        md_path.write_text(
            f"# {fname} – Tomato AI Platform ER Diagram\n\n```mermaid\n{mermaid_block}\n```\n",
            encoding="utf-8",
        )
        sections.append((fname, mermaid_block, md_path, len(section_models)))

    toc_items = "\n".join(
        f'        <li><a href="#{fname.replace(".", "_")}">{fname} ({count} tables)</a></li>'
        for fname, _, _, count in sections
    )
    body_sections = "\n".join(
        f"""<div class="file" id="{fname.replace('.', '_')}">
  <h2>{fname}</h2>
  <div class="links"><a href="{md_path.name}">View Markdown ({md_path.name})</a></div>
  <div class="mermaid">
{mermaid_block}
  </div>
</div>"""
        for fname, mermaid_block, md_path, _ in sections
    )

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Tomato AI Platform – Entity Relationship Diagram</title>
  <style>
    body {{ font-family: -apple-system, Segoe UI, Roboto, Helvetica, Arial, sans-serif; margin: 24px; color: #172033; background: #f4f6fb; }}
    .wrap {{ max-width: 1400px; margin: 0 auto; background: #fff; padding: 28px; border-radius: 14px; border: 1px solid #e3e7f0; }}
    .toc a {{ text-decoration: none; color: #d93b2b; font-weight: 600; }}
    .file {{ margin-top: 28px; }}
    .mermaid {{ border: 1px solid #e3e7f0; border-radius: 12px; padding: 16px; background: #fff; overflow-x: auto; }}
    .meta {{ color: #647089; font-size: 14px; margin-bottom: 12px; }}
    .links {{ margin: 6px 0 14px; font-size: 13px; }}
    .links a {{ color: #d93b2b; text-decoration: none; font-weight: 600; }}
    hr {{ margin: 24px 0; border: none; border-top: 1px solid #e3e7f0; }}
  </style>
  <script src="https://cdn.jsdelivr.net/npm/mermaid/dist/mermaid.min.js"></script>
  <script>mermaid.initialize({{ startOnLoad: true, securityLevel: "loose", theme: "default" }});</script>
</head>
<body>
  <div class="wrap">
    <h1>Tomato AI Platform — Entity Relationship Diagram</h1>
    <div class="meta">Generated from SQLAlchemy ORM models in <code>app/db/models.py</code>.</div>
    <h3>Tables by File</h3>
    <div class="toc">
      <ul>
{toc_items}
      </ul>
    </div>
    <hr/>
{body_sections}
  </div>
</body>
</html>
"""
    OUT_HTML.write_text(html, encoding="utf-8")
    print(f"Generated {len(models)} models -> {OUT_HTML} and {OUT_DIR / 'models.py.md'}")


if __name__ == "__main__":
    main()
