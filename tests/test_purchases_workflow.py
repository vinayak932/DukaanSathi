import io
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from werkzeug.security import generate_password_hash

from database.db import db
from database.models import (
    Product,
    PurchaseOrder,
    PurchaseOrderItem,
    PurchaseReceipt,
    Sale,
    SaleItem,
    Shop,
    Supplier,
    User,
)
from services.purchase_service import (
    DuplicateReceiptError,
    assign_product_supplier_and_reorder,
    cancel_purchase_order,
    create_or_update_supplier,
    create_purchase_order,
    mark_purchase_order_ordered,
    receive_purchase_order_goods,
    update_draft_purchase_order,
)
from services.reorder_service import get_shop_reorder_recommendations
from services.supplier_comm import ManualShareChannel, UNCONFIRMED_DISPATCH_DISCLAIMER


def _login(client, email, password="password123"):
    return client.post("/login", data={"email": email, "password": password}, follow_redirects=False)


def _add_historical_sale(shop_id, product, qty, days_ago=1):
    dt = datetime.utcnow() - timedelta(days=days_ago)
    q = Decimal(str(qty))
    lt = (q * Decimal(str(product.price))).quantize(Decimal("0.01"))
    sale = Sale(
        shop_id=shop_id,
        total_amount=lt,
        paid_amount=lt,
        payment_method="cash",
        created_at=dt,
    )
    db.session.add(sale)
    db.session.flush()
    db.session.add(
        SaleItem(
            sale_id=sale.id,
            product_id=product.id,
            product_name=product.name,
            quantity=q,
            unit=product.unit,
            unit_price=product.price,
            line_total=lt,
        )
    )
    return sale


def test_p9_smart_reorder_calculations_and_insufficient_history(app_instance, seeded_shop):
    now = datetime(2026, 11, 27, 10, 0, 0)
    with app_instance.app_context():
        basmati = db.session.get(Product, seeded_shop["basmati_id"])
        sugar = db.session.get(Product, seeded_shop["sugar_id"])
        maggi = db.session.get(Product, seeded_shop["maggi_id"])

        # Configure Basmati Rice: stock=6 kg, lead_time=3, safety_stock=4
        basmati.stock_quantity = Decimal("6.000")
        basmati.lead_time_days = 3
        basmati.safety_stock = Decimal("4.000")

        # 4 sales in 14d window totaling 28 kg => Avg Daily Demand = 2.000 kg/day
        # Reorder Point = 2.000 * 3 + 4.000 = 10.000 kg (actual_stock 6 <= 10 => low stock!)
        # Target (coverage 7d) = 2.000 * (3 + 7) + 4.000 = 24.000 kg => Suggested = 24 - 6 = 18.000 kg
        for idx, d in enumerate((2, 4, 7, 10)):
            s = _add_historical_sale(seeded_shop["shop_id"], basmati, 7, days_ago=d)
            s.created_at = now - timedelta(days=d)

        # Sugar: 1 sale only (insufficient history), stock=3 kg <= threshold=5 kg
        sugar.stock_quantity = Decimal("3.000")
        s_one = _add_historical_sale(seeded_shop["shop_id"], sugar, 1, days_ago=1)
        s_one.created_at = now - timedelta(days=1)

        # Maggi: high stock=100, 0 sales => never negative suggested quantity, not low-stock
        db.session.commit()

        plan = get_shop_reorder_recommendations(seeded_shop["shop_id"], window_days=14, coverage_days=7, now=now)
        by_id = {r["product_id"]: r for r in plan["all_products"]}

        rice_plan = by_id[basmati.id]
        assert rice_plan["actual_stock"] == Decimal("6.000")
        assert rice_plan["demand_reliable"] is True
        assert rice_plan["estimated_daily_demand"] == Decimal("2.000")
        assert rice_plan["reorder_point"] == Decimal("10.000")
        assert rice_plan["target_stock"] == Decimal("24.000")
        assert rice_plan["suggested_quantity"] == Decimal("18.000")
        assert rice_plan["reorder_basis"] == "demand_formula"
        assert rice_plan["is_low_stock"] is True

        sugar_plan = by_id[sugar.id]
        assert sugar_plan["demand_reliable"] is False
        assert sugar_plan["estimated_daily_demand"] is None
        assert sugar_plan["days_to_depletion"] is None
        assert sugar_plan["reorder_basis"] == "threshold_fallback"
        assert sugar_plan["is_low_stock"] is True
        assert sugar_plan["suggested_quantity"] == Decimal("7.000")  # 2 * threshold(5) - 3

        maggi_plan = by_id[maggi.id]
        assert maggi_plan["is_low_stock"] is False
        assert maggi_plan["suggested_quantity"] == Decimal("0.000")


