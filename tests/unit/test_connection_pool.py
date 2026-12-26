"""Unit tests for ConnectionPool with scope-aware caching"""

import hashlib
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from src.connection.pool import ConnectionPool


@pytest.mark.unit
class TestConnectionPoolInitialization:
    """Test ConnectionPool initialization"""

    def test_connection_pool_initializes_empty(self):
        """Test pool starts with no connections"""
        pool = ConnectionPool()
        assert pool.size() == 0

    def test_connection_pool_initializes_with_default_ttl(self):
        """Test pool initializes with 60 minute TTL by default"""
        pool = ConnectionPool()
        stats = pool.stats()
        assert stats["ttl_minutes"] == 60

    def test_connection_pool_initializes_with_custom_ttl(self):
        """Test pool initializes with custom TTL"""
        pool = ConnectionPool(ttl_minutes=30)
        stats = pool.stats()
        assert stats["ttl_minutes"] == 30

    def test_connection_pool_creates_thread_safe_lock(self):
        """Test pool has threading lock for safety"""
        pool = ConnectionPool()
        assert pool.lock is not None


@pytest.mark.unit
class TestConnectionPoolKeyGeneration:
    """Test connection pool key generation"""

    def test_key_creation_is_deterministic(self):
        """Test same inputs produce same key"""
        pool = ConnectionPool()
        url = "https://example.odoo.com"
        username = "user123"
        scope = "res.partner:RW"

        key1 = pool._create_key(url, "testdb", username, scope)
        key2 = pool._create_key(url, "testdb", username, scope)

        assert key1 == key2

    def test_key_creation_includes_scope_hash(self):
        """Test scope differences produce different keys"""
        pool = ConnectionPool()
        url = "https://example.odoo.com"
        username = "user123"

        key1 = pool._create_key(url, "testdb", username, "res.partner:R")
        key2 = pool._create_key(url, "testdb", username, "res.partner:RW")

        assert key1 != key2

    def test_key_creation_includes_username(self):
        """Test username differences produce different keys"""
        pool = ConnectionPool()
        url = "https://example.odoo.com"
        scope = "res.partner:RW"

        key1 = pool._create_key(url, "testdb", "user1", scope)
        key2 = pool._create_key(url, "testdb", "user2", scope)

        assert key1 != key2

    def test_key_creation_includes_url(self):
        """Test URL differences produce different keys"""
        pool = ConnectionPool()
        username = "user123"
        scope = "res.partner:RW"

        key1 = pool._create_key("https://instance1.odoo.com", "testdb", username, scope)
        key2 = pool._create_key("https://instance2.odoo.com", "testdb", username, scope)

        assert key1 != key2

    def test_key_creation_includes_database(self):
        """Test database differences produce different keys"""
        pool = ConnectionPool()
        url = "https://example.odoo.com"
        username = "user123"
        scope = "res.partner:RW"

        key1 = pool._create_key(url, "production", username, scope)
        key2 = pool._create_key(url, "staging", username, scope)

        assert key1 != key2

    def test_key_creation_keeps_value_boundaries(self):
        """Test values containing separators cannot produce the same key"""
        pool = ConnectionPool()
        url = "https://example.odoo.com"

        key1 = pool._create_key(url, "db:a", "user", "*:R")
        key2 = pool._create_key(url, "db", "a:user", "*:R")

        assert key1 != key2

    def test_key_is_sha256_hash(self):
        """Test key format is valid SHA256 hash"""
        pool = ConnectionPool()
        key = pool._create_key("https://example.odoo.com", "testdb", "user", "scope")
        # SHA256 hex produces 64 character string
        assert len(key) == 64
        assert all(c in "0123456789abcdef" for c in key)


@pytest.mark.unit
class TestConnectionPoolStorage:
    """Test connection pool storage operations"""

    @pytest.fixture
    def pool(self):
        """Create a test pool"""
        return ConnectionPool(ttl_minutes=60)

    @pytest.fixture
    def mock_models_proxy(self):
        """Create a mock models proxy"""
        return Mock()

    def test_set_stores_connection_in_pool(self, pool, mock_models_proxy):
        """Test connection is stored in pool"""
        pool.set(
            odoo_url="https://example.odoo.com",
            db="testdb",
            username="user1",
            password="pwd",
            scope="res.partner:RW",
            uid=42,
            models_proxy=mock_models_proxy,
        )

        assert pool.size() == 1

    def test_get_retrieves_stored_connection(self, pool, mock_models_proxy):
        """Test stored connection can be retrieved"""
        url = "https://example.odoo.com"
        username = "user1"
        scope = "res.partner:RW"

        pool.set(url, "testdb", username, "pwd", scope, 42, mock_models_proxy)
        cached = pool.get(url, "testdb", username, "pwd", scope)

        assert cached is not None
        assert cached["uid"] == 42
        assert cached["db"] == "testdb"
        assert cached["models_proxy"] == mock_models_proxy
        assert cached["scope"] == scope

    def test_get_returns_none_for_missing_connection(self, pool):
        """Test get returns None when connection not cached"""
        result = pool.get(
            odoo_url="https://example.odoo.com",
            db="testdb",
            username="nonexistent",
            password="pwd",
            scope="res.partner:R",
        )
        assert result is None

    def test_multiple_connections_stored_separately(self, pool, mock_models_proxy):
        """Test multiple connections with different scopes are stored separately"""
        url = "https://example.odoo.com"
        username = "user1"

        # Store with different scopes
        pool.set(url, "db", username, "pwd", "res.partner:R", 1, mock_models_proxy)
        pool.set(url, "db", username, "pwd", "res.partner:RW", 2, mock_models_proxy)

        # Retrieve both
        cached_r = pool.get(url, "db", username, "pwd", "res.partner:R")
        cached_rw = pool.get(url, "db", username, "pwd", "res.partner:RW")

        assert cached_r["uid"] == 1
        assert cached_rw["uid"] == 2
        assert pool.size() == 2


