"""Resolve `op://vault/item/field` URIs against the homelab 1Password Connect.

We talk HTTP to the existing op-connect LXC (CTID 306, default
http://192.168.1.109:8080). No `op` CLI is bundled in the container.

The connection details come from env:
  OP_CONNECT_HOST   e.g. http://192.168.1.109:8080
  OP_CONNECT_TOKEN  bearer token for the Connect API

For local dev / tests where Connect isn't reachable, set
  JAF_SECRET_PASSTHROUGH=1
and the resolver will treat any `op://vault/item/field` URI as a literal
plus look in `JAF_SECRET_OVERRIDES` (JSON dict). This is an escape hatch
for local thin-slice testing only.
"""

from __future__ import annotations

import json
import os
from urllib.parse import quote

import httpx

from .logging_setup import get_logger

log = get_logger(__name__)


class SecretError(Exception):
    pass


class SecretResolver:
    """Lazy, cached resolver for op:// URIs."""

    def __init__(
        self,
        host: str | None = None,
        token: str | None = None,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._host = host or os.environ.get("OP_CONNECT_HOST", "")
        self._token = token or os.environ.get("OP_CONNECT_TOKEN", "")
        self._client = client
        self._cache: dict[str, str] = {}
        self._passthrough = os.environ.get("JAF_SECRET_PASSTHROUGH") == "1"
        if self._passthrough:
            overrides = os.environ.get("JAF_SECRET_OVERRIDES", "{}")
            try:
                self._overrides: dict[str, str] = json.loads(overrides)
            except json.JSONDecodeError as exc:
                raise SecretError(f"invalid JAF_SECRET_OVERRIDES JSON: {exc}") from exc
        else:
            self._overrides = {}

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=10.0,
                headers={"Authorization": f"Bearer {self._token}"},
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def resolve(self, uri: str) -> str:
        if not uri.startswith("op://"):
            raise SecretError(f"not an op:// URI: {uri!r}")
        if uri in self._cache:
            return self._cache[uri]

        if self._passthrough:
            if uri not in self._overrides:
                raise SecretError(
                    f"passthrough mode: no override for {uri!r} "
                    "(set JAF_SECRET_OVERRIDES='{...}')"
                )
            value = self._overrides[uri]
        else:
            value = await self._connect_lookup(uri)

        self._cache[uri] = value
        return value

    async def _connect_lookup(self, uri: str) -> str:
        if not self._host or not self._token:
            raise SecretError(
                "OP_CONNECT_HOST or OP_CONNECT_TOKEN not set "
                "(or set JAF_SECRET_PASSTHROUGH=1 for local dev)"
            )
        # op://VAULT/ITEM/FIELD
        path = uri[len("op://") :]
        parts = path.split("/")
        if len(parts) != 3:
            raise SecretError(f"malformed op:// URI: {uri!r}")
        vault, item, field = parts

        client = await self._ensure_client()
        # Step 1: find vault id by title.
        vault_id = await self._lookup_vault_id(client, vault)
        # Step 2: find item id by title.
        item_id = await self._lookup_item_id(client, vault_id, item)
        # Step 3: fetch item, extract the requested field's value.
        url = f"{self._host}/v1/vaults/{vault_id}/items/{item_id}"
        r = await client.get(url)
        if r.status_code != 200:
            raise SecretError(
                f"op-connect: item fetch failed for {uri!r}: HTTP {r.status_code}"
            )
        payload = r.json()
        for f in payload.get("fields") or []:
            label = f.get("label") or f.get("id")
            if label == field:
                value = f.get("value")
                if not isinstance(value, str) or not value:
                    raise SecretError(f"op-connect: field {field!r} empty for {uri!r}")
                return value
        raise SecretError(f"op-connect: field {field!r} not found in {uri!r}")

    async def _lookup_vault_id(self, client: httpx.AsyncClient, vault_name: str) -> str:
        url = f"{self._host}/v1/vaults?filter=name%20eq%20{quote(vault_name)}"
        r = await client.get(url)
        if r.status_code != 200:
            raise SecretError(f"op-connect: vault lookup failed: HTTP {r.status_code}")
        data = r.json()
        if not data:
            raise SecretError(f"op-connect: vault {vault_name!r} not found")
        return data[0]["id"]

    async def _lookup_item_id(self, client: httpx.AsyncClient, vault_id: str, item_name: str) -> str:
        url = (
            f"{self._host}/v1/vaults/{vault_id}/items"
            f"?filter=title%20eq%20{quote(item_name)}"
        )
        r = await client.get(url)
        if r.status_code != 200:
            raise SecretError(f"op-connect: item lookup failed: HTTP {r.status_code}")
        data = r.json()
        if not data:
            raise SecretError(f"op-connect: item {item_name!r} not found")
        return data[0]["id"]

    async def create_item(
        self,
        vault: str,
        item_name: str,
        fields: dict[str, str],
        *,
        category: str = "API_CREDENTIAL",
    ) -> str:
        """Create a new item in 1Password Connect. Returns the item id.

        `fields` maps field label → value. All fields are stored as
        concealed strings (passwords), which is appropriate for tokens.
        """
        if self._passthrough:
            # In passthrough mode the factory should still work — record
            # the values in the overrides cache so subsequent resolve()
            # calls succeed within the same process.
            for label, value in fields.items():
                self._overrides[f"op://{vault}/{item_name}/{label}"] = value
                self._cache[f"op://{vault}/{item_name}/{label}"] = value
            return f"passthrough-{item_name}"

        if not self._host or not self._token:
            raise SecretError("OP_CONNECT_HOST or OP_CONNECT_TOKEN not set")

        client = await self._ensure_client()
        vault_id = await self._lookup_vault_id(client, vault)
        payload = {
            "title": item_name,
            "category": category,
            "vault": {"id": vault_id},
            "fields": [
                {
                    "label": label,
                    "type": "CONCEALED",
                    "purpose": "",
                    "value": value,
                }
                for label, value in fields.items()
            ],
        }
        r = await client.post(
            f"{self._host}/v1/vaults/{vault_id}/items",
            json=payload,
        )
        if r.status_code not in (200, 201):
            raise SecretError(
                f"op-connect: item create failed: HTTP {r.status_code} {r.text[:200]}"
            )
        data = r.json()
        return data["id"]
