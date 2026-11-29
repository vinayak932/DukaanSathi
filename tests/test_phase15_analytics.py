import io
from datetime import datetime, timedelta
from decimal import Decimal

from werkzeug.security import generate_password_hash

from database.db import db
from database.models import (
    Customer,
    CustomerPayment,
    Expense,
    Product,
    Sale,
    SaleItem,
    Shop,
    User,
)
from services.analytics_service import (
    detect_business_anomalies,
    get_customer_payment_patterns,
    get_inventory_demand_patterns,
    get_proactive_insights,
    get_profit_and_financial_analysis,
    get_product_performance,
    get_sales_trends,
)


def _add_sale(shop_id, items_spec, payment_method="cash", customer_id=None, created_at=None):
    """Helper to insert a historical Sale + SaleItems directly for deterministic analytics testing."""
    total = Decimal("0.00")
    sale = Sale(
        shop_id=shop_id,
        customer_id=customer_id,
        total_amount=Decimal("0.00"),
        paid_amount=Decimal("0.00"),
        payment_method=payment_method,
        created_at=created_at or datetime.utcnow(),
    )
    db.session.add(sale)
    db.session.flush()

    for prod, qty, unit_price in items_spec:
        q = Decimal(str(qty))
        up = Decimal(str(unit_price))
        lt = (q * up).quantize(Decimal("0.01"))
        total += lt
        db.session.add(
            SaleItem(
                sale_id=sale.id,
                product_id=prod.id,
                product_name=prod.name,
                quantity=q,
                unit=prod.unit,
                unit_price=up,
                line_total=lt,
            )
        )

    sale.total_amount = total
    sale.paid_amount = Decimal("0.00") if payment_method == "udhaar" else total
    return sale


def test_empty_database_and_insufficient_history(app_instance):
    with app_instance.app_context():
        shop = Shop(shop_name="Empty Kirana")
        db.session.add(shop)
        db.session.flush()
        p = Product(name="Rice", price=Decimal("60.00"), cost_price=None, unit="kg", stock_quantity=Decimal("20.000"), shop_id=shop.id)
        db.session.add(p)
        db.session.commit()

        weekly = get_sales_trends(shop.id, period="weekly")
        assert weekly["current_revenue"] == 0.0
        assert weekly["sufficient_comparison"] is False
        assert weekly["growth_pct"] is None

        inv = get_inventory_demand_patterns(shop.id)
        assert inv["products"][0]["prediction_reliable"] is False
        assert inv["products"][0]["estimated_days_to_depletion"] is None

        profit = get_profit_and_financial_analysis(shop.id)
        assert profit["gross_revenue"] == 0.0
        assert profit["gross_profit"] is None
        assert profit["net_profit"] is None

        assert detect_business_anomalies(shop.id) == []
        assert get_proactive_insights(shop.id) == []


def test_sales_trends_and_period_comparison(app_instance, seeded_shop):
    now = datetime(2026, 11, 27, 10, 0, 0)  # 15:30 IST
    with app_instance.app_context():
        rice = db.session.get(Product, seeded_shop["basmati_id"])
        sugar = db.session.get(Product, seeded_shop["sugar_id"])

        # Previous 7 days (days 7..13 ago): 2 sales -> 90 + 88 = 178
        _add_sale(seeded_shop["shop_id"], [(rice, 1, 90)], "cash", created_at=now - timedelta(days=9))
        _add_sale(seeded_shop["shop_id"], [(sugar, 2, 44)], "upi", created_at=now - timedelta(days=10))

        # Current 7 days (days 0..6 ago): 3 sales -> 180 + 132 + 90 = 402
        _add_sale(seeded_shop["shop_id"], [(rice, 2, 90)], "cash", created_at=now - timedelta(days=1))
        _add_sale(seeded_shop["shop_id"], [(sugar, 3, 44)], "upi", created_at=now - timedelta(days=2))
        _add_sale(seeded_shop["shop_id"], [(rice, 1, 90)], "udhaar", customer_id=seeded_shop["ramesh_id"], created_at=now)
        db.session.commit()

        weekly = get_sales_trends(seeded_shop["shop_id"], period="weekly", now=now)
        assert weekly["sufficient_comparison"] is True
        assert weekly["previous_revenue"] == 178.0
        assert weekly["current_revenue"] == 402.0
        assert weekly["growth_pct"] == 125.84
        assert weekly["average_transaction_value"] == 134.0
        assert weekly["payment_distribution"]["cash"]["amount"] == 180.0
        assert weekly["payment_distribution"]["upi"]["amount"] == 132.0
        assert weekly["payment_distribution"]["udhaar"]["amount"] == 90.0
        assert len(weekly["peak_days"]) >= 1
        assert len(weekly["peak_hours"]) >= 1