@pytest.mark.unit
class TestConnectionPoolIsolation:
    """Test cached connections stay with the database and password they belong to"""

    URL = "https://example.odoo.com"
    USER = "user1"
    SCOPE = "res.partner:RW"

    @pytest.fixture
    def pool(self):
        """Create a pool holding one connection to the production database"""
        pool = ConnectionPool()
        pool.set(self.URL, "production", self.USER, "pwd", self.SCOPE, 1, Mock())
        return pool

    def test_get_does_not_cross_databases(self, pool):
        """Test same user and scope on another database is a cache miss"""
        assert pool.get(self.URL, "staging", self.USER, "pwd", self.SCOPE) is None

    def test_databases_are_cached_side_by_side(self, pool):
        """Test each database returns its own connection"""
        pool.set(self.URL, "staging", self.USER, "pwd", self.SCOPE, 2, Mock())

        production = pool.get(self.URL, "production", self.USER, "pwd", self.SCOPE)
        staging = pool.get(self.URL, "staging", self.USER, "pwd", self.SCOPE)

        assert (production["db"], production["uid"]) == ("production", 1)
        assert (staging["db"], staging["uid"]) == ("staging", 2)

    def test_wrong_password_is_a_cache_miss(self, pool):
        """Test wrong password gets nothing and leaves the valid entry in place"""
        assert pool.get(self.URL, "production", self.USER, "bad", self.SCOPE) is None
        assert pool.get(self.URL, "production", self.USER, "pwd", self.SCOPE)

    def test_new_password_replaces_old_one(self, pool):
        """Test old password stops matching once a new one is stored"""
        pool.set(self.URL, "production", self.USER, "new", self.SCOPE, 1, Mock())

        assert pool.get(self.URL, "production", self.USER, "new", self.SCOPE)
        assert pool.get(self.URL, "production", self.USER, "pwd", self.SCOPE) is None
        assert pool.size() == 1

    def test_password_is_not_stored(self):
        """Test pool holds neither the password nor a plain hash of it"""
        password = "correct horse battery staple"
        pool = ConnectionPool()
        pool.set(self.URL, "db", self.USER, password, self.SCOPE, 1, Mock())

        contents = repr(pool.connections)
        plain_hash = hashlib.sha256(password.encode())
        assert password not in contents
        assert plain_hash.hexdigest() not in contents
        assert repr(plain_hash.digest()) not in contents

    def test_invalidate_only_affects_given_database(self, pool):
        """Test invalidating one database keeps the other cached"""
        pool.set(self.URL, "staging", self.USER, "pwd", self.SCOPE, 2, Mock())

        pool.invalidate(self.URL, "staging", self.USER, self.SCOPE)

        assert pool.get(self.URL, "staging", self.USER, "pwd", self.SCOPE) is None
        assert pool.get(self.URL, "production", self.USER, "pwd", self.SCOPE)


@pytest.mark.unit
class TestConnectionPoolExpiration:
    """Test connection pool expiration"""

    @pytest.fixture
    def pool(self):
        """Create a pool with short TTL for testing"""
        return ConnectionPool(ttl_minutes=1)

    @pytest.fixture
    def mock_models_proxy(self):
        """Create a mock models proxy"""
        return Mock()

    def test_expired_connection_returns_none(self, pool, mock_models_proxy):
        """Test expired connection is not returned"""
        url = "https://example.odoo.com"
        username = "user1"
        scope = "res.partner:RW"

        pool.set(url, "testdb", username, "pwd", scope, 42, mock_models_proxy)

        # Manually expire the connection
        key = pool._create_key(url, "testdb", username, scope)
        pool.connections[key]["expires_at"] = datetime.now() - timedelta(seconds=1)

        # Should return None because expired
        result = pool.get(url, "testdb", username, "pwd", scope)
        assert result is None

    def test_expired_connection_removed_from_pool(self, pool, mock_models_proxy):
        """Test expired connection is removed from pool on retrieval"""
        url = "https://example.odoo.com"
        username = "user1"
        scope = "res.partner:RW"

        pool.set(url, "testdb", username, "pwd", scope, 42, mock_models_proxy)
        assert pool.size() == 1

        # Manually expire the connection
        key = pool._create_key(url, "testdb", username, scope)
        pool.connections[key]["expires_at"] = datetime.now() - timedelta(seconds=1)

        # Try to get it (should fail and remove it)
        pool.get(url, "testdb", username, "pwd", scope)

        # Pool should be empty now
        assert pool.size() == 0

    def test_valid_connection_expires_at_ttl(self):
        """Test connection expires_at is set to TTL from now"""
        # Use a new pool with 1 minute TTL (this pool fixture has ttl_minutes=1)
        pool = ConnectionPool(ttl_minutes=1)
        mock_models_proxy = Mock()

        url = "https://example.odoo.com"
        username = "user1"
        scope = "res.partner:RW"

        before = datetime.now()
        pool.set(url, "testdb", username, "pwd", scope, 42, mock_models_proxy)
        after = datetime.now()

        key = pool._create_key(url, "testdb", username, scope)
        expires_at = pool.connections[key]["expires_at"]

        # Should expire approximately 1 minute from now
        ttl_seconds = 60
        min_expiry = before + timedelta(seconds=ttl_seconds)
        max_expiry = after + timedelta(seconds=ttl_seconds) + timedelta(seconds=1)

        assert min_expiry <= expires_at <= max_expiry


