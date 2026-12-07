"""
Azure Blob Storage / ADLS Gen2 connector for use with DuckAPI.

Reads Parquet/CSV/JSON/Delta/Iceberg files directly from Azure Blob
Storage through DuckDB's own ``azure`` extension (``az://`` protocol) —
same "scan natively in DuckDB, return a DataFrame" approach as the
``glue`` connector (see ``blendhouse/lakehouse.py``).

Usage convention
-----------------
``container``/``path`` are structural (they build the ``az://`` URL) —
inline only::

    SELECT * FROM blob_table(container='data', path='events/2024/*.parquet')
     WHERE event_type = 'click' LIMIT 100

Column filters in ``WHERE`` aren't pushed down to the blob read itself —
DuckDB applies them on the scanned result, same as any push-down
parameter a wrapper doesn't recognize.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from .lakehouse import LakehouseConnection
from ...common.pushdown import Condition, sortable
from ...common.sparkplan import SparkSource, spark_plan
from ...common.idempotency import checkpoint


class BlobStorage:
    """
    Reads files from Azure Blob Storage / ADLS Gen2 via DuckDB.

    Parameters
    ----------
    account_name : str, optional
        Storage account name — used with ``PROVIDER credential_chain``
        (Azure CLI login, managed identity, environment credentials).
        Required unless ``connection_string`` is given.
    connection_string : str, optional
        A full Azure Storage connection string — takes precedence over
        ``account_name``/credential-chain auth when given.
    """

    #: what a failed batched pipeline read does next (blendhouse.common.idempotency)
    IDEMPOTENCY = checkpoint("DuckDB sorts the scan and filters col > value inside it — name a column that only grows")

    #: ``where`` goes into the DuckDB scan (``conditions_to_sql``), join key values included
    WHERE_OPS = frozenset({"eq", "like", "ilike", "gt", "gte", "lt", "lte", "in"})

    def __init__(
        self,
        account_name: Optional[str] = None,
        connection_string: Optional[str] = None,
    ):
        self._lake = LakehouseConnection()
        self._lake.ensure_extension("azure")
        found = re.search(r"AccountName=([^;]+)", connection_string or "")
        #: the storage account (from the connection string when that's how it signs in) — Spark's abfss:// URLs
        self.account_name = account_name or (found.group(1) if found else None)

        if connection_string:
            secret_sql = (
                "CREATE OR REPLACE SECRET blendhouse_azure_blob (TYPE AZURE, "
                f"CONNECTION_STRING '{connection_string}')"
            )
        else:
            if not account_name:
                raise ValueError(
                    "BlobStorage requires either connection_string or "
                    "account_name (for credential_chain auth)."
                )
            secret_sql = (
                "CREATE OR REPLACE SECRET blendhouse_azure_blob (TYPE AZURE, "
                f"PROVIDER CREDENTIAL_CHAIN, ACCOUNT_NAME '{account_name}')"
            )
        self._lake.create_secret(secret_sql)

    @classmethod
    def from_secret(cls, secret: Dict[str, Any], **overrides) -> "BlobStorage":
        """
        Builds BlobStorage from a credentials dict. Expects either
        ``connection_string`` or ``account_name``.
        """
        return cls(
            account_name=overrides.pop("account_name", None) or secret.get("account_name"),
            connection_string=(
                overrides.pop("connection_string", None) or secret.get("connection_string")
            ),
            **overrides,
        )

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def _spark_table(self, container: str, path: str, format: str = "parquet") -> SparkSource:
        """``abfss://container@account.dfs.core.windows.net/path`` — Spark signs in with its own Azure settings."""
        if not self.account_name:
            raise ValueError("the storage account isn't known (no account_name / AccountName=)")
        url = f"abfss://{container}@{self.account_name}.dfs.core.windows.net/{path.lstrip('/')}"
        options = {"header": "true", "inferSchema": "true"} if format == "csv" else {}
        return SparkSource(format, path=url, options=options)

    def _scan_expression(self, container: str, path: str, format: str) -> str:
        full_path = f"az://{container}/{path.lstrip('/')}"
        if format == "parquet":
            return f"read_parquet('{full_path}')"
        if format == "csv":
            return f"read_csv('{full_path}')"
        if format == "json":
            return f"read_json('{full_path}')"
        if format == "delta":
            self._lake.ensure_extension("delta")
            return f"delta_scan('{full_path}')"
        if format == "iceberg":
            self._lake.ensure_extension("iceberg")
            return f"iceberg_scan('{full_path}')"
        raise ValueError(
            f"Unsupported format '{format}'. Use parquet, csv, json, delta, or iceberg."
        )

    @spark_plan("native", source="_spark_table", why="files on ADLS / Blob Storage Spark reads directly")
    @sortable(exact=True)
    def table(
        self,
        container: str,
        path: str,
        format: str = "parquet",
        where: Optional[List[Condition]] = None,
        order_by: Optional[List[Tuple[str, bool]]] = None,
        limit: Optional[int] = None,
    ) -> pd.DataFrame:
        """
        Reads files from a container.

        Parameters
        ----------
        container : str
            Structural — the blob container (or ADLS Gen2 filesystem) name.
        path : str
            Structural — path/glob within the container, e.g.
            ``"events/2024/*.parquet"`` or ``"delta_table"`` for a Delta
            table's root.
        format : {"parquet", "csv", "json", "delta", "iceberg"}
            Default ``"parquet"``.
        where : list[Condition], optional
            Filled by DuckAPI's push-down with the query's ``WHERE``
            conditions; they run inside the DuckDB scan itself (Parquet
            row-group/file pruning), so non-matching rows never reach Python.
        limit : int, optional
            Applied via DuckDB's own ``LIMIT`` on the scan.
        order_by : list of (column, descending), optional
            ``ORDER BY … NULLS LAST`` inside the DuckDB scan, with the
            ``limit``: a query's top N is read as such (``@sortable(exact=True)``).
        """
        scan_expr = self._scan_expression(container, path, format)
        return self._lake.scan(scan_expr, limit=limit, where=where, order_by=order_by)

    # ------------------------------------------------------------------
    # Streaming (iter_*) — for use with DuckAPI.stream()
    # ------------------------------------------------------------------

    @sortable(exact=True)
    def iter_table(
        self,
        container: str,
        path: str,
        format: str = "parquet",
        where: Optional[List[Condition]] = None,
        order_by: Optional[List[Tuple[str, bool]]] = None,
        chunksize: int = 100_000,
    ):
        """
        Yields up to ``chunksize`` rows at a time, as DuckDB streams the scan
        (``LakehouseConnection.scan_batches``) — the data is never whole in
        memory. ``order_by`` sorts the whole scan.
        """
        scan_expr = self._scan_expression(container, path, format)
        yield from self._lake.scan_batches(scan_expr, where=where, order_by=order_by, chunksize=chunksize)
