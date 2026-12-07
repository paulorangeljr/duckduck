"""The package's folders, and the flat names from before them still importing as the same modules."""

import importlib
import os

import blendhouse
from blendhouse._moved import MOVED

PACKAGE = os.path.dirname(blendhouse.__file__)


def test_every_old_name_is_the_module_at_its_new_place():
    for old, new in MOVED.items():
        assert importlib.import_module(old) is importlib.import_module(new), old
        assert not os.path.exists(os.path.join(PACKAGE, old.split(".", 1)[1] + ".py")), f"{old} left behind"


def test_old_style_imports_and_attributes_keep_working():
    from blendhouse.pushdown import Condition
    from blendhouse.secrets import AzureKeyVaultSecrets, SecretsManager  # noqa: F401
    from blendhouse.servicenow import ServiceNow

    assert Condition is blendhouse.common.pushdown.Condition and ServiceNow is blendhouse.ServiceNow
    assert blendhouse.progress is importlib.import_module("blendhouse.common.progress")


def test_connectors_sit_in_a_folder_by_kind():
    kinds = {k: sorted(f[:-3] for f in os.listdir(os.path.join(PACKAGE, "connectors", k))
                       if f.endswith(".py") and f != "__init__.py") for k in ("api", "lake", "databases", "local")}
    assert kinds == {
        "api": ["airflow", "axonius", "insightvm", "nvd", "okta", "restcountries", "servicenow", "sharepoint"],
        "lake": ["blob_storage", "glue", "lakehouse", "s3layout"],
        "databases": ["adx", "athena", "sql"],
        "local": ["files", "python_source"],
    }
    from blendhouse.connectors.registry import SERVICE_REGISTRY

    for name, spec in SERVICE_REGISTRY.items():  # every registered connector lives under connectors/
        owner = getattr(spec.factory, "__self__", spec.factory)
        assert owner.__module__.startswith("blendhouse.connectors."), (name, owner.__module__)
