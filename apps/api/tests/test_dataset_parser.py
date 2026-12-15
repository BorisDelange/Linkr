import zipfile
from pathlib import Path

import duckdb
import pytest

from app.config import settings
from app.services.data import dataset_parser
from app.services.data.dataset_parser import convert_to_parquet, excel_sheet_names, parquet_schema, parse_blob, preview_blob
from app.services.data.file_reader import build_read_expr
from app.services.data.type_inference import (
    infer_column_type,
    is_missing_value,
    normalize_na_values,
)


# --- Type inference parity with apps/web/src/lib/dataset-utils.ts ---

def test_infer_number():
    assert infer_column_type(["1", "2.5", "-3", "1e4"]) == "number"


def test_infer_boolean_en_fr():
    assert infer_column_type(["yes", "no", "true", "false"]) == "boolean"
    assert infer_column_type(["oui", "non", "vrai", "faux"]) == "boolean"


def test_infer_boolean_beats_number_for_0_1():
    # 0/1 are valid booleans AND numbers; priority is boolean.
    assert infer_column_type(["0", "1", "1", "0"]) == "boolean"


def test_infer_date():
    assert infer_column_type(["2020-01-02", "2021-12-31"]) == "date"
    assert infer_column_type(["2020-01-02T10:30:00Z"]) == "date"


def test_infer_string_and_unknown():
    assert infer_column_type(["hello", "world", "42"]) == "string"
    assert infer_column_type([None, "", None]) == "unknown"


def test_infer_ignores_blanks():
    assert infer_column_type(["1", "", None, "2"]) == "number"


# --- NA handling (mirrors dataset-utils.test.ts) ---

def test_infer_number_with_na_tokens():
    assert infer_column_type(["NA", "NA", "13"]) == "number"


def test_infer_number_when_data_starts_after_long_na_run():
    assert infer_column_type(["NA"] * 19 + ["120.5"] * 41) == "number"


def test_infer_all_na_is_unknown():
    assert infer_column_type(["NA", "n/a", "NULL"]) == "unknown"


def test_infer_dash_and_dot_are_not_missing_by_default():
    assert infer_column_type(["-", "5"]) == "string"
    assert infer_column_type([".", "5"]) == "string"


def test_infer_custom_na_list():
    assert infer_column_type(["-", ".", "5", "7"], ["-", "."]) == "number"


def test_infer_empty_na_list_disables_detection():
    assert infer_column_type(["NA", "13"], []) == "string"


def test_infer_boolean_and_date_around_na():
    assert infer_column_type(["true", "NA", "false"]) == "boolean"
    assert infer_column_type(["2026-01-02", "NA", "2026-03-04"]) == "date"


def test_normalize_na_values_trims_and_lowercases():
    assert normalize_na_values([" MISSING ", "Void", "", "  "]) == {"missing", "void"}


def test_is_missing_value_matches_tokens_case_insensitively():
    na = normalize_na_values(None)
    assert is_missing_value("NA", na) is True
    assert is_missing_value(" n/a ", na) is True
    assert is_missing_value(None, na) is True
    assert is_missing_value("", na) is True
    assert is_missing_value("0", na) is False


def test_infer_scans_whole_column_not_just_head():
    # Regression: a column numeric for its first hundreds of rows but with an
    # alphanumeric code later (MIMIC itemids then ICD codes) must be `string`,
    # not `number` — a wrong `number` verdict broke the Parquet write and made
    # the whole import silently produce no columns.
    values = [str(200000 + i) for i in range(400)] + ["G894"]
    assert infer_column_type(values) == "string"


# --- End-to-end CSV parse ---

def _write(tmp_path, name, text) -> Path:
    p = tmp_path / name
    p.write_text(text)
    return p


