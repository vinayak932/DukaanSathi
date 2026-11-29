import os
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from werkzeug.security import generate_password_hash

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import create_app
from database.db import db
from database.models import (
    Shop,
    User,
    Product,
    ProductPack,
    ProductAlias,
    Customer,
)


@pytest.fixture
def app_instance(tmp_path, monkeypatch):
    db_path = tmp_path / "test_dukaansathi.db"
    monkeypatch.setenv("SECRET_KEY", "test-secret-key")
    app = create_app(
        test_config={
            "TESTING": True,
            "SECRET_KEY": "test-secret-key",
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
        }
    )

    with app.app_context():
        yield app
        db.session.remove()
        db.engine.dispose()


@pytest.fixture
def seeded_shop(app_instance):
    with app_instance.app_context():
        shop = Shop(shop_name="Sharma Kirana Store")
        db.session.add(shop)
        db.session.flush()

        owner = User(
            username="Vinayak",
            email="owner@shop.test",
            password_hash=generate_password_hash("password123"),
            role="owner",
            shop_id=shop.id,
        )
        employee = User(
            username="Raju",
            email="raju@shop.test",
            password_hash=generate_password_hash("password123"),
            role="employee",
            shop_id=shop.id,
        )
        db.session.add_all([owner, employee])

        basmati = Product(
            name="Basmati Rice",
            cost_price=Decimal("70.00"),
            price=Decimal("90.00"),
            unit="kg",
            stock_quantity=Decimal("50.000"),
            low_stock_threshold=Decimal("5.000"),
            shop_id=shop.id,
        )
        kolam = Product(
            name="Kolam Rice",
            cost_price=Decimal("45.00"),
            price=Decimal("60.00"),
            unit="kg",
            stock_quantity=Decimal("40.000"),
            low_stock_threshold=Decimal("5.000"),
            shop_id=shop.id,
        )
        sugar = Product(
            name="Sugar",
            cost_price=Decimal("38.00"),
            price=Decimal("44.00"),
            unit="kg",
            stock_quantity=Decimal("30.000"),
            low_stock_threshold=Decimal("5.000"),
            shop_id=shop.id,
        )
        maggi = Product(
            name="Maggi",
            cost_price=Decimal("12.00"),
            price=Decimal("14.00"),
            unit="piece",
            stock_quantity=Decimal("100.000"),
            low_stock_threshold=Decimal("10.000"),
            shop_id=shop.id,
        )
        oil = Product(
            name="Mustard Oil",
            cost_price=Decimal("130.00"),
            price=Decimal("150.00"),
            unit="litre",
            stock_quantity=Decimal("0.000"),
            low_stock_threshold=Decimal("2.000"),
            shop_id=shop.id,
        )
        db.session.add_all([basmati, kolam, sugar, maggi, oil])
        db.session.flush()

        pack_5kg = ProductPack(
            product_id=basmati.id,
            pack_name="5 kg bag",
            quantity=Decimal("5.000"),
            price=Decimal("425.00"),
            is_active=True,
        )
        db.session.add(pack_5kg)
        db.session.add(ProductAlias(product_id=sugar.id, alias="cheeni"))

        ramesh = Customer(
            name="Ramesh",
            phone="9876543210",
            outstanding_balance=Decimal("800.00"),
            shop_id=shop.id,
        )
        mohan = Customer(
            name="Mohan",
            phone="9876543211",
            outstanding_balance=Decimal("350.00"),
            shop_id=shop.id,
        )
        db.session.add_all([ramesh, mohan])
        db.session.commit()

        return {
            "shop_id": shop.id,
            "owner_id": owner.id,
            "employee_id": employee.id,
            "basmati_id": basmati.id,
            "kolam_id": kolam.id,
            "sugar_id": sugar.id,
            "maggi_id": maggi.id,
            "oil_id": oil.id,
            "pack_5kg_id": pack_5kg.id,
            "ramesh_id": ramesh.id,
            "mohan_id": mohan.id,
        }