def test_product_performance_combos_and_inventory_depletion(app_instance, seeded_shop):
    now = datetime(2026, 11, 27, 10, 0, 0)
    with app_instance.app_context():
        rice = db.session.get(Product, seeded_shop["basmati_id"])
        sugar = db.session.get(Product, seeded_shop["sugar_id"])
        maggi = db.session.get(Product, seeded_shop["maggi_id"])

        # Lower rice stock to 10 kg to trigger depletion warning
        rice.stock_quantity = Decimal("10.000")

        # Previous 14d (days 15..25 ago): 2 rice sales total 2 kg
        _add_sale(seeded_shop["shop_id"], [(rice, 1, 90)], "cash", created_at=now - timedelta(days=18))
        _add_sale(seeded_shop["shop_id"], [(rice, 1, 90)], "cash", created_at=now - timedelta(days=20))

        # Current 14d (days 1..10 ago): 4 rice sales total 14 kg + sugar combo 2 times
        _add_sale(seeded_shop["shop_id"], [(rice, 4, 90), (sugar, 1, 44)], "cash", created_at=now - timedelta(days=2))
        _add_sale(seeded_shop["shop_id"], [(rice, 4, 90), (sugar, 2, 44)], "upi", created_at=now - timedelta(days=4))
        _add_sale(seeded_shop["shop_id"], [(rice, 3, 90)], "cash", created_at=now - timedelta(days=6))
        _add_sale(seeded_shop["shop_id"], [(rice, 3, 90)], "cash", created_at=now - timedelta(days=8))
        # Single maggi sale (insufficient for reliable prediction: 1 tx on 1 day)
        _add_sale(seeded_shop["shop_id"], [(maggi, 2, 14)], "cash", created_at=now - timedelta(days=3))
        db.session.commit()

        perf = get_product_performance(seeded_shop["shop_id"], days=14, now=now)
        assert perf["best_by_revenue"][0]["name"] == "Basmati Rice"
        assert any(p["name"] == "Basmati Rice" for p in perf["increasing_demand"])
        assert perf["frequent_combinations"][0]["products"] == ["Basmati Rice", "Sugar"]
        assert perf["frequent_combinations"][0]["count"] == 2

        inv = get_inventory_demand_patterns(seeded_shop["shop_id"], window_days=14, now=now)
        rice_inv = next(x for x in inv["products"] if x["name"] == "Basmati Rice")
        maggi_inv = next(x for x in inv["products"] if x["name"] == "Maggi")
        assert rice_inv["prediction_reliable"] is True
        assert rice_inv["predicted_daily_consumption"] == 1.0
        assert rice_inv["estimated_days_to_depletion"] == 10.0
        assert rice_inv["demand_trend"] == "increasing"

        # Maggi only had 1 tx -> unreliable prediction
        assert maggi_inv["prediction_reliable"] is False
        assert maggi_inv["estimated_days_to_depletion"] is None


