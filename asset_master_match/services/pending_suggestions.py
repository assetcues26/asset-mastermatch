"""Pending generated masters, stored until the customer approves them into Pinecone.

Dev and prod share one storage account. They must not share rows.
The table name is chosen only from ``APP_ENV`` (``dev`` or ``prod``).
A missing or mismatched environment turns the feature off instead of writing.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from asset_master_match.core.product_key import canonical_product_key
from asset_master_match.services.billing_ledger import record as record_billing
from asset_master_match.utils.helpers import normalize_hierarchy_label

DEV_TABLE = "PendingSuggestionsDev"
PROD_TABLE = "PendingSuggestionsProd"
_TABLE_BY_ENV = {"dev": DEV_TABLE, "prod": PROD_TABLE}

_lock_guard = threading.Lock()
_key_locks: dict[str, threading.Lock] = {}
_store: PendingStore | None = None
_store_ready = False


@dataclass(frozen=True)
class SuggestionKey:
    customer_id: int
    asset_class_id: int
    category_id: int | None
    category: str
    product_key: str

    @property
    def token(self) -> str:
        category_id = self.category_id if self.category_id is not None else 0
        category = normalize_hierarchy_label(self.category)
        return (
            f"{self.customer_id}|{self.asset_class_id}|{category_id}|{category}|{self.product_key}"
        )

    @property
    def row_key(self) -> str:
        return hashlib.sha256(self.token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class PendingSuggestion:
    make_model: str
    model: str | None
    model_generated: str
    sub_category: str | None
    sub_generated: str
    category: str | None
    category_id: int | None
    sub_category_id: int | None = None


class PendingStore(Protocol):
    def get_or_create(
        self,
        key: SuggestionKey,
        factory: Callable[[], PendingSuggestion],
    ) -> PendingSuggestion:
        """Return the saved suggestion, creating it once when missing."""


def make_suggestion_key(
    *,
    customer_id: int | None,
    asset_class_id: int | None,
    category_id: int | None,
    category: str | None,
    asset_name: str,
) -> SuggestionKey | None:
    product_key = canonical_product_key(asset_name)
    if customer_id is None or asset_class_id is None or not product_key:
        return None
    return SuggestionKey(
        customer_id=customer_id,
        asset_class_id=asset_class_id,
        category_id=category_id,
        category=category or "",
        product_key=product_key,
    )


def table_name_for_env(app_env: str) -> str:
    """Map an environment to its own table. Any other value is rejected."""
    name = _TABLE_BY_ENV.get(app_env.strip().lower())
    if name is None:
        raise ValueError("APP_ENV must be dev or prod")
    return name


def env_matches_site(app_env: str, site_name: str | None) -> bool:
    """Prod sites may use only the prod table. Dev sites may use only the dev table."""
    site = (site_name or "").strip().lower()
    env = app_env.strip().lower()
    if not site:
        return True
    if "prod" in site:
        return env == "prod"
    if "dev" in site:
        return env == "dev"
    return False


def _lock_for(token: str) -> threading.Lock:
    with _lock_guard:
        lock = _key_locks.get(token)
        if lock is None:
            lock = threading.Lock()
            _key_locks[token] = lock
        return lock


class DisabledPendingStore:
    """No shared table. Each call generates its own text and nothing is saved."""

    def get_or_create(
        self,
        key: SuggestionKey,
        factory: Callable[[], PendingSuggestion],
    ) -> PendingSuggestion:
        del key
        return factory()


class MemoryPendingStore:
    """In-process table. Tests use one store; dev and prod tests use two."""

    def __init__(self, *, table_name: str = DEV_TABLE) -> None:
        self.table_name = table_name
        self.rows: dict[str, PendingSuggestion] = {}
        self._guard = threading.Lock()

    def get_or_create(
        self,
        key: SuggestionKey,
        factory: Callable[[], PendingSuggestion],
    ) -> PendingSuggestion:
        with _lock_for(f"{self.table_name}|{key.token}"):
            with self._guard:
                found = self.rows.get(key.token)
                if found is not None:
                    return found
            created = factory()
            with self._guard:
                winner = self.rows.get(key.token)
                if winner is not None:
                    return winner
                self.rows[key.token] = created
                return created


class AzureTablePendingStore:
    """One Azure table. The table name comes from the environment, never from the caller."""

    def __init__(self, connection_string: str, app_env: str) -> None:
        self.app_env = app_env.strip().lower()
        self.table_name = table_name_for_env(self.app_env)
        self._connection_string = connection_string
        self._table: Any = None
        self._table_guard = threading.Lock()

    def get_or_create(
        self,
        key: SuggestionKey,
        factory: Callable[[], PendingSuggestion],
    ) -> PendingSuggestion:
        with _lock_for(f"{self.table_name}|{key.token}"):
            found = self._read(key)
            if found is not None:
                return found
            created = factory()
            try:
                self._insert(key, created)
            except Exception as exc:
                if _is_exists_error(exc):
                    winner = self._read(key)
                    if winner is not None:
                        return winner
                logging.exception(
                    "Pending suggestion write failed table=%s customer=%s",
                    self.table_name,
                    key.customer_id,
                )
            return created

    def _client(self) -> Any:
        if self._table is not None:
            return self._table
        with self._table_guard:
            if self._table is None:
                from azure.data.tables import TableServiceClient

                service = TableServiceClient.from_connection_string(self._connection_string)
                service.create_table_if_not_exists(self.table_name)
                self._table = service.get_table_client(self.table_name)
        return self._table

    def _read(self, key: SuggestionKey) -> PendingSuggestion | None:
        try:
            entity = self._client().get_entity(
                partition_key=str(key.customer_id),
                row_key=key.row_key,
            )
            record_billing(component="table", op="read", outcome="hit")
        except Exception as exc:
            if _is_missing_error(exc):
                record_billing(component="table", op="read", outcome="miss")
                return None
            record_billing(component="table", op="read", outcome="error")
            logging.exception(
                "Pending suggestion read failed table=%s customer=%s",
                self.table_name,
                key.customer_id,
            )
            return None
        if str(entity.get("Env") or "") != self.app_env:
            logging.error(
                "Pending suggestion env mismatch table=%s env=%s",
                self.table_name,
                entity.get("Env"),
            )
            return None
        category_id = entity.get("CategoryId")
        category_id = int(category_id) if isinstance(category_id, int) and category_id else None
        sub_category_id = entity.get("SubCategoryId")
        sub_category_id = (
            int(sub_category_id) if isinstance(sub_category_id, int) and sub_category_id else None
        )
        model = entity.get("Model") or None
        sub = entity.get("SubCategory") or None
        return PendingSuggestion(
            make_model=str(entity.get("MakeModel") or ""),
            model=str(model) if model else None,
            model_generated=str(entity.get("ModelGenerated") or "N"),
            sub_category=str(sub) if sub else None,
            sub_generated=str(entity.get("SubGenerated") or "N"),
            category=str(entity.get("Category") or "") or None,
            category_id=category_id,
            sub_category_id=sub_category_id,
        )

    def _insert(self, key: SuggestionKey, suggestion: PendingSuggestion) -> None:
        try:
            self._write_entity(key, suggestion)
            record_billing(component="table", op="write", outcome="created")
        except Exception:
            record_billing(component="table", op="write", outcome="error")
            raise

    def _write_entity(self, key: SuggestionKey, suggestion: PendingSuggestion) -> None:
        self._client().create_entity(
            {
                "PartitionKey": str(key.customer_id),
                "RowKey": key.row_key,
                "Env": self.app_env,
                "ProductKey": key.product_key,
                "AssetClassId": key.asset_class_id,
                "CategoryId": key.category_id or 0,
                "Category": suggestion.category or "",
                "MakeModel": suggestion.make_model,
                "Model": suggestion.model or "",
                "ModelGenerated": suggestion.model_generated,
                "SubCategory": suggestion.sub_category or "",
                "SubCategoryId": suggestion.sub_category_id or 0,
                "SubGenerated": suggestion.sub_generated,
            }
        )


def _is_missing_error(exc: Exception) -> bool:
    try:
        from azure.core.exceptions import ResourceNotFoundError
    except ImportError:
        ResourceNotFoundError = ()  # type: ignore[misc, assignment]
    name = type(exc).__name__
    return isinstance(exc, ResourceNotFoundError) or name == "ResourceNotFoundError"


def _is_exists_error(exc: Exception) -> bool:
    try:
        from azure.core.exceptions import ResourceExistsError
    except ImportError:
        ResourceExistsError = ()  # type: ignore[misc, assignment]
    name = type(exc).__name__
    return isinstance(exc, ResourceExistsError) or name == "ResourceExistsError"


def _storage_connection() -> str:
    # Azure names this setting AzureWebJobsStorage. Linux hosts may surface it in either case.
    for name in ("AzureWebJobsStorage", "AZUREWEBJOBSSTORAGE"):  # noqa: SIM112
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def build_pending_store_from_env() -> PendingStore:
    """Open the env's own table, or disable the feature when that is not safe."""
    app_env = os.getenv("APP_ENV", "").strip().lower()
    if app_env not in _TABLE_BY_ENV:
        logging.info("Pending suggestions off: APP_ENV must be dev or prod")
        return DisabledPendingStore()
    site = os.getenv("WEBSITE_SITE_NAME")
    if not env_matches_site(app_env, site):
        logging.error(
            "Pending suggestions off: APP_ENV=%s does not match site %s",
            app_env,
            site,
        )
        return DisabledPendingStore()
    connection = _storage_connection()
    if not connection:
        logging.info("Pending suggestions off: AzureWebJobsStorage is missing")
        return DisabledPendingStore()
    logging.info("Pending suggestions table=%s", table_name_for_env(app_env))
    return AzureTablePendingStore(connection, app_env)


def get_pending_store() -> PendingStore:
    global _store, _store_ready
    if not _store_ready:
        _store = build_pending_store_from_env()
        _store_ready = True
    assert _store is not None
    return _store


def set_pending_store(store: PendingStore | None) -> None:
    """Test hook. ``None`` clears the cached store so the next read uses the environment."""
    global _store, _store_ready
    _store = store
    _store_ready = store is not None