@pytest.mark.unit
class TestConnectionPoolInvalidation:
    """Test connection pool invalidation"""

    @pytest.fixture
    def pool(self):
        """Create a test pool"""
        return ConnectionPool()

    @pytest.fixture
    def mock_models_proxy(self):
        """Create a mock models proxy"""
        return Mock()

    def test_invalidate_removes_connection(self, pool, mock_models_proxy):
        """Test invalidate removes connection from pool"""
        url = "https://example.odoo.com"
        username = "user1"
        scope = "res.partner:RW"

        pool.set(url, "testdb", username, "pwd", scope, 42, mock_models_proxy)
        assert pool.size() == 1

        pool.invalidate(url, "testdb", username, scope)

        assert pool.size() == 0
        assert pool.get(url, "testdb", username, "pwd", scope) is None

    def test_invalidate_with_nonexistent_connection_succeeds(self, pool):
        """Test invalidate silently succeeds for non-existent connections"""
        # Should not raise an error
        pool.invalidate(
            "https://example.odoo.com",
            "testdb",
            "nonexistent",
            "res.partner:R",
        )

    def test_invalidate_only_affects_specific_connection(
        self, pool, mock_models_proxy
    ):
        """Test invalidate only removes specified connection"""
        url = "https://example.odoo.com"
        user1_scope = "res.partner:R"
        user2_scope = "res.partner:RW"

        pool.set(url, "db", "user1", "pwd", user1_scope, 1, mock_models_proxy)
        pool.set(url, "db", "user2", "pwd", user2_scope, 2, mock_models_proxy)

        pool.invalidate(url, "db", "user1", user1_scope)

        assert pool.size() == 1
        assert pool.get(url, "db", "user2", "pwd", user2_scope) is not None


@pytest.mark.unit
class TestConnectionPoolStatistics:
    """Test connection pool statistics"""

    @pytest.fixture
    def pool(self):
        """Create a test pool"""
        return ConnectionPool()

    @pytest.fixture
    def mock_models_proxy(self):
        """Create a mock models proxy"""
        return Mock()

    def test_stats_returns_correct_total_connections(self, pool, mock_models_proxy):
        """Test stats returns total connections"""
        pool.set(
            "https://a.odoo.com", "db", "user1", "pwd", "scope1", 1, mock_models_proxy
        )
        pool.set(
            "https://b.odoo.com", "db", "user2", "pwd", "scope2", 2, mock_models_proxy
        )

        stats = pool.stats()
        assert stats["total_connections"] == 2

    def test_stats_counts_expired_connections(self, pool, mock_models_proxy):
        """Test stats counts expired vs active connections"""
        pool.set(
            "https://a.odoo.com", "db", "user1", "pwd", "scope1", 1, mock_models_proxy
        )
        pool.set(
            "https://b.odoo.com", "db", "user2", "pwd", "scope2", 2, mock_models_proxy
        )

        # Expire one connection
        all_keys = list(pool.connections.keys())
        pool.connections[all_keys[0]]["expires_at"] = datetime.now() - timedelta(
            seconds=1
        )

        stats = pool.stats()
        assert stats["total_connections"] == 2
        assert stats["expired_connections"] == 1
        assert stats["active_connections"] == 1

    def test_stats_returns_ttl_in_minutes(self, pool):
        """Test stats returns TTL in minutes"""
        stats = pool.stats()
        assert stats["ttl_minutes"] == 60

    def test_size_returns_pool_size(self, pool, mock_models_proxy):
        """Test size method returns number of connections"""
        assert pool.size() == 0

        pool.set(
            "https://a.odoo.com", "db", "user1", "pwd", "scope1", 1, mock_models_proxy
        )
        assert pool.size() == 1

        pool.set(
            "https://b.odoo.com", "db", "user2", "pwd", "scope2", 2, mock_models_proxy
        )
        assert pool.size() == 2