def test_customer_payment_patterns_and_anomalies(app_instance, seeded_shop):
    now = datetime(2026, 11, 27, 10, 0, 0)
    with app_instance.app_context():
        rice = db.session.get(Product, seeded_shop["basmati_id"])
        ramesh = db.session.get(Customer, seeded_shop["ramesh_id"])
        mohan = db.session.get(Customer, seeded_shop["mohan_id"])

        # Overdue udhaar for Mohan (20 days ago, no payment after)
        _add_sale(seeded_shop["shop_id"], [(rice, 2, 90)], "udhaar", customer_id=mohan.id, created_at=now - timedelta(days=20))
        # Ramesh udhaar 5 days ago + partial payment 2 days ago (3 day lag)
        _add_sale(seeded_shop["shop_id"], [(rice, 5, 90)], "udhaar", customer_id=ramesh.id, created_at=now - timedelta(days=5))
        db.session.add(
            CustomerPayment(
                customer_id=ramesh.id,
                shop_id=seeded_shop["shop_id"],
                amount=Decimal("200.00"),
                payment_method="cash",
                created_at=now - timedelta(days=2),
            )
        )

        # Baseline normal sales + huge spike + duplicate within 60s for anomaly detection
        for d in range(1, 7):
            _add_sale(seeded_shop["shop_id"], [(rice, 1, 90)], "cash", created_at=now - timedelta(days=d))
        _add_sale(seeded_shop["shop_id"], [(rice, 12, 90)], "cash", created_at=now - timedelta(minutes=10))
        _add_sale(seeded_shop["shop_id"], [(rice, 1, 90)], "cash", created_at=now - timedelta(seconds=90))
        _add_sale(seeded_shop["shop_id"], [(rice, 1, 90)], "cash", created_at=now - timedelta(seconds=30))
        db.session.commit()

        cust_patterns = get_customer_payment_patterns(seeded_shop["shop_id"], days=30, now=now)
        assert cust_patterns["highest_outstanding"][0]["name"] == "Ramesh"
        assert cust_patterns["avg_repayment_days"] == 3.0
        assert any(c["name"] == "Mohan" for c in cust_patterns["overdue_customers"])
        assert any(c["name"] == "Ramesh" for c in cust_patterns["increasing_balances"])

        anomalies = detect_business_anomalies(seeded_shop["shop_id"], now=now)
        types = {a["type"] for a in anomalies}
        assert "unusual_transaction_amount" in types
        assert "potential_duplicate_transaction" in types
        for a in anomalies:
            assert all(k in a for k in ("what_changed", "baseline", "measured_difference", "why_flagged", "investigate_recommended"))


def test_profit_analysis_missing_costs_and_expenses_and_complete_data(app_instance, seeded_shop):
    now = datetime(2026, 11, 27, 10, 0, 0)
    with app_instance.app_context():
        rice = db.session.get(Product, seeded_shop["basmati_id"])  # cost=70, price=90
        no_cost_prod = Product(
            name="Loose Spice",
            cost_price=None,
            price=Decimal("100.00"),
            unit="kg",
            stock_quantity=Decimal("10.000"),
            shop_id=seeded_shop["shop_id"],
        )
        db.session.add(no_cost_prod)
        db.session.flush()

        # 1. Sale with missing cost_price item -> gross_profit MUST be None
        _add_sale(seeded_shop["shop_id"], [(rice, 2, 90), (no_cost_prod, 1, 100)], "cash", created_at=now - timedelta(days=1))
        db.session.commit()

        p_incomplete = get_profit_and_financial_analysis(seeded_shop["shop_id"], days=30, now=now)
        assert p_incomplete["gross_revenue"] == 280.0
        assert p_incomplete["full_cogs_available"] is False
        assert p_incomplete["gross_profit"] is None
        assert p_incomplete["net_profit"] is None
        assert "Loose Spice" in p_incomplete["missing_cost_products"]

        # 2. Fill missing cost_price -> gross_profit available, net_profit still None (no Expense records)
        no_cost_prod.cost_price = Decimal("60.00")
        db.session.commit()

        p_no_exp = get_profit_and_financial_analysis(seeded_shop["shop_id"], days=30, now=now)
        # COGS = 2*70 + 1*60 = 200; Gross profit = 280 - 200 = 80
        assert p_no_exp["full_cogs_available"] is True
        assert p_no_exp["cogs"] == 200.0
        assert p_no_exp["gross_profit"] == 80.0
        assert p_no_exp["net_profit"] is None

        # 3. Add Expense records -> net_profit = gross_profit - expenses
        db.session.add(Expense(shop_id=seeded_shop["shop_id"], category="Electricity", amount=Decimal("25.00"), created_at=now - timedelta(days=1)))
        db.session.commit()

        p_full = get_profit_and_financial_analysis(seeded_shop["shop_id"], days=30, now=now)
        assert p_full["total_expenses"] == 25.0
        assert p_full["net_profit"] == 55.0
        assert p_full["expense_breakdown"]["Electricity"] == 25.0


