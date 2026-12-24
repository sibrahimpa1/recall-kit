"""Scoped API tokens for the HTTP transport.

Tokens live only in the environment, and only as SHA-256 hashes:

    RECALL_TOKENS="laptop:read,write:<sha256>;cron:read:<sha256>;admin:read,write,forget,admin:<sha256>"

`rk token new --name laptop --scopes read,write` prints a fresh secret (give it to the client)
and the line to add to RECALL_TOKENS on the server. Revoking = delete the line + restart.

Scopes:  read   recall, history, resume, brief, list
         write  remember, correct, project updates
         forget hard deletion
         admin  undo what another client did

Which memories a client sees is a separate setting, per client name: see access.py.
Approving quarantined text is never a tool: a person does it with `rk approve` or in `rk ui`.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass

SCOPES = ("read", "write", "forget", "admin")


_DIGEST = re.compile(r"[0-9a-f]{64}")


class AuthError(PermissionError):
    pass


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Principal:
    name: str
    scopes: frozenset[str]


LOCAL = Principal("local-stdio", frozenset(SCOPES))


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_token(name: str, scopes: list[str]) -> tuple[str, str]:
    bad = [s for s in scopes if s not in SCOPES]
    if bad or not scopes:
        raise ValueError(f"unknown scopes {bad}; choose from {SCOPES}")
    if not name.replace("-", "").replace("_", "").isalnum():
        raise ValueError("token name: letters, digits, - and _ only")
    secret = "rk_" + secrets.token_urlsafe(32)
    return secret, f"{name}:{','.join(scopes)}:{hash_token(secret)}"


def parse_tokens(spec: str | None = None) -> dict[str, Principal]:
    spec = os.environ.get("RECALL_TOKENS", "") if spec is None else spec
    table: dict[str, Principal] = {}
    for entry in filter(None, (e.strip() for e in spec.split(";"))):
        parts = [p.strip() for p in entry.split(":")]
        if len(parts) != 3 or not _DIGEST.fullmatch(parts[2].lower()):
            # never echo the entry: a raw secret pasted by mistake would end up in the logs
            raise ConfigError(f"RECALL_TOKENS entry {len(table) + 1} is not name:scopes:<sha256 hex>")
        name, scopes, digest = parts
        granted = [s.strip() for s in scopes.split(",") if s.strip()]
        if not granted or any(s not in SCOPES for s in granted):
            raise ConfigError(f"RECALL_TOKENS entry {name!r}: scopes must be from {', '.join(SCOPES)}")
        if any(p.name == name for p in table.values()):
            raise ConfigError(f"RECALL_TOKENS has two entries named {name!r}")
        table[digest.lower()] = Principal(name, frozenset(granted))
    return table


def authenticate(headers: Mapping[str, str] | None, table: dict[str, Principal]) -> Principal:
    if headers is None:
        if table:  # an HTTP server is running: no headers means something is wrong, not "trusted"
            raise AuthError("missing bearer token")
        return LOCAL  # stdio: the client launched us as a local subprocess
    value = headers.get("authorization") or headers.get("Authorization") or ""
    if not value.lower().startswith("bearer "):
        raise AuthError("missing bearer token")
    digest = hash_token(value[7:].strip())
    for known, principal in table.items():
        if hmac.compare_digest(known, digest):
            return principal
    raise AuthError("invalid or revoked token")


def require(principal: Principal, scope: str) -> None:
    if scope not in principal.scopes:
        raise AuthError(f"token '{principal.name}' lacks the '{scope}' scope")