def test_parse_csv_columns_rows_keyed_by_id(tmp_path):
    p = _write(tmp_path, "d.csv", "patient,value,flag\nA,3.5,yes\nB,7,no\n")
    columns, rows, count = parse_blob(p, "d.csv", {"hasHeader": True})

    assert [c["name"] for c in columns] == ["patient", "value", "flag"]
    # ids are deterministic name-slugs (col_<slug>), identical to the client util
    assert [c["id"] for c in columns] == ["col_patient", "col_value", "col_flag"]
    assert [c["type"] for c in columns] == ["string", "number", "boolean"]
    assert count == 2
    # rows are keyed by columnId, values coerced by inferred type
    assert rows[0] == {"col_patient": "A", "col_value": 3.5, "col_flag": True}
    assert rows[1] == {"col_patient": "B", "col_value": 7, "col_flag": False}


def test_parse_csv_custom_delimiter(tmp_path):
    p = _write(tmp_path, "d.csv", "a;b\n1;2\n3;4\n")
    columns, rows, count = parse_blob(p, "d.csv", {"delimiter": ";"})
    assert [c["name"] for c in columns] == ["a", "b"]
    assert count == 2
    assert rows[0]["col_a"] == 1


def test_csv_renamed_as_xlsx_gives_clear_error(tmp_path):
    # A CSV renamed to .xlsx is a common trap — expect a helpful ValueError,
    # not DuckDB's cryptic "Failed to open zip".
    import pytest

    p = _write(tmp_path, "fake.xlsx", "a,b\n1,2\n")
    with pytest.raises(ValueError, match="not a valid Excel"):
        parse_blob(p, "fake.xlsx", {})


def test_parse_empty_cell_is_none(tmp_path):
    p = _write(tmp_path, "d.csv", "a,b\nx,\n")
    columns, rows, _ = parse_blob(p, "d.csv", {})
    assert rows[0]["col_b"] is None


def test_parse_na_column_infers_number_and_nulls_cells(tmp_path):
    p = _write(tmp_path, "na.csv", "v\nNA\nNA\n13\n42\n")
    columns, rows, _ = parse_blob(p, "na.csv", {})
    assert columns[0]["type"] == "number"
    assert rows[0]["col_v"] is None
    assert rows[2]["col_v"] == 13


def test_preview_and_parse_agree_on_na_types(tmp_path):
    # preview_blob infers in SQL, parse_blob row-by-row: a disagreement would show
    # one type in the dialog and store another.
    body = "".join("NA\n" for _ in range(19)) + "".join(f"{100 + i}\n" for i in range(41))
    p = _write(tmp_path, "late.csv", "v\n" + body)
    preview = preview_blob(p, "late.csv", {})
    columns, _, _ = parse_blob(p, "late.csv", {})
    assert preview["columns"][0]["type"] == "number"
    assert columns[0]["type"] == preview["columns"][0]["type"]


def test_preview_and_parse_agree_on_custom_na_list(tmp_path):
    opts = {"naValues": ["-", "."]}
    p = _write(tmp_path, "sent.csv", "v\n-\n.\n5\n7\n")
    preview = preview_blob(p, "sent.csv", opts)
    columns, rows, _ = parse_blob(p, "sent.csv", opts)
    assert preview["columns"][0]["type"] == "number"
    assert columns[0]["type"] == "number"
    assert rows[0]["col_v"] is None


def test_na_token_with_quote_is_escaped(tmp_path):
    # NA tokens reach the SQL inference as literals; an apostrophe must not break it.
    opts = {"naValues": ["it's missing"]}
    p = _write(tmp_path, "q.csv", "v\nit's missing\n5\n")
    preview = preview_blob(p, "q.csv", opts)
    assert preview["columns"][0]["type"] == "number"


def test_parse_mixed_numeric_alnum_column_is_string(tmp_path):
    # The `concept_code` shape: leading numeric itemids then ICD codes. Whole-file
    # inference must type it `string` so the import doesn't fail on the Parquet cast.
    head = "".join(f"{200000 + i}\n" for i in range(300))
    p = _write(tmp_path, "codes.csv", "concept_code\n" + head + "G894\nC9754\n")
    columns, rows, count = parse_blob(p, "codes.csv", {})
    assert columns[0]["type"] == "string"
    assert count == 302
    assert rows[-1]["col_concept_code"] == "C9754"
    assert rows[-2]["col_concept_code"] == "G894"


# --- Server-side preview parity with the persisted parse ---