def test_multi_shop_isolation_and_voice_analytics_dashboard(app_instance, seeded_shop, monkeypatch):
    with app_instance.app_context():
        rice = db.session.get(Product, seeded_shop["basmati_id"])
        _add_sale(seeded_shop["shop_id"], [(rice, 3, 90)], "cash")

        # Create a second completely isolated shop
        shop_b = Shop(shop_name="Gupta Mart")
        db.session.add(shop_b)
        db.session.flush()
        owner_b = User(
            username="Gupta",
            email="gupta@shop.test",
            password_hash=generate_password_hash("password123"),
            role="owner",
            shop_id=shop_b.id,
        )
        prod_b = Product(
            name="Biscuit",
            cost_price=Decimal("8.00"),
            price=Decimal("10.00"),
            unit="packet",
            stock_quantity=Decimal("50.000"),
            shop_id=shop_b.id,
        )
        db.session.add_all([owner_b, prod_b])
        db.session.flush()
        _add_sale(shop_b.id, [(prod_b, 5, 10)], "upi")
        db.session.commit()
        shop_b_id = shop_b.id

    # Shop A analytics must not see Shop B's ₹50 Biscuit sale, and vice versa
    with app_instance.app_context():
        a_sales = get_sales_trends(seeded_shop["shop_id"], period="weekly")
        b_sales = get_sales_trends(shop_b_id, period="weekly")
        assert a_sales["current_revenue"] == 270.0
        assert b_sales["current_revenue"] == 50.0

    # Login as Shop A owner and check dashboard, /api/analytics/overview, and voice analytics query
    client = app_instance.test_client()
    client.post("/login", data={"email": "owner@shop.test", "password": "password123"})

    dash_resp = client.get("/dashboard")
    assert dash_resp.status_code == 200
    assert b"Business insights" in dash_resp.data
    assert b"Biscuit" not in dash_resp.data

    api_resp = client.get("/api/analytics/overview")
    assert api_resp.status_code == 200
    assert api_resp.get_json()["analytics"]["sales_weekly"]["current_revenue"] == 270.0

    monkeypatch.setattr(
        "routes.voice.transcribe_audio",
        lambda path, language_code="hi-IN": {
            "success": True,
            "transcript": "Is mahine sabse zyada kaunsa product bika?",
        },
    )
    monkeypatch.setattr("routes.voice.synthesize_speech", lambda text: b"mp3data")
    monkeypatch.setattr(
        "routes.voice.understand_user_message",
        lambda text, context=None, shop_context=None: {
            "intent": "query_records",
            "confidence": "high",
            "language": "hinglish",
            "addressed_assistant": False,
            "entities": {
                "customer": None,
                "items": [],
                "amount": None,
                "payment_method": None,
                "query_type": "product_performance",
                "period": "monthly",
                "calculation": None,
            },
            "missing_info": [],
            "needs_clarification": False,
            "clarification_reason": None,
            "response": None,
        },
    )
    monkeypatch.setenv("GNANI_API_KEY", "dummy")

    v_resp = client.post(
        "/voice/transcribe",
        data={"audio": (io.BytesIO(b"fakewav"), "q.wav")},
        content_type="multipart/form-data",
    )
    assert v_resp.status_code == 200
    v_data = v_resp.get_json()
    assert "Basmati Rice" in v_data["response"]
    assert v_data["conversation"]["details"]["best_by_revenue"][0]["name"] == "Basmati Rice"