def test_p9_supplier_shop_isolation_and_permissions(app_instance, seeded_shop):
    with app_instance.app_context():
        shop_b = Shop(shop_name="Gupta Store")
        db.session.add(shop_b)
        db.session.flush()
        owner_b = User(
            username="Gupta", email="gupta@shop.test",
            password_hash=generate_password_hash("password123"), role="owner", shop_id=shop_b.id,
        )
        sup_b = Supplier(shop_id=shop_b.id, supplier_name="ShopB Vendor", phone="9998887776")
        db.session.add_all([owner_b, sup_b])
        db.session.commit()
        sup_b_id = sup_b.id

    # Employee cannot create/edit suppliers, assign products, or create/send/receive POs
    emp = app_instance.test_client()
    _login(emp, "raju@shop.test")
    assert emp.get("/suppliers").status_code == 200
    assert emp.get("/purchases").status_code == 200
    assert emp.post("/suppliers", data={"supplier_name": "Unauthorized"}).status_code == 403
    assert emp.post("/purchases/create", json={"items": [{"product_id": seeded_shop["basmati_id"], "ordered_quantity": "5"}]}).status_code == 403

    # Owner can add/edit suppliers & assign preferred supplier within own shop only
    owner = app_instance.test_client()
    _login(owner, "owner@shop.test")
    r_add = owner.post("/suppliers", data={"supplier_name": "Agrawal Wholesale", "phone": "9876543210"}, follow_redirects=True)
    assert r_add.status_code == 200
    assert b"Agrawal Wholesale" in r_add.data

    with app_instance.app_context():
        sup_a = Supplier.query.filter_by(shop_id=seeded_shop["shop_id"], supplier_name="Agrawal Wholesale").first()
        assert sup_a is not None
        # Cross-shop supplier assignment rejected
        with pytest.raises(ValueError):
            assign_product_supplier_and_reorder(seeded_shop["shop_id"], seeded_shop["basmati_id"], supplier_id=sup_b_id)

        assign_product_supplier_and_reorder(
            seeded_shop["shop_id"], seeded_shop["basmati_id"],
            supplier_id=sup_a.id, lead_time_days=4, safety_stock="8.000",
        )
        basmati = db.session.get(Product, seeded_shop["basmati_id"])
        assert basmati.preferred_supplier_id == sup_a.id
        assert basmati.lead_time_days == 4
        assert Decimal(str(basmati.safety_stock)) == Decimal("8.000")

        # Cross-shop PO access returns 404
        po_a = create_purchase_order(
            seeded_shop["shop_id"],
            items_spec=[{"product_id": seeded_shop["basmati_id"], "ordered_quantity": "10", "purchase_price": "70"}],
            supplier_id=sup_a.id,
        )
        po_a_id = po_a.id

    owner_b_client = app_instance.test_client()
    _login(owner_b_client, "gupta@shop.test")
    assert owner_b_client.get(f"/purchases/{po_a_id}").status_code == 404
    assert owner_b_client.get(f"/purchases/{po_a_id}/download").status_code == 404
    assert owner_b_client.post(f"/purchases/{po_a_id}/send").status_code == 404


