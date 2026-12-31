"""Reproduce the RE2 grouped-holdout publisher's telemetry content hashes."""

import hashlib
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from app.core.single_pass import canonical

DATA_FILES = ("metrics.parquet", "logs.parquet", "traces.parquet", "inject_time.txt")


def _digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def clean_type(kind):
    if pa.types.is_struct(kind):
        return pa.struct([clean_field(field) for field in kind])
    if pa.types.is_list(kind):
        return pa.list_(clean_field(kind.value_field))
    if pa.types.is_large_list(kind):
        return pa.large_list(clean_field(kind.value_field))
    if pa.types.is_fixed_size_list(kind):
        return pa.list_(clean_field(kind.value_field), kind.list_size)
    if pa.types.is_map(kind):
        return pa.map_(
            clean_field(kind.key_field), clean_field(kind.item_field), keys_sorted=kind.keys_sorted
        )
    if pa.types.is_dictionary(kind):
        return pa.dictionary(kind.index_type, clean_type(kind.value_type), ordered=kind.ordered)
    return kind


def clean_field(field):
    return pa.field(field.name, clean_type(field.type), nullable=field.nullable)


def clean_table(table):
    return table.cast(pa.schema([clean_field(field) for field in table.schema]))


def content_fingerprint(directory):
    """Hash values independently of aliases, column order and Parquet metadata."""
    root = Path(directory).resolve(strict=True)
    values = {}
    for name in DATA_FILES:
        path = root / name
        if not path.exists():
            if name in ("metrics.parquet", "inject_time.txt"):
                raise ValueError("missing_required_telemetry")
            continue
        path = path.resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("unsafe_telemetry_path")
        if name.endswith(".parquet"):
            table = pq.read_table(path)
            table = clean_table(table.select(sorted(table.column_names)).combine_chunks())
            sink = pa.BufferOutputStream()
            with pa.ipc.new_stream(sink, table.schema) as writer:
                writer.write_table(table)
            values[name] = hashlib.sha256(sink.getvalue()).hexdigest()
        else:
            values[name] = _digest(int(path.read_text("utf-8").strip()))
    return _digest(values)
