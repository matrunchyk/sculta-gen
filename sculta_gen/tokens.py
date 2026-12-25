"""Scoped, revocable API / worker tokens for sculta-gen.

Tokens are generated as ``sg_<urlsafe random>`` and only their SHA-256 hex
digest is persisted (``tokens.json``). Raw tokens are returned once, by
``TokenStore.create``, and are never logged or written to disk.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

VALID_SCOPES: tuple[str, ...] = ("worker", "viewer", "submit", "admin")
TOKEN_PREFIX = "sg_"
LAST_USED_THROTTLE_S = 60.0

# Which scopes satisfy a required scope (scope hierarchy / implication).
_IMPLIED_BY: dict[str, frozenset[str]] = {
    "worker": frozenset({"worker", "admin"}),
    "viewer": frozenset({"viewer", "submit", "admin"}),
    "submit": frozenset({"submit", "admin"}),
    "admin": frozenset({"admin"}),
}


def hash_token(raw: str) -> str:
    return hashlib.sha256((raw or "").encode("utf-8")).hexdigest()


def normalize_scopes(scopes: Iterable[Any]) -> list[str]:
    if isinstance(scopes, str):
        scopes = scopes.split(",")
    out: set[str] = set()
    for s in scopes or []:
        name = str(s).strip().lower()
        if not name:
            continue
        if name not in VALID_SCOPES:
            raise ValueError(f"unknown scope {name!r}; valid scopes: {', '.join(VALID_SCOPES)}")
        out.add(name)
    if not out:
        raise ValueError("at least one scope is required")
    return sorted(out)


def has_scope(scopes: Iterable[str], required: str) -> bool:
    allowed = _IMPLIED_BY.get(required, frozenset({required}))
    return any(s in allowed for s in scopes)


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso(value: Any) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


@dataclass(frozen=True)
class TokenPrincipal:
    id: str
    name: str
    scopes: frozenset[str] = field(default_factory=frozenset)
    is_root: bool = False

    def can(self, required: str) -> bool:
        return has_scope(self.scopes, required)

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "scopes": sorted(self.scopes), "is_root": self.is_root}


ROOT_PRINCIPAL = TokenPrincipal(id="root", name="root-admin", scopes=frozenset({"admin"}), is_root=True)
OPEN_PRINCIPAL = TokenPrincipal(id="open", name="local-admin", scopes=frozenset({"admin"}), is_root=False)


def record_status(rec: dict[str, Any], now: float | None = None) -> str:
    if rec.get("revoked_at"):
        return "revoked"
    exp = _parse_iso(rec.get("expires_at"))
    if exp is not None and exp <= (time.time() if now is None else now):
        return "expired"
    return "active"


def public_record(rec: dict[str, Any]) -> dict[str, Any]:
    out = {k: rec.get(k) for k in (
        "id", "name", "prefix", "scopes", "created_at", "expires_at", "last_used_at", "revoked_at",
    )}
    out["scopes"] = list(rec.get("scopes") or [])
    out["status"] = record_status(rec)
    return out


class TokenStore:
    """Thread-safe, file-backed store of hashed scoped tokens."""

    def __init__(self, path: str) -> None:
        self.path = os.path.abspath(path)
        self._lock = threading.RLock()
        self._records: list[dict[str, Any]] = []
        self._last_used_written: dict[str, float] = {}
        self._load()

    # ---------------- persistence ----------------
    def _load(self) -> None:
        with self._lock:
            try:
                with open(self.path, encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                # Missing, unreadable or corrupt store: start empty (never logs contents).
                self._records = []
                return
            recs = data.get("tokens") if isinstance(data, dict) else data
            self._records = [r for r in (recs or []) if isinstance(r, dict) and r.get("id") and r.get("token_hash")]

    def _save_locked(self) -> None:
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tokens-", suffix=".tmp", dir=directory)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "tokens": self._records}, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # ---------------- API ----------------
    def create(self, name: str, scopes: Iterable[Any], ttl_hours: float | None = None) -> tuple[dict[str, Any], str]:
        label = str(name or "").strip()[:80]
        if not label:
            raise ValueError("name is required")
        norm = normalize_scopes(scopes)
        ttl: float | None = None
        if ttl_hours is not None and ttl_hours != "":
            ttl = float(ttl_hours)
            if not (ttl > 0) or not math.isfinite(ttl):
                raise ValueError("ttl_hours must be a positive number")
        raw = f"{TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
        now = time.time()
        with self._lock:
            existing = {r["id"] for r in self._records}
            tid = secrets.token_hex(6)
            while tid in existing:
                tid = secrets.token_hex(6)
            rec = {
                "id": tid,
                "name": label,
                "prefix": raw[:10],
                "token_hash": hash_token(raw),
                "scopes": norm,
                "created_at": _iso(now),
                "expires_at": _iso(now + ttl * 3600.0) if ttl else None,
                "last_used_at": None,
                "revoked_at": None,
            }
            self._records.append(rec)
            self._save_locked()
            return public_record(rec), raw

    def list_tokens(self) -> list[dict[str, Any]]:
        with self._lock:
            return [public_record(r) for r in self._records]

    def get(self, token_id: str) -> dict[str, Any] | None:
        with self._lock:
            for r in self._records:
                if r.get("id") == token_id:
                    return public_record(r)
        return None

    def status_of(self, raw_token: str) -> str | None:
        """Return the stored status of *raw_token* (active/revoked/expired) or None if unknown."""
        raw = (raw_token or "").strip()
        if not raw:
            return None
        digest = hash_token(raw)
        found: str | None = None
        with self._lock:
            for r in self._records:
                if hmac.compare_digest(str(r.get("token_hash", "")), digest):
                    found = record_status(r)
        return found

    def verify(self, raw_token: str) -> TokenPrincipal | None:
        raw = (raw_token or "").strip()
        if not raw:
            return None
        digest = hash_token(raw)
        now = time.time()
        matched: dict[str, Any] | None = None
        with self._lock:
            for r in self._records:
                if hmac.compare_digest(str(r.get("token_hash", "")), digest):
                    matched = r
            if matched is None or record_status(matched, now) != "active":
                return None
            tid = str(matched["id"])
            last = self._last_used_written.get(tid)
            if last is None or now - last >= LAST_USED_THROTTLE_S:
                matched["last_used_at"] = _iso(now)
                self._last_used_written[tid] = now
                try:
                    self._save_locked()
                except OSError:
                    pass
            return TokenPrincipal(
                id=tid,
                name=str(matched.get("name") or tid),
                scopes=frozenset(matched.get("scopes") or []),
            )

    def revoke(self, token_id: str) -> dict[str, Any] | None:
        with self._lock:
            for r in self._records:
                if r.get("id") == token_id:
                    if not r.get("revoked_at"):
                        r["revoked_at"] = _iso(time.time())
                        self._save_locked()
                    return public_record(r)
        return None


def default_tokens_path(jobs_root: str) -> str:
    override = (os.environ.get("SCULTA_GEN_TOKENS_FILE") or "").strip()
    return os.path.abspath(override) if override else os.path.join(jobs_root, "tokens.json")