def test_p9_multi_item_po_receiving_cost_dedup_cancel_and_rollback(app_instance, seeded_shop, monkeypatch):
    with app_instance.app_context():
        sup = create_or_update_supplier(seeded_shop["shop_id"], "Mahajan Distributors", phone="9123456780")
        basmati = db.session.get(Product, seeded_shop["basmati_id"])  # stock 50, cost 70
        sugar = db.session.get(Product, seeded_shop["sugar_id"])      # stock 30, cost 38
        sup_id, b_id, s_id = sup.id, basmati.id, sugar.id

        # 1. Create Draft PO with 2 products — stock MUST NOT change
        po = create_purchase_order(
            seeded_shop["shop_id"],
            items_spec=[
                {"product_id": b_id, "ordered_quantity": "10.000", "purchase_price": "72.00"},
                {"product_id": s_id, "ordered_quantity": "20.000", "purchase_price": "39.00"},
            ],
            supplier_id=sup_id,
        )
        # Backend total: 10*72 + 20*39 = 720 + 780 = 1500.00
        assert Decimal(str(po.total_amount)) == Decimal("1500.00")
        assert po.status == "Draft"
        db.session.refresh(basmati); db.session.refresh(sugar)
        assert Decimal(str(basmati.stock_quantity)) == Decimal("50.000")
        assert Decimal(str(sugar.stock_quantity)) == Decimal("30.000")

        # 2. Edit Draft PO + Mark Ordered — stock still MUST NOT change
        po = update_draft_purchase_order(
            seeded_shop["shop_id"], po.id,
            items_updates=[{"product_id": b_id, "ordered_quantity": "12.000"}],
        )
        # 12*72 + 20*39 = 864 + 780 = 1644.00
        assert Decimal(str(po.total_amount)) == Decimal("1644.00")
        po = mark_purchase_order_ordered(seeded_shop["shop_id"], po.id)
        assert po.status == "Ordered"
        db.session.refresh(basmati)
        assert Decimal(str(basmati.stock_quantity)) == Decimal("50.000")

        # 3. Supplier communication check
        comm = ManualShareChannel().prepare_order_dispatch(po, "Sharma Kirana Store")
        assert comm["whatsapp_valid"] is True
        assert comm["whatsapp_url"].startswith("https://wa.me/919123456780?text=")
        assert comm["confirmed_by_supplier"] is False
        assert UNCONFIRMED_DISPATCH_DISCLAIMER == comm["disclaimer"]

        no_phone_sup = create_or_update_supplier(seeded_shop["shop_id"], "Cash Counter Vendor", phone="123")
        po_bad_phone = create_purchase_order(
            seeded_shop["shop_id"],
            items_spec=[{"product_id": b_id, "ordered_quantity": "5"}],
            supplier_id=no_phone_sup.id,
            status="Ordered",
        )
        assert ManualShareChannel().prepare_order_dispatch(po_bad_phone, "Sharma Kirana Store")["whatsapp_valid"] is False
        # Cancel Draft/Ordered cleanly with zero stock change
        po_bad_phone = cancel_purchase_order(seeded_shop["shop_id"], po_bad_phone.id)
        assert po_bad_phone.status == "Cancelled"
        db.session.refresh(basmati)
        assert Decimal(str(basmati.stock_quantity)) == Decimal("50.000")

        # 4. Partial receive (receive 5 kg Basmati @ verified ₹74.00, 20 kg Sugar @ ₹39.00)
        po, rec1 = receive_purchase_order_goods(
            seeded_shop["shop_id"], po.id,
            receipts_spec=[
                {"product_id": b_id, "received_quantity": "5.000", "purchase_price": "74.00"},
                {"product_id": s_id, "received_quantity": "20.000", "purchase_price": "39.00"},
            ],
            user_id=seeded_shop["owner_id"],
            idempotency_key="rec-key-1",
        )
        assert po.status == "Partially Received"
        db.session.refresh(basmati); db.session.refresh(sugar)
        assert Decimal(str(basmati.stock_quantity)) == Decimal("55.000")
        assert Decimal(str(basmati.cost_price)) == Decimal("74.00")
        assert Decimal(str(sugar.stock_quantity)) == Decimal("50.000")
        assert Decimal(str(sugar.cost_price)) == Decimal("39.00")

        # Cannot cancel after partial receiving
        with pytest.raises(ValueError):
            cancel_purchase_order(seeded_shop["shop_id"], po.id)

        # Duplicate receipt key blocked cleanly
        with pytest.raises(DuplicateReceiptError):
            receive_purchase_order_goods(
                seeded_shop["shop_id"], po.id,
                receipts_spec=[{"product_id": b_id, "received_quantity": "1.000"}],
                idempotency_key="rec-key-1",
            )
        db.session.refresh(basmati)
        assert Decimal(str(basmati.stock_quantity)) == Decimal("55.000")

        # Excessive / negative quantities rejected cleanly
        with pytest.raises(ValueError):
            receive_purchase_order_goods(
                seeded_shop["shop_id"], po.id,
                receipts_spec=[{"product_id": b_id, "received_quantity": "99.000"}],
            )
        with pytest.raises(ValueError):
            receive_purchase_order_goods(
                seeded_shop["shop_id"], po.id,
                receipts_spec=[{"product_id": b_id, "received_quantity": "-2"}],
            )

        # Simulated DB failure during receiving MUST rollback completely
        monkeypatch.setattr(db.session, "commit", lambda: (_ for _ in ()).throw(RuntimeError("Disk error")))
        with pytest.raises(RuntimeError):
            receive_purchase_order_goods(
                seeded_shop["shop_id"], po.id,
                receipts_spec=[{"product_id": b_id, "received_quantity": "7.000"}],
                idempotency_key="rec-key-fail",
            )
        monkeypatch.undo()
        db.session.refresh(basmati); db.session.refresh(po)
        assert Decimal(str(basmati.stock_quantity)) == Decimal("55.000")
        assert po.status == "Partially Received"

        # 5. Complete remaining receipt (7.000 kg Basmati) -> status becomes Received
        po, rec2 = receive_purchase_order_goods(
            seeded_shop["shop_id"], po.id,
            receipts_spec=[{"product_id": b_id, "received_quantity": "7.000"}],
            idempotency_key="rec-key-2",
        )
        assert po.status == "Received"
        db.session.refresh(basmati)
        assert Decimal(str(basmati.stock_quantity)) == Decimal("62.000")

        # Duplicate receiving on already-Received order blocked
        with pytest.raises(DuplicateReceiptError):
            receive_purchase_order_goods(
                seeded_shop["shop_id"], po.id,
                receipts_spec=[{"product_id": b_id, "received_quantity": "1.000"}],
                idempotency_key="rec-key-3",
            )


