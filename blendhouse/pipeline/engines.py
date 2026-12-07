"""
Engines run a pipeline's views and write its targets. Each one is small:
``define`` (make a view, kept — materialized — or not), ``query`` (a small
read in DuckDB SQL, written in the engine's dialect by sqlglot: the sip's
samples), ``columns``, ``write``, ``close``.

- ``duckdb`` (``DuckEngine``): views go through ``DuckAPI.sql`` — addresses,
  push-down, joins, everything ``duck.sql()`` does; a kept view is a DuckDB
  table. Writes Parquet (pyarrow: local, ``s3://``, ``gs://``, ``abfs://``…)
  or Delta (the ``deltalake`` package) to a path.
- ``spark`` (``SparkEngine``): views go through ``SparkReader.sql`` (the same
  planning, read by Spark); a kept view is a persisted DataFrame. Writes a
  path (``df.write``) or a catalog table (``saveAsTable`` / ``MERGE INTO``).
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from .sip import _filesystem, ident, literal
from .spec import PipelineError, Target

logger = logging.getLogger("blendhouse.pipeline")


def _is_data_file(path: str) -> bool:
    parts = path.replace("\\", "/").split("/")
    return not any(p.startswith(("_", ".")) for p in parts[-1:]) and not path.endswith((".crc", "$folder$"))


def _files_under(fs: Any, base: str) -> List[str]:
    import pyarrow.fs as pafs

    if fs.get_file_info(base).type == pafs.FileType.NotFound:
        return []
    return [i.path for i in fs.get_file_info(pafs.FileSelector(base, recursive=True))
            if i.type == pafs.FileType.File and _is_data_file(i.path)]


def _counting(reader: Any, counter: List[int]) -> Any:
    import pyarrow as pa

    def batches():
        for batch in reader:
            counter[0] += batch.num_rows
            yield batch
    return pa.RecordBatchReader.from_batches(reader.schema, batches())


def check_unique(engine: Any, view: str, key: List[str]) -> None:
    """A merge source with two rows for one key would update the target twice (or fail half-way): refused."""
    cols = ", ".join(ident(k) for k in key)
    dup = engine.query(f"SELECT {cols}, count(*) AS _n FROM {ident(view)} GROUP BY {cols} HAVING count(*) > 1 "
                       "LIMIT 3")
    if len(dup):
        examples = "; ".join(", ".join(f"{k}={r[k]}" for k in key) + f" ({r['_n']} rows)" for _, r in dup.iterrows())
        raise PipelineError(f"merge: {view} has more than one row for some keys ({examples}) — deduplicate it "
                            "(a _loaded_at column picks the newest by itself), or set \"unique\": false")


def _under(location: str, *parts: str) -> str:
    """A folder under a location — a local path or ``s3://…``."""
    if "://" in location:
        return "/".join([location.rstrip("/"), *parts])
    import os

    return os.path.join(location, *parts)


def _is_local(fs: Any) -> bool:
    import pyarrow.fs as pafs

    return isinstance(fs, pafs.LocalFileSystem)


def _quoted_path(path: str) -> str:
    return "'" + path.replace("'", "''") + "'"


#: bound the write so pyarrow never buffers a whole ~1M-row group in memory (the default): one group / file at
#: a time, streamed from DuckDB in batches of this size. Small enough for a 512 MB container, big enough that a
#: partitioned write doesn't make thousands of tiny files.
WRITE_ROWS_PER_GROUP = 20_000
WRITE_ROWS_PER_FILE = 1_000_000
READER_BATCH = 20_000


