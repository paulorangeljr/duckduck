"""
The old flat module names (``blendhouse.servicenow``, ``blendhouse.pushdown``…) still import: each one is the module
at its new place, the same object (``import blendhouse.servicenow`` is ``blendhouse.connectors.api.servicenow``), so
scripts, notebooks and configs written before the folders keep working. New code imports the new names.
"""

import importlib
import importlib.abc
import importlib.util
import sys

#: old name → where the module lives now
MOVED = {
    "blendhouse.servicenow": "blendhouse.connectors.api.servicenow",
    "blendhouse.rapid7": "blendhouse.connectors.api.insightvm",
    "blendhouse.axonius": "blendhouse.connectors.api.axonius",
    "blendhouse.sharepoint": "blendhouse.connectors.api.sharepoint",
    "blendhouse.nvd": "blendhouse.connectors.api.nvd",
    "blendhouse.restcountries": "blendhouse.connectors.api.restcountries",
    "blendhouse.airflow": "blendhouse.connectors.api.airflow",
    "blendhouse.glue": "blendhouse.connectors.lake.glue",
    "blendhouse.blob_storage": "blendhouse.connectors.lake.blob_storage",
    "blendhouse.lakehouse": "blendhouse.connectors.lake.lakehouse",
    "blendhouse.s3layout": "blendhouse.connectors.lake.s3layout",
    "blendhouse.database": "blendhouse.connectors.databases.sql",
    "blendhouse.adx": "blendhouse.connectors.databases.adx",
    "blendhouse.athena": "blendhouse.connectors.databases.athena",
    "blendhouse.local_files": "blendhouse.connectors.local.files",
    "blendhouse.python_source": "blendhouse.connectors.local.python_source",
    "blendhouse.registry": "blendhouse.connectors.registry",
    "blendhouse.azure_secrets": "blendhouse.secrets.azure",
    "blendhouse.kinds": "blendhouse.common.kinds",
    "blendhouse.logs": "blendhouse.common.logs",
    "blendhouse.progress": "blendhouse.common.progress",
    "blendhouse.pushdown": "blendhouse.common.pushdown",
    "blendhouse.retry": "blendhouse.common.retry",
    "blendhouse.slicing": "blendhouse.common.slicing",
    "blendhouse.sparkplan": "blendhouse.common.sparkplan",
}


class _Alias(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in MOVED:
            return importlib.util.spec_from_loader(fullname, self)
        return None

    def create_module(self, spec):
        return importlib.import_module(MOVED[spec.name])  # the module itself, under its old name too

    def exec_module(self, module):
        pass  # already executed at its new place


def install() -> None:
    if not any(isinstance(f, _Alias) for f in sys.meta_path):
        sys.meta_path.append(_Alias())
