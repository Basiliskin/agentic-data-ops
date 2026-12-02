import hashlib
import json
import posixpath

from adops.domain.environment import DuckDbConnection, WarehouseConnection

CREDENTIAL_FIELDS = {"user", "password_env"}


def warehouse_identity(warehouse: WarehouseConnection) -> str:
    """Hash of where a Warehouse is, free of secrets, so credential changes keep it.

    A DuckDB path is hashed as written, not resolved: a Server release moves the Project folder,
    which must not look like a Warehouse Switch.
    """
    payload = warehouse.model_dump(mode="json", exclude=CREDENTIAL_FIELDS)
    if isinstance(warehouse, DuckDbConnection):
        payload["path"] = posixpath.normpath(warehouse.path)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()