class DuckEngine:
    name = "duckdb"

    def __init__(self, duck: Any, batch_rows: Optional[int] = None, staging: Optional[str] = None,
                 resume: bool = True, resume_column: Optional[str] = None, load_columns: Any = (),
                 memory_limit: Optional[str] = None):
        """``batch_rows``: read every source that pages in batches of that many rows written to Parquet under
        ``staging`` (this run's folder), and keep kept views there too — memory holds a batch, never a table.
        ``resume`` / ``resume_column`` / ``load_columns``: how a failed attempt's batches are picked up
        (``blendhouse.common.batches``). ``memory_limit`` caps DuckDB's own buffers (joins, sorts, aggregates,
        the write) so they spill to ``temp_directory`` instead of growing without bound — set it on a container
        with a fixed budget (Lambda, Azure Functions): ``"512MB"``, ``"1GB"``."""
        self.duck = duck
        self.conn = duck.conn
        self._made: Dict[str, str] = {}  # name → "table" | "view"
        self.resuming = False  # set by the runner when this run is a failed run's next attempt
        self.notes: List[str] = []  # what each batched read did (staged / reused / resumed / restarted)
        self._owned_tmp: Optional[str] = None  # a temp spill folder this engine made (removed on close)
        self._reset_memory = False  # whether close() puts DuckDB's memory_limit back
        self.use_batches(batch_rows, staging, resume, resume_column, load_columns, memory_limit)

    def use_batches(self, batch_rows: Optional[int], staging: Optional[str], resume: bool = True,
                    resume_column: Optional[str] = None, load_columns: Any = (),
                    memory_limit: Optional[str] = None) -> None:
        import os
        import tempfile

        self.batch_rows = batch_rows
        self.staging = staging
        self.resume = resume
        self.resume_column = resume_column
        self.load_columns = tuple(load_columns or ())
        self.memory_limit = memory_limit
        self._spill: Optional[str] = None
        if batch_rows and not staging:
            raise PipelineError("batch_rows needs a staging folder for the batches")
        # When batching or capping memory, DuckDB must have somewhere local to spill joins, sorts, aggregates
        # and the write once it passes memory_limit (never the object store): the staging folder when it's
        # local, else a temp folder of this machine this engine makes and removes on close. On Lambda / Azure
        # Functions only /tmp is writable, which is what tempfile uses. Without either, DuckDB keeps its own
        # default temp (``.tmp``) — an ordinary in-memory run needs no spill folder of ours.
        if batch_rows or memory_limit:
            if staging and "://" not in staging:
                spill = os.path.join(staging, "duckdb_tmp")
            else:
                spill = tempfile.mkdtemp(prefix="blendhouse-spill-")
                self._owned_tmp = spill
            os.makedirs(spill, exist_ok=True)
            self._spill = spill if (batch_rows and staging and "://" in staging) else None
            try:
                self.conn.execute(f"SET temp_directory = {_quoted_path(spill)}")
            except Exception as exc:  # noqa: BLE001
                logger.debug("couldn't set DuckDB's temp_directory: %s", exc)
        if memory_limit:
            try:
                self.conn.execute(f"SET memory_limit = {_quoted_path(str(memory_limit))}")
                self._reset_memory = True
            except Exception as exc:  # noqa: BLE001
                logger.warning("couldn't set DuckDB's memory_limit to %r: %s", memory_limit, exc)

    def _drop(self, name: str) -> None:
        kind = self._made.pop(name, None)
        if kind == "registered":  # an Arrow dataset over the run's staged files
            self.conn.unregister(name)
        elif kind:
            self.conn.execute(f"DROP {'TABLE' if kind == 'table' else 'VIEW'} IF EXISTS {ident(name)}")

    def define(self, name: str, sql: str, keep: bool) -> None:
        if name in self.duck.functions:
            raise PipelineError(f"view {name} has the name of a registered table — DuckAPI would read the table "
                                "instead; rename the view")
        if self.batch_rows:
            import os

            from ..common import batches

            from . import sip

            spec = batches.Batching(self.batch_rows, _under(self.staging, "sources", name), resume=self.resume,
                                    column=self.resume_column, load_columns=self.load_columns,
                                    filesystem=sip._filesystem)  # s3://… with the lake's AWS account
            with batches.batching(spec):
                rel = self.duck.sql(sql)
            self.notes.extend(f"{name}: {n}" for n in spec.notes)
        else:
            rel = self.duck.sql(sql)
        self._drop(name)
        if keep and self.batch_rows:  # kept in the run's staging (local or s3://…), read back as a dataset
            import pyarrow.dataset as ds

            from . import sip

            fs, base = sip._filesystem(_under(self.staging, "views", name))
            rel.create_view("__blendhouse_pipeline_rel", replace=True)
            try:
                ds.write_dataset(self._reader("SELECT * FROM __blendhouse_pipeline_rel", [0]), base, filesystem=fs,
                                 format="parquet", basename_template="part-{i}.parquet",
                                 max_rows_per_group=WRITE_ROWS_PER_GROUP, max_rows_per_file=WRITE_ROWS_PER_FILE,
                                 existing_data_behavior="delete_matching")
            finally:
                self.conn.execute("DROP VIEW IF EXISTS __blendhouse_pipeline_rel")
            from ..common.batches import register_parquet

            files = _files_under(fs, base)
            register_parquet(self.conn, name, fs, files)  # native read_parquet for local, else a pyarrow dataset
            self._made[name] = "view" if _is_local(fs) else "registered"
        elif keep:
            rel.create_view("__blendhouse_pipeline_rel", replace=True)
            self.conn.execute(f"CREATE OR REPLACE TABLE {ident(name)} AS SELECT * FROM __blendhouse_pipeline_rel")
            self.conn.execute("DROP VIEW IF EXISTS __blendhouse_pipeline_rel")
            self._made[name] = "table"
        else:
            rel.create_view(name, replace=True)
            self._made[name] = "view"

    def query(self, sql: str):
        return self.conn.execute(sql).df()

    def columns(self, name: str) -> List[str]:
        return [d[0] for d in self.conn.execute(f"SELECT * FROM {ident(name)} LIMIT 0").description]

    def rows(self, name: str) -> Optional[int]:
        return int(self.conn.execute(f"SELECT count(*) FROM {ident(name)}").fetchone()[0])

    def arrow(self, name: str):
        result = self.conn.execute(f"SELECT * FROM {ident(name)}")
        return (getattr(result, "to_arrow_table", None) or result.fetch_arrow_table)()

    def schema(self, name: str):
        """The view's columns as Hive/Glue types (an all-NULL column marked so it can become anything)."""
        import pyarrow as pa

        from .catalogs import Column, arrow_to_hive, null_column

        result = self.conn.execute(f"SELECT * FROM {ident(name)} LIMIT 0")
        table = (getattr(result, "to_arrow_table", None) or result.fetch_arrow_table)()
        return [null_column(f.name) if pa.types.is_null(f.type) else Column(f.name, arrow_to_hive(f.type))
                for f in table.schema]

    def frame(self, sql: str):
        """A query of the user's (a notebook cell), through DuckAPI."""
        return self.duck.sql(sql).df()

    def _reader(self, sql: str, counter: List[int]):
        result = self.conn.execute(sql)
        reader = getattr(result, "to_arrow_reader", None) or result.fetch_record_batch  # the newer name first
        size = min(READER_BATCH, self.batch_rows) if self.batch_rows else READER_BATCH
        return _counting(reader(size), counter)

    def write(self, target: Target, key: List[str], run_id: str) -> Dict[str, Any]:
        if target.table:
            raise PipelineError(f"the duckdb engine writes to a path (s3://…, a folder): {target.table} is a catalog "
                                "table — give the target a 'path', or run the pipeline with \"engine\": \"spark\"")
        if target.format == "iceberg":
            raise PipelineError("the duckdb engine writes Parquet or Delta; Iceberg needs \"engine\": \"spark\"")
        if target.mode == "merge" and target.unique:
            check_unique(self, target.view, key)
        if target.format == "delta":
            return self._write_delta(target, key, run_id)
        return self._write_parquet(target, key, run_id)

    def _write_parquet(self, target: Target, key: List[str], run_id: str) -> Dict[str, Any]:
        import pyarrow.dataset as ds

        fs, base = _filesystem(target.path)
        base = base.rstrip("/")
        old = _files_under(fs, base) if target.mode in ("overwrite", "merge") else []
        if target.mode == "append" and self.resuming:
            # the failed attempt of this run may have written some of its files: they go, the new ones replace them
            mine = [f for f in _files_under(fs, base) if f.rsplit("/", 1)[-1].startswith(f"part-{run_id}-")]
            for f in mine:
                fs.delete_file(f)
            if mine:
                logger.info("  %s: %d file(s) the failed attempt of run %s had written are replaced", target.where,
                            len(mine), run_id)
        sql = f"SELECT * FROM {ident(target.view)}"
        if target.mode == "merge" and old:
            from ..common.batches import register_parquet

            register_parquet(self.conn, "__blendhouse_pipeline_old", fs, old, hive=bool(target.partition_by))
            same = " AND ".join(f"n.{ident(k)} IS NOT DISTINCT FROM o.{ident(k)}" for k in key)
            sql = (f"SELECT * FROM __blendhouse_pipeline_old o WHERE NOT EXISTS (SELECT 1 FROM {ident(target.view)} n "
                   f"WHERE {same}) UNION ALL BY NAME SELECT * FROM {ident(target.view)}")
        counter = [0]
        written: List[str] = []
        try:
            ds.write_dataset(
                self._reader(sql, counter), base, filesystem=fs, format="parquet",
                partitioning=target.partition_by or None, partitioning_flavor="hive" if target.partition_by else None,
                basename_template=f"part-{run_id}-{{i}}.parquet",
                max_rows_per_group=WRITE_ROWS_PER_GROUP, max_rows_per_file=WRITE_ROWS_PER_FILE,
                existing_data_behavior="delete_matching" if target.mode == "overwrite_partitions"
                else "overwrite_or_ignore",
                file_visitor=lambda f: written.append(f.path))
        finally:
            if target.mode == "merge" and old:
                self.conn.execute("DROP VIEW IF EXISTS __blendhouse_pipeline_old")
                try:
                    self.conn.unregister("__blendhouse_pipeline_old")
                except Exception:  # noqa: BLE001 — it was a native-read view, already dropped
                    pass
        removed = [f for f in old if f not in set(written)]
        for f in removed:  # overwrite / merge: the new files are in place, the old ones go
            fs.delete_file(f)
        if target.mode == "merge" and old:  # the whole table was rewritten: say both
            merged = self.conn.execute(f"SELECT count(*) FROM {ident(target.view)}").fetchone()[0]
            return {"rows": int(merged), "table_rows": counter[0], "files": len(written), "removed": len(removed),
                    "_files": written}
        return {"rows": counter[0], "files": len(written), "removed": len(removed), "_files": written}

    def _write_delta(self, target: Target, key: List[str], run_id: Optional[str] = None) -> Dict[str, Any]:
        try:
            from deltalake import DeltaTable, write_deltalake
            from deltalake.exceptions import TableNotFoundError
        except ImportError:
            raise PipelineError("writing Delta with the duckdb engine needs the deltalake package: "
                                "pip install deltalake") from None
        uri = target.path if "://" in target.path else _filesystem(target.path)[1]
        from .aws import current, delta_options, is_s3

        opts = {**(delta_options(current()) if is_s3(uri) else {}), **(target.storage_options or {})} or None
        schema_mode = {"evolve": "merge", "overwrite": "overwrite"}.get(target.schema)  # strict: as it is
        counter = [0]
        reader = self._reader(f"SELECT * FROM {ident(target.view)}", counter)
        if target.mode == "merge":
            try:
                table = DeltaTable(uri, storage_options=opts)
            except TableNotFoundError:
                write_deltalake(uri, reader, mode="append", partition_by=target.partition_by or None,
                                storage_options=opts)
                return {"rows": counter[0], "created": True}
            same = " AND ".join(f't."{k}" = s."{k}"' for k in key)
            stats = (table.merge(reader, predicate=same, source_alias="s", target_alias="t",
                                 merge_schema=target.schema == "evolve")
                     .when_matched_update_all().when_not_matched_insert_all().execute())
            return {"rows": counter[0], **{k: v for k, v in (stats or {}).items()
                                           if k in ("num_target_rows_inserted", "num_target_rows_updated")}}
        if target.mode == "overwrite_partitions":
            if not target.partition_by:
                raise PipelineError("overwrite_partitions replaces the partitions written: set 'partition_by'")
            cols = ", ".join(ident(c) for c in target.partition_by)
            parts = self.conn.execute(f"SELECT DISTINCT {cols} FROM {ident(target.view)}").fetchall()
            if not parts:
                return {"rows": 0}
            predicate = " OR ".join(
                "(" + " AND ".join(f'"{c}" = {v if isinstance(v, (int, float)) else literal(v)}'
                                   for c, v in zip(target.partition_by, p)) + ")" for p in parts)
            write_deltalake(uri, reader, mode="overwrite", predicate=predicate,
                            partition_by=target.partition_by, storage_options=opts,
                            schema_mode="merge" if schema_mode else None)
            return {"rows": counter[0], "partitions": len(parts)}
        if schema_mode == "overwrite" and target.mode != "overwrite":
            schema_mode = "merge"
        if (target.mode == "append" and self.resuming and run_id and "_run_id" in self.columns(target.view)):
            try:
                DeltaTable(uri, storage_options=opts)
            except TableNotFoundError:
                pass
            else:  # the failed attempt may have committed it: this run's rows are replaced, never added twice
                write_deltalake(uri, reader, mode="overwrite", predicate=f"_run_id = {literal(run_id)}",
                                partition_by=target.partition_by or None, storage_options=opts,
                                schema_mode="merge" if schema_mode else None)
                return {"rows": counter[0], "replaced_run": True}
        write_deltalake(uri, reader, mode=target.mode, partition_by=target.partition_by or None,
                        storage_options=opts, schema_mode=schema_mode)
        return {"rows": counter[0]}

    def close(self) -> None:
        for name in list(self._made):
            try:
                self._drop(name)
            except Exception:  # noqa: BLE001
                pass
        try:  # the run's staging / temp folder goes away after it: DuckDB's spill folder back to its own
            self.conn.execute("RESET temp_directory")
        except Exception:  # noqa: BLE001
            pass
        if self._reset_memory:
            try:
                self.conn.execute("RESET memory_limit")
            except Exception:  # noqa: BLE001
                pass
        import shutil

        for folder in (self._spill, self._owned_tmp):  # the s3 spill folder and any temp folder this engine made
            if folder:
                shutil.rmtree(folder, ignore_errors=True)


