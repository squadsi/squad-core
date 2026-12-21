"""
test_tenant_scoped_lookups.py — P0.4: tenant-scoped user lookups.

The same phone/email CAN legitimately exist under two tenants (users
has no unique constraint on either column). Before P0.4,
get_user_by_phone/email returned a Postgres-arbitrary row — and at the
ingress resolver that row IS the tenant decision for the whole
conversation. These tests pin the new contract:

- scoped call (tenant_id given) → only that tenant's row, or None
- unscoped call (entry points)  → deterministic oldest-row pick
"""

import pytest

pytestmark = pytest.mark.integration

import db


@pytest.fixture
def two_tenants_same_phone(db_cursor, clean_test_data):
    """Same phone + email under two tenants; tenant A's row is older."""
    db_cursor.execute("""
        INSERT INTO tenants (id, name, plan, status) VALUES
            ('test_tenant_a', 'Tenant A', 'team', 'active'),
            ('test_tenant_b', 'Tenant B', 'team', 'active')
    """)
    db_cursor.execute("""
        INSERT INTO users (id, tenant_id, phone, email, name, created_at) VALUES
            ('test_dup_a', 'test_tenant_a', '905550009999',
             'dup@example.com', 'A User', NOW() - INTERVAL '2 days'),
            ('test_dup_b', 'test_tenant_b', '905550009999',
             'dup@example.com', 'B User', NOW() - INTERVAL '1 day')
    """)
    db_cursor.connection.commit()
    return {"phone": "905550009999", "email": "dup@example.com"}


class TestScopedPhoneLookup:
    def test_scoped_returns_right_tenant(self, two_tenants_same_phone):
        a = db.get_user_by_phone(two_tenants_same_phone["phone"],
                                 tenant_id="test_tenant_a")
        b = db.get_user_by_phone(two_tenants_same_phone["phone"],
                                 tenant_id="test_tenant_b")
        assert a["id"] == "test_dup_a"
        assert b["id"] == "test_dup_b"

    def test_scoped_miss_is_none_not_foreign_row(self, two_tenants_same_phone):
        """A tenant that doesn't hold the phone must get None — never a
        different tenant's user."""
        assert db.get_user_by_phone(two_tenants_same_phone["phone"],
                                    tenant_id="test_tenant_zz") is None

    def test_unscoped_pick_is_deterministic_oldest(self, two_tenants_same_phone):
        """Entry points can't scope; the pick must at least be stable
        (oldest row) instead of Postgres-arbitrary."""
        for _ in range(3):
            u = db.get_user_by_phone(two_tenants_same_phone["phone"])
            assert u["id"] == "test_dup_a"

    def test_scoped_id_probe(self, two_tenants_same_phone):
        """The id-column probe (WhatsApp users store phone as id) must
        honor the tenant scope too."""
        assert db.get_user_by_phone("test_dup_b",
                                    tenant_id="test_tenant_a") is None
        u = db.get_user_by_phone("test_dup_b", tenant_id="test_tenant_b")
        assert u["id"] == "test_dup_b"


class TestScopedEmailLookup:
    def test_scoped_returns_right_tenant(self, two_tenants_same_phone):
        a = db.get_user_by_email(two_tenants_same_phone["email"],
                                 tenant_id="test_tenant_a")
        b = db.get_user_by_email(two_tenants_same_phone["email"],
                                 tenant_id="test_tenant_b")
        assert a["id"] == "test_dup_a"
        assert b["id"] == "test_dup_b"

    def test_scoped_miss_is_none(self, two_tenants_same_phone):
        assert db.get_user_by_email(two_tenants_same_phone["email"],
                                    tenant_id="test_tenant_zz") is None

    def test_unscoped_pick_is_deterministic_oldest(self, two_tenants_same_phone):
        for _ in range(3):
            u = db.get_user_by_email(two_tenants_same_phone["email"])
            assert u["id"] == "test_dup_a"


class TestOwnerEmailUniqueIndex:
    def test_unique_index_blocks_duplicate_owner_email(self, db_cursor,
                                                       clean_test_data):
        """uq_tenants_owner_email (created by init_schema when the table
        is clean) must reject a second tenant with the same owner_email.
        Skipped if the guarded migration hasn't been able to enforce yet
        (pre-sweep prod data)."""
        db_cursor.execute(
            "SELECT 1 FROM pg_indexes WHERE indexname = 'uq_tenants_owner_email'")
        if not db_cursor.fetchone():
            pytest.skip("uq_tenants_owner_email not present (duplicates "
                        "pending sweep) — guarded migration skipped it")
        db_cursor.execute("""
            INSERT INTO tenants (id, name, plan, status, owner_email)
            VALUES ('test_owner_1', 'T1', 'team', 'active', 'owner@example.com')
        """)
        db_cursor.connection.commit()
        with pytest.raises(Exception):
            db_cursor.execute("""
                INSERT INTO tenants (id, name, plan, status, owner_email)
                VALUES ('test_owner_2', 'T2', 'team', 'active', 'OWNER@example.com')
            """)
        db_cursor.connection.rollback()