def test_p9_voice_purchase_workflow_clarification_and_confirmation(app_instance, seeded_shop, monkeypatch):
    with app_instance.app_context():
        basmati = db.session.get(Product, seeded_shop["basmati_id"])
        basmati.stock_quantity = Decimal("2.000")
        sup = create_or_update_supplier(seeded_shop["shop_id"], "Agrawal Traders", phone="9876501234")
        db.session.commit()

    client = app_instance.test_client()
    _login(client, "owner@shop.test")

    def _voice_call(transcript_txt, fake_nlu):
        monkeypatch.setattr(
            "routes.voice.transcribe_audio",
            lambda path, language_code="hi-IN": {"success": True, "transcript": transcript_txt},
        )
        monkeypatch.setattr("routes.voice.synthesize_speech", lambda text: b"MP3DATA")
        monkeypatch.setattr("routes.voice.understand_user_message", fake_nlu)
        return client.post(
            "/voice/transcribe",
            data={"audio": (io.BytesIO(b"RIFFfakewavdata"), "cmd.wav")},
            content_type="multipart/form-data",
        )

    # 1. Reorder recommendation with ambiguous "chawal" -> clarifies product
    r_rec = _voice_call(
        "Chawal kitna order karna chahiye?",
        lambda text, context=None, shop_context=None: {
            "intent": "query_records", "confidence": "high", "language": "hinglish",
            "addressed_assistant": False,
            "entities": {
                "customer": None, "supplier": None,
                "items": [{"product": "chawal", "quantity": None, "unit": None, "pack_name": None}],
                "amount": None, "payment_method": None, "query_type": "reorder_recommendation",
                "period": None, "calculation": None,
            },
            "missing_info": [], "needs_clarification": False, "clarification_reason": None, "response": None,
        },
    )
    assert r_rec.status_code == 200
    assert "Basmati Rice" in r_rec.get_json()["response"] and "Kolam Rice" in r_rec.get_json()["response"]

    # 2. Ask Chotu to create purchase list -> must ask explicit confirmation first (0 POs created yet)
    r_list = _voice_call(
        "Mere liye purchase list bana do",
        lambda text, context=None, shop_context=None: {
            "intent": "manage_purchase", "confidence": "high", "language": "hinglish",
            "addressed_assistant": False,
            "entities": {
                "customer": None, "supplier": None, "items": [], "amount": None,
                "payment_method": None, "query_type": "create_draft", "period": None, "calculation": None,
            },
            "missing_info": [], "needs_clarification": False, "clarification_reason": None, "response": None,
        },
    )
    assert r_list.status_code == 200
    assert "Haan ya nahi" in r_list.get_json()["response"]
    with app_instance.app_context():
        assert PurchaseOrder.query.filter_by(shop_id=seeded_shop["shop_id"]).count() == 0

    # Confirm draft creation ("haan")
    r_confirm = _voice_call("haan", lambda *a, **kw: {})
    assert r_confirm.status_code == 200
    assert "Draft purchase order" in r_confirm.get_json()["response"]
    with app_instance.app_context():
        po = PurchaseOrder.query.filter_by(shop_id=seeded_shop["shop_id"]).first()
        assert po is not None and po.status == "Draft"
        # Stock still 2.000 (unchanged!)
        assert Decimal(str(db.session.get(Product, seeded_shop["basmati_id"]).stock_quantity)) == Decimal("2.000")

    # 3. Edit draft: "Is order mein 10 kilo sugar aur add karo" + "haan"
    r_add = _voice_call(
        "Is order mein 10 kilo sugar aur add karo",
        lambda text, context=None, shop_context=None: {
            "intent": "manage_purchase", "confidence": "high", "language": "hinglish",
            "addressed_assistant": False,
            "entities": {
                "customer": None, "supplier": None,
                "items": [{"product": "sugar", "quantity": 10, "unit": "kg", "pack_name": None}],
                "amount": None, "payment_method": None, "query_type": "add_to_draft",
                "period": None, "calculation": None,
            },
            "missing_info": [], "needs_clarification": False, "clarification_reason": None, "response": None,
        },
    )
    assert r_add.status_code == 200 and "add kar doon" in r_add.get_json()["response"]
    r_add_ok = _voice_call("haan", lambda *a, **kw: {})
    assert r_add_ok.status_code == 200 and "update ho gaya" in r_add_ok.get_json()["response"]

    # 4. Prepare to send to supplier -> asks supplier/confirmation -> "Agrawal Traders" -> "haan"
    r_send = _voice_call(
        "Supplier ko order bhejne ke liye taiyar karo",
        lambda text, context=None, shop_context=None: {
            "intent": "manage_purchase", "confidence": "high", "language": "hinglish",
            "addressed_assistant": False,
            "entities": {
                "customer": None, "supplier": None, "items": [], "amount": None,
                "payment_method": None, "query_type": "send_order", "period": None, "calculation": None,
            },
            "missing_info": [], "needs_clarification": False, "clarification_reason": None, "response": None,
        },
    )
    assert r_send.status_code == 200 and "Agrawal Traders" in r_send.get_json()["response"]
    r_pick_sup = _voice_call("Agrawal Traders", lambda *a, **kw: {})
    assert r_pick_sup.status_code == 200 and "Ordered mark kar doon" in r_pick_sup.get_json()["response"]
    r_send_ok = _voice_call("haan", lambda *a, **kw: {})
    assert r_send_ok.status_code == 200 and "Ordered mark ho gaya" in r_send_ok.get_json()["response"]

    # 5. Query receiving status: "Kitna stock receive hua?"
    r_recv_q = _voice_call(
        "Kitna stock receive hua?",
        lambda text, context=None, shop_context=None: {
            "intent": "query_records", "confidence": "high", "language": "hinglish",
            "addressed_assistant": False,
            "entities": {
                "customer": None, "supplier": None, "items": [], "amount": None,
                "payment_method": None, "query_type": "receiving_status", "period": None, "calculation": None,
            },
            "missing_info": [], "needs_clarification": False, "clarification_reason": None, "response": None,
        },
    )
    assert r_recv_q.status_code == 200
    assert "Ordered" in r_recv_q.get_json()["response"]
    assert "received" in r_recv_q.get_json()["response"]