class SparkEngine:
    name = "spark"

    def __init__(self, spark: Any, duck: Any, reader: Any = None):
        if reader is None:
            from ..spark import SparkReader

            reader = SparkReader(spark, duck)
        self.spark = spark
        self.reader = reader
        self._kept: Dict[str, Any] = {}
        self._views: List[str] = []

    def define(self, name: str, sql: str, keep: bool) -> None:
        df = self.reader.sql(sql)
        old = self._kept.pop(name, None)
        if old is not None:
            old.unpersist()
        if keep:
            df = df.persist()
            self._kept[name] = df
        df.createOrReplaceTempView(name)
        if name not in self._views:
            self._views.append(name)

    def query(self, sql: str):
        from ..spark import spark_query

        text, helpers = spark_query(sql)
        df = self.spark.sql(text)
        return (df.drop(*helpers) if helpers else df).toPandas()

    def columns(self, name: str) -> List[str]:
        return list(self.spark.table(name).columns)

    def rows(self, name: str) -> Optional[int]:
        return None  # counting would run the view once more

    def frame(self, sql: str):
        return self.reader.sql(sql).toPandas()

    def arrow(self, name: str):
        df = self.spark.table(name)
        if hasattr(df, "toArrow"):  # Spark 4: Arrow batches straight to the driver
            return df.toArrow()
        import pyarrow as pa

        return pa.Table.from_pandas(df.toPandas(), preserve_index=False)

    def schema(self, name: str):
        from .catalogs import Column, null_column

        out = []
        for f in self.spark.table(name).schema.fields:
            t = f.dataType.simpleString()
            out.append(null_column(f.name) if t in ("void", "null") else Column(f.name, t))
        return out

    def _exists(self, target: Target) -> bool:
        if target.table:
            return bool(self.spark.catalog.tableExists(target.table))
        try:
            self.spark.read.format(target.format or "parquet").load(target.path).limit(0).collect()
            return True
        except Exception:  # noqa: BLE001 — no table there yet
            return False

    def write(self, target: Target, key: List[str], run_id: str) -> Dict[str, Any]:
        if target.mode == "merge" and target.unique:
            check_unique(self, target.view, key)
        df = self.spark.table(target.view)
        fmt = target.format or ("parquet" if target.path else None)
        if target.mode == "merge":
            if target.path and fmt not in ("delta", "iceberg"):
                raise PipelineError(f"merge into a path needs a table format (\"format\": \"delta\"), not {fmt}")
            if self._exists(target):
                where = f"delta.`{target.path}`" if target.path else target.table
                same = " AND ".join(f"t.`{k}` = s.`{k}`" for k in key)
                auto = "spark.databricks.delta.schema.autoMerge.enabled"
                before = self.spark.conf.get(auto, "false")
                if target.schema == "evolve":
                    self.spark.conf.set(auto, "true")  # new columns of the view join the Delta table
                try:
                    self.spark.sql(f"MERGE INTO {where} t USING `{target.view}` s ON {same} "
                                   "WHEN MATCHED THEN UPDATE SET * WHEN NOT MATCHED THEN INSERT *")
                finally:
                    self.spark.conf.set(auto, before)
                return {"merged": True}
            mode = "append"  # nothing to merge into yet: the first run creates it
        else:
            mode = target.mode
        writer = df.write.options(**target.storage_options)
        if fmt:
            writer = writer.format(fmt)
        if fmt == "delta" and target.schema == "evolve":
            writer = writer.option("mergeSchema", "true")
        if fmt == "delta" and target.schema == "overwrite":
            writer = writer.option("overwriteSchema", "true")
        if target.partition_by:
            writer = writer.partitionBy(*target.partition_by)
        if mode == "overwrite_partitions":
            writer = writer.option("partitionOverwriteMode", "dynamic")
            mode = "overwrite"
        writer = writer.mode(mode)
        if target.path:
            writer.save(target.path)
        else:
            writer.saveAsTable(target.table)
        return {}

    def close(self) -> None:
        for df in self._kept.values():
            try:
                df.unpersist()
            except Exception:  # noqa: BLE001
                pass
        for name in self._views:
            try:
                self.spark.catalog.dropTempView(name)
            except Exception:  # noqa: BLE001
                pass
        self._kept.clear()
        self._views.clear()


def make_engine(engine: str, duck: Any = None, spark: Any = None, **batching: Any):
    if engine == "spark":
        if spark is None:
            try:
                from pyspark.sql import SparkSession
            except ImportError:
                raise PipelineError("\"engine\": \"spark\" needs pyspark (pip install \"blendhouse[spark]\")") from None
            spark = SparkSession.getActiveSession() or SparkSession.builder.getOrCreate()
        return SparkEngine(spark, duck)
    return DuckEngine(duck, **batching)
