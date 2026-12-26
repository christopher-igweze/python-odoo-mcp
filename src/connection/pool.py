"""Connection pooling with scope-aware caching"""

import hashlib
import hmac
import json
import logging
import secrets
import threading
from datetime import datetime, timedelta
from typing import Any, Dict, Optional
from xmlrpc import client as xmlrpc_client

logger = logging.getLogger(__name__)


class ConnectionPool:
    """
    Thread-safe connection pool with scope-aware caching.

    Pool key is created from: url + database + username + scope
    This ensures connections for different databases and scopes are kept
    separate.

    A cached connection is only returned to a caller who presents the password
    it was authenticated with. The password itself is never stored: the pool
    keeps a digest keyed with a random secret that lives only in this process.
    """

    def __init__(self, ttl_minutes: int = 60):
        """
        Initialize connection pool.

        Args:
            ttl_minutes: Time-to-live for cached connections in minutes
        """
        self.connections: Dict[str, Dict[str, Any]] = {}
        self.max_age = timedelta(minutes=ttl_minutes)
        self.lock = threading.RLock()
        self._digest_secret = secrets.token_bytes(32)
        logger.debug(f"ConnectionPool initialized with TTL: {ttl_minutes} minutes")

    def _create_key(self, odoo_url: str, db: str, username: str, scope: str) -> str:
        """
        Create unique cache key for a database, user and scope.

        Different databases or scopes for same user = different pool entries
        This ensures requests for one database never run on another, and users
        with different permissions don't accidentally share connection objects.

        Args:
            odoo_url: Odoo instance URL
            db: Database name
            username: Username
            scope: Scope string (e.g., "res.partner:RWD,sale.order:RW")

        Returns:
            SHA256 hash of the combined values (password not included)
        """
        # JSON keeps the boundaries between values, so no two sets can collide
        combined = json.dumps([odoo_url, db, username, scope])
        return hashlib.sha256(combined.encode()).hexdigest()

    def _digest_password(self, password: str) -> bytes:
        """Get a keyed one-way digest of a password for comparison"""
        return hmac.new(self._digest_secret, password.encode(), hashlib.sha256).digest()

    def get(
        self, odoo_url: str, db: str, username: str, password: str, scope: str
    ) -> Optional[Dict[str, Any]]:
        """
        Get cached connection if valid.

        Args:
            odoo_url: Odoo instance URL
            db: Database name
            username: Username
            password: Password, must match the one the connection was made with
            scope: Scope string

        Returns:
            Cached connection dict or None if not found, expired or stored
            with a different password
        """
        with self.lock:
            key = self._create_key(odoo_url, db, username, scope)

            if key not in self.connections:
                return None

            cached = self.connections[key]

            # Check if connection is still valid
            if datetime.now() > cached["expires_at"]:
                logger.debug(f"Connection expired for {username}, removing from pool")
                del self.connections[key]
                return None

            # Keep the entry: a wrong password must not evict a valid connection
            if not hmac.compare_digest(
                cached["password_digest"], self._digest_password(password)
            ):
                logger.debug(f"Password differs from cached one for {username}")
                return None

            logger.debug(
                f"Reusing cached connection for {username} (expires in {(cached['expires_at'] - datetime.now()).seconds}s)"
            )
            return cached

    def set(
        self,
        odoo_url: str,
        db: str,
        username: str,
        password: str,
        scope: str,
        uid: int,
        models_proxy: xmlrpc_client.ServerProxy,
    ) -> None:
        """
        Store connection in pool.

        Args:
            odoo_url: Odoo instance URL
            db: Database name
            username: Username
            password: Password that was authenticated (only a digest is kept)
            scope: Scope string
            uid: User ID from authentication
            models_proxy: XML-RPC ServerProxy for object endpoint
        """
        with self.lock:
            key = self._create_key(odoo_url, db, username, scope)

            self.connections[key] = {
                "uid": uid,
                "db": db,
                "password_digest": self._digest_password(password),
                "models_proxy": models_proxy,
                "scope": scope,
                "created_at": datetime.now(),
                "expires_at": datetime.now() + self.max_age,
            }

            logger.debug(
                f"Stored connection in pool for {username} (TTL: {self.max_age.total_seconds()}s)"
            )

    def invalidate(self, odoo_url: str, db: str, username: str, scope: str) -> None:
        """
        Manually remove connection from pool (e.g., on logout).

        Args:
            odoo_url: Odoo instance URL
            db: Database name
            username: Username
            scope: Scope string
        """
        with self.lock:
            key = self._create_key(odoo_url, db, username, scope)

            if key in self.connections:
                del self.connections[key]
                logger.debug(f"Invalidated cached connection for {username}")

    def size(self) -> int:
        """Get current pool size"""
        with self.lock:
            return len(self.connections)

    def stats(self) -> Dict[str, Any]:
        """
        Get pool statistics for monitoring.

        Returns:
            Dict with pool stats
        """
        with self.lock:
            expired_count = 0
            for conn in self.connections.values():
                if datetime.now() > conn["expires_at"]:
                    expired_count += 1

            return {
                "total_connections": len(self.connections),
                "expired_connections": expired_count,
                "active_connections": len(self.connections) - expired_count,
                "ttl_minutes": int(self.max_age.total_seconds() / 60),
            }