def test_preview_types_and_count_match_parse(tmp_path):
    csv = "a,b,c,d,e\n1,true,2020-01-01,foo,\n2,no,2020-06-15,bar,3\nX99,false,2021-12-31,baz,7\n"
    p = _write(tmp_path, "mix.csv", csv)
    prev = preview_blob(p, "mix.csv", None)
    columns, _rows, count = parse_blob(p, "mix.csv", None)

    prev_types = {c["name"]: c["type"] for c in prev["columns"]}
    parse_types = {c["name"]: c["type"] for c in columns}
    assert prev_types == parse_types
    assert prev["rowCount"] == count
    # ids/order also match so the dialog preview keys rows exactly like the import.
    assert [c["id"] for c in prev["columns"]] == [c["id"] for c in columns]


def test_preview_caps_rows_but_counts_all(tmp_path):
    body = "".join(f"{i},v{i}\n" for i in range(500))
    p = _write(tmp_path, "big.csv", "id,label\n" + body)
    prev = preview_blob(p, "big.csv", None)
    assert prev["rowCount"] == 500
    assert len(prev["preview"]) <= 50
    assert prev["preview"][0] == {"col_id": 0, "col_label": "v0"}


def test_preview_mixed_alnum_column_is_string(tmp_path):
    head = "".join(f"{200000 + i}\n" for i in range(300))
    p = _write(tmp_path, "codes.csv", "concept_code\n" + head + "G894\n")
    prev = preview_blob(p, "codes.csv", None)
    assert prev["columns"][0]["type"] == "string"


# --- Per-column type override (right-click "Treat as…") ---

def test_type_override_wins_over_inference(tmp_path):
    # id infers as number; force it to string. The forced type is applied and the
    # value is kept as text (not coerced to a float).
    p = _write(tmp_path, "d.csv", "id,label\n1,a\n2,b\n")
    opts = {"columnTypes": {"col_id": "string"}}
    columns, rows, _ = parse_blob(p, "d.csv", opts)
    by_name = {c["name"]: c["type"] for c in columns}
    assert by_name["id"] == "string"
    assert rows[0]["col_id"] == "1"


def test_preview_type_override_matches_parse(tmp_path):
    p = _write(tmp_path, "d.csv", "id,label\n1,a\n2,b\n")
    opts = {"columnTypes": {"col_id": "string"}}
    prev = preview_blob(p, "d.csv", opts)
    assert {c["name"]: c["type"] for c in prev["columns"]}["id"] == "string"


def test_invalid_type_override_ignored(tmp_path):
    p = _write(tmp_path, "d.csv", "id\n1\n2\n")
    columns, _, _ = parse_blob(p, "d.csv", {"columnTypes": {"col_id": "bogus"}})
    # Falls back to inference (number), never trusts an unknown type string.
    assert columns[0]["type"] == "number"


def test_parquet_schema_no_row_materialization(tmp_path):
    # parquet_schema must return columns + count from metadata WITHOUT reading
    # rows (so a multi-GB parquet lists instantly). Types map from the parquet's
    # own schema, ids stay col_<slug>, and the count matches the real row count.
    import duckdb

    path = tmp_path / "d.parquet"
    con = duckdb.connect()
    con.execute("CREATE TABLE t(person_id INTEGER, label VARCHAR, ok BOOLEAN, d DATE)")
    con.execute("INSERT INTO t VALUES (1, 'a', true, DATE '2020-01-01'), (2, 'b', false, DATE '2020-02-01')")
    con.execute(f"COPY t TO '{path.as_posix()}' (FORMAT PARQUET)")
    con.close()

    columns, row_count = parquet_schema(path)
    assert row_count == 2
    by_id = {c["id"]: c["type"] for c in columns}
    assert by_id == {
        "col_person_id": "number",
        "col_label": "string",
        "col_ok": "boolean",
        "col_d": "date",
    }
    assert [c["order"] for c in columns] == [0, 1, 2, 3]


# --- convert_to_parquet: the SQL-only import path must equal the Python one ----

def _python_cache(path, name, opts, tmp_path):
    from app.services.data import dataset_rows

    columns, rows, count = parse_blob(path, name, opts)
    out = dataset_rows.write_parquet(rows, columns, dir=tmp_path / "py")
    return columns, count, duckdb.sql(f"SELECT * FROM read_parquet('{out}')").fetchall()


