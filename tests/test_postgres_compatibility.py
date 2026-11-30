import importlib
import os
from decimal import Decimal

import pytest
from sqlalchemy import inspect, text
from werkzeug.security import generate_password_hash

import config
from app import create_app
from database.db import db
from database.models import Customer, Product, PurchaseOrder, Shop, Supplier, User
from services.analytics_service import get_dashboard_analytics_overview
from services.conversation_store import finish_conversation, get_active_conversation, save_conversation
from services.purchase_service import (
    create_or_update_supplier,
    create_purchase_order,
    mark_purchase_order_ordered,
    receive_purchase_order_goods,
    update_draft_purchase_order,
)
from services.sales_services import (
    get_sales_summary_for_period,
    get_udhaar_summary_for_period,
    record_confirmed_sale,
    record_customer_payment,
    resolve_query_period,
)


def test_database_url_normalization_and_sqlite_fallback(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    importlib.reload(config)
    assert config.Config.SQLALCHEMY_DATABASE_URI == "sqlite:///dukaansathi.db"
    assert config.Config.SQLALCHEMY_ENGINE_OPTIONS == {}

    monkeypatch.setenv("DATABASE_URL", "   ")
    importlib.reload(config)
    assert config.Config.SQLALCHEMY_DATABASE_URI == "sqlite:///dukaansathi.db"

    monkeypatch.setenv("DATABASE_URL", "postgres://user:pass@dpg-host.render.com/dukaansathi")
    importlib.reload(config)
    assert config.Config.SQLALCHEMY_DATABASE_URI == "postgresql://user:pass@dpg-host.render.com/dukaansathi"
    assert config.Config.SQLALCHEMY_ENGINE_OPTIONS == {"pool_pre_ping": True, "pool_recycle": 300}

    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost:5432/dukaansathi")
    importlib.reload(config)
    assert config.Config.SQLALCHEMY_DATABASE_URI == "postgresql://user:pass@localhost:5432/dukaansathi"
    assert config.Config.SQLALCHEMY_ENGINE_OPTIONS == {"pool_pre_ping": True, "pool_recycle": 300}

    # Restore clean default Config state
    monkeypatch.delenv("DATABASE_URL", raising=False)
    importlib.reload(config)


def test_postgresql_end_to_end_workflows():
    pg_url = (os.getenv("POSTGRES_TEST_URL") or "").strip()
    if not pg_url:
        pytest.skip("Set POSTGRES_TEST_URL to run live PostgreSQL integration tests")

    if pg_url.startswith("postgres://"):
        pg_url = "postgresql://" + pg_url[len("postgres://"):]

    app = create_app(
        test_config={
            "TESTING": True,
            "SECRET_KEY": "pg-test-secret",
            "SQLALCHEMY_DATABASE_URI": pg_url,
            "SQLALCHEMY_ENGINE_OPTIONS": {"pool_pre_ping": True, "pool_recycle": 300},
        }
    )

    with app.app_context():
        assert db.engine.dialect.name == "postgresql"
        db.drop_all()
        db.create_all()

        # Verify all 16 tables created cleanly on PostgreSQL
        table_names = set(inspect(db.engine).get_table_names())
        expected_tables = {
            "shop", "user", "voice_profile", "product", "product_pack",
            "product_alias", "customer", "sale", "sale_item",
            "customer_payment", "expense", "conversation_state",
            "supplier", "purchase_order", "purchase_order_item", "purchase_receipt",
        }
        assert expected_tables.issubset(table_names)
        assert db.session.execute(text("SELECT 1")).scalar() == 1

        # Create two isolated shops + owners (tests quoted "user" table too)
        shop_a = Shop(shop_name="PG Shop A")
        shop_b = Shop(shop_name="PG Shop B")
        db.session.add_all([shop_a, shop_b])
        db.session.flush()

        owner_a = User(
            username="OwnerA",
            email="ownera@pg.test",
            password_hash=generate_password_hash("password123"),
            role="owner",
            shop_id=shop_a.id,
        )
        owner_b = User(
            username="OwnerB",
            email="ownerb@pg.test",
            password_hash=generate_password_hash("password123"),
            role="owner",
            shop_id=shop_b.id,
        )
        db.session.add_all([owner_a, owner_b])
        db.session.flush()

        prod_a = Product(
            name="Basmati Rice",
            cost_price=Decimal("70.00"),
            price=Decimal("90.00"),
            unit="kg",
            stock_quantity=Decimal("20.000"),
            low_stock_threshold=Decimal("5.000"),
            shop_id=shop_a.id,
        )
        prod_b = Product(
            name="Sugar",
            cost_price=Decimal("35.00"),
            price=Decimal("42.00"),
            unit="kg",
            stock_quantity=Decimal("15.000"),
            shop_id=shop_b.id,
        )
        cust_a = Customer(name="Ramesh", phone="9999911111", shop_id=shop_a.id)
        db.session.add_all([prod_a, prod_b, cust_a])
        db.session.commit()

        # 1. Sales (cash + udhaar) with FOR UPDATE on PostgreSQL
        sale_cash = record_confirmed_sale(
            owner_a.id,
            shop_a.id,
            {"items": [{"product_id": prod_a.id, "quantity": "2", "unit": "kg"}], "payment_method": "cash"},
        )
        assert sale_cash.total_amount == Decimal("180.00")

        sale_udhaar = record_confirmed_sale(
            owner_a.id,
            shop_a.id,
            {
                "items": [{"product_id": prod_a.id, "quantity": "3", "unit": "kg"}],
                "payment_method": "udhaar",
                "customer_id": cust_a.id,
            },
        )
        assert sale_udhaar.total_amount == Decimal("270.00")

        # 2. Repayment with FOR UPDATE on Customer
        updated_cust = record_customer_payment(shop_a.id, cust_a.id, Decimal("100.00"), "upi")
        assert updated_cust.outstanding_balance == Decimal("170.00")

        # 3. Shop isolation + rollback on invalid cross-shop sale
        with pytest.raises(ValueError):
            record_confirmed_sale(
                owner_a.id,
                shop_a.id,
                {"items": [{"product_id": prod_b.id, "quantity": "1", "unit": "kg"}], "payment_method": "cash"},
            )

        # 4. JSON ConversationState round-trip
        save_conversation(owner_a.id, shop_a.id, {"type": "sale", "items": [{"name": "Rice", "qty": 2}]})
        loaded_conv = get_active_conversation(owner_a.id, shop_a.id)
        assert loaded_conv["items"][0]["name"] == "Rice"
        assert finish_conversation(owner_a.id, shop_a.id, "completed") is True
        assert get_active_conversation(owner_a.id, shop_a.id) is None

        # 5. Supplier + PO workflow (tests selectinload + with_for_update on PostgreSQL)
        sup_a = create_or_update_supplier(shop_a.id, "PG Wholesale", phone="9876500000")
        po = create_purchase_order(
            shop_id=shop_a.id,
            supplier_id=sup_a.id,
            items_spec=[{"product_id": prod_a.id, "ordered_quantity": "10", "purchase_price": "68.00"}],
        )
        po = update_draft_purchase_order(
            shop_id=shop_a.id,
            po_id=po.id,
            items_updates=[{"product_id": prod_a.id, "ordered_quantity": "12", "purchase_price": "69.00"}],
        )
        assert po.total_amount == Decimal("828.00")

        po = mark_purchase_order_ordered(shop_a.id, po.id)
        assert po.status == "Ordered"

        po, receipt = receive_purchase_order_goods(
            shop_id=shop_a.id,
            po_id=po.id,
            receipts_spec=[{"product_id": prod_a.id, "received_quantity": "12", "purchase_price": "69.50"}],
            user_id=owner_a.id,
            idempotency_key="pg-idem-1",
        )
        assert po.status == "Received"
        assert receipt.items_summary[0][0] == prod_a.id
        db.session.refresh(prod_a)
        assert prod_a.stock_quantity == Decimal("27.000")  # 20 - 2 - 3 + 12
        assert prod_a.cost_price == Decimal("69.50")

        # Cross-shop PO access blocked
        with pytest.raises(ValueError):
            mark_purchase_order_ordered(shop_b.id, po.id)

        # 6. Analytics & period aggregations on PostgreSQL
        period_info = resolve_query_period(period="today")
        sales_summary = get_sales_summary_for_period(shop_a.id, period="today")
        assert sales_summary["total_sales"] == 450.0
        assert sales_summary["transaction_count"] == 2

        udhaar_summary = get_udhaar_summary_for_period(shop_a.id, period_info, customer_id=cust_a.id)
        assert udhaar_summary["udhaar_total"] == Decimal("270.00")
        assert udhaar_summary["repaid_total"] == Decimal("100.00")

        overview = get_dashboard_analytics_overview(shop_a.id)
        assert "sales_weekly" in overview and "profit_analysis" in overview

        db.session.remove()
        db.engine.dispose()