@pytest.mark.parametrize("opts", [
    {},
    {"naValues": ["-", "missing"]},
    {"columnTypes": {"col_flag": "string", "col_n": "string"}},
    {"delimiter": ";"},
])
def test_convert_to_parquet_matches_python_path(tmp_path, opts):
    sep = opts.get("delimiter", ",")
    lines = [
        ["id", "n", "flag", "when", "label", "empty"],
        ["1", " 3.5", "oui", "2024-01-02", "  padded ", ""],
        ["2", "na", "Non", "2024-01-03 10:00", "-", ""],
        ["3", "1e3", "\ttrue", "", "missing", ""],
        ["4", "", "f", "2024-02-30", "x;y" if sep == "," else "x,y", ""],
    ]
    p = tmp_path / "mix.csv"
    p.write_text("\n".join(sep.join(r) for r in lines) + "\n")
    dest = tmp_path / "sql.parquet"

    columns, count = convert_to_parquet(p, "mix.csv", opts, dest)
    py_columns, py_count, py_rows = _python_cache(p, "mix.csv", opts, tmp_path)

    assert columns == py_columns
    assert count == py_count == 4
    assert duckdb.sql(f"SELECT * FROM read_parquet('{dest}')").fetchall() == py_rows


def test_infer_types_sql_without_headers_still_counts_rows():
    con = duckdb.connect()
    assert dataset_parser._infer_types_sql(con, "range(3)", []) == ([], 3)
    # DuckDB 2 blocks a connection whose last result was not read to the end.
    assert con.execute("SELECT 1").fetchall() == [(1,)]


def test_preview_native_parquet_keeps_timestamps(tmp_path):
    p = tmp_path / "events.parquet"
    duckdb.sql(
        "COPY (SELECT 1 AS id, TIMESTAMPTZ '2024-01-02 10:00:00+00' AS at, 'a' AS label) "
        f"TO '{p}' (FORMAT PARQUET)"
    )
    prev = preview_blob(p, "events.parquet", {})
    assert {c["name"]: c["type"] for c in prev["columns"]} == {
        "id": "number", "at": "date", "label": "string",
    }
    assert prev["rowCount"] == 1 and len(prev["preview"]) == 1


# --- Bounded xlsx decompression ---

def _xlsx(path: Path, workbook: bytes, **extra: bytes) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", workbook)
        for name, data in extra.items():
            zf.writestr(f"xl/{name}.xml", data)
    return path


def test_excel_sheet_names_reads_a_normal_workbook(tmp_path):
    p = _xlsx(tmp_path / "ok.xlsx", b'<workbook><sheets><sheet name="One"/><sheet name="Two"/></sheets></workbook>')
    assert excel_sheet_names(p) == ["One", "Two"]


def test_excel_sheet_names_never_inflates_past_its_bound(tmp_path, monkeypatch):
    p = _xlsx(tmp_path / "big.xlsx", b"<workbook>" + b" " * (2 * 1024 * 1024) + b"</workbook>")
    monkeypatch.setattr(dataset_parser, "EXCEL_WORKBOOK_MAX_BYTES", 1024 * 1024)
    parsed = []
    monkeypatch.setattr(dataset_parser.ET, "parse", lambda *a, **k: parsed.append(a))
    monkeypatch.setattr(dataset_parser.ET, "fromstring", lambda *a, **k: parsed.append(a))
    assert excel_sheet_names(p) == []
    assert parsed == []


def test_reading_an_xlsx_is_refused_when_it_declares_more_than_the_bound(tmp_path, monkeypatch):
    p = _xlsx(
        tmp_path / "big.xlsx",
        b'<workbook><sheets><sheet name="One"/></sheets></workbook>',
        sharedStrings=b" " * (3 * 1024 * 1024),
    )
    monkeypatch.setattr(settings, "max_excel_inflated_mb", 1)
    con = duckdb.connect()
    try:
        with pytest.raises(ValueError, match="too large"):
            build_read_expr(con, str(p), "big.xlsx", {})
    finally:
        con.close()
