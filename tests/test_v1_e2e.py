import base64
import io
from decimal import Decimal

import pytest
from flask import Flask
from flask_login import LoginManager
from werkzeug.security import generate_password_hash

from database.db import db
from database.models import (
    ConversationState,
    Customer,
    CustomerPayment,
    Product,
    Sale,
    SaleItem,
    Shop,
    User,
)
from routes.auth import auth
from routes.employees import employees
from routes.shop_data import shop_data
from routes.voice import voice
from services.calculator import handle_calculation_request
from services.conversation_manager import (
    begin_payment_conversation,
    begin_product_clarification,
    begin_sale,
    handle_conversation_reply,
    handle_payment_reply,
)
from services.entity_resolver import resolve_llm_entities
from services.sales_services import DuplicateTransactionError, record_confirmed_sale


def _nlu_payload(
    intent,
    customer=None,
    items=None,
    amount=None,
    payment_method=None,
    query_type=None,
    calculation=None,
    addressed_assistant=False,
    confidence="high",
    response=None,
):
    return {
        "intent": intent,
        "confidence": confidence,
        "language": "hinglish",
        "addressed_assistant": addressed_assistant,
        "entities": {
            "customer": customer,
            "items": items or [],
            "amount": amount,
            "payment_method": payment_method,
            "query_type": query_type,
            "calculation": calculation,
        },
        "missing_info": [],
        "needs_clarification": False,
        "clarification_reason": None,
        "response": response,
    }


def _login_owner(client):
    return client.post(
        "/login",
        data={"email": "owner@shop.test", "password": "password123"},
        follow_redirects=False,
    )


def _post_voice(client, monkeypatch, transcript_text, nlu_fn):
    monkeypatch.setattr(
        "routes.voice.transcribe_audio",
        lambda path, language_code="hi-IN": {
            "success": True,
            "transcript": transcript_text,
            "model": "prisma-v1",
            "processing_time": 0.1,
            "end_to_end_latency": 0.2,
        },
    )
    monkeypatch.setattr(
        "routes.voice.synthesize_speech",
        lambda text: b"RIFFfakewavdata",
    )
    monkeypatch.setattr("routes.voice.understand_user_message", nlu_fn)
    monkeypatch.setenv("GNANI_API_KEY", "dummy-gnani-key")

    return client.post(
        "/voice/transcribe",
        data={"audio": (io.BytesIO(b"fake-audio-bytes"), "cmd.wav")},
        content_type="multipart/form-data",
    )


# 1. Record a sale for an existing customer + 13. Verify DB changes
def test_01_record_sale_existing_customer_and_db_changes(app_instance, seeded_shop):
    with app_instance.app_context():
        products = Product.query.filter_by(shop_id=seeded_shop["shop_id"]).all()
        customers = Customer.query.filter_by(shop_id=seeded_shop["shop_id"]).all()

        nlu = _nlu_payload(
            "record_sale",
            customer="Ramesh",
            items=[{"product": "Sugar", "quantity": 2, "unit": "kg", "pack_name": None}],
            payment_method="cash",
        )
        entities = resolve_llm_entities(nlu, products, customers, transcript="Ramesh ko 2 kg sugar cash de do")
        res = begin_sale(seeded_shop["owner_id"], seeded_shop["shop_id"], entities, products, customers)

        assert res["status"] == "COMPLETED"
        assert res["total_amount"] == "88.00"

        sugar = db.session.get(Product, seeded_shop["sugar_id"])
        assert Decimal(str(sugar.stock_quantity)) == Decimal("28.000")

        sale = db.session.get(Sale, res["sale_id"])
        assert sale is not None
        assert sale.customer_id == seeded_shop["ramesh_id"]
        assert sale.payment_method == "cash"
        assert len(sale.items) == 1
        assert sale.items[0].product_name == "Sugar"


# 2. Address Chotu without extracting Chotu as the customer
def test_02_address_chotu_without_extracting_as_customer(app_instance, seeded_shop, monkeypatch):
    with app_instance.app_context():
        # Even if a customer named Chotu DOES exist in DB, vocative "Chotu, ..." must NOT extract Chotu.
        chotu_cust = Customer(name="Chotu", shop_id=seeded_shop["shop_id"], outstanding_balance=Decimal("100.00"))
        db.session.add(chotu_cust)
        db.session.commit()

    client = app_instance.test_client()
    _login_owner(client)

    resp = _post_voice(
        client,
        monkeypatch,
        "Chotu, aaj ki sale kitni hui?",
        lambda text, context=None, shop_context=None: _nlu_payload(
            "query_records",
            customer=None,
            query_type="sales_summary",
            addressed_assistant=True,
        ),
    )
    data = resp.get_json()
    assert resp.status_code == 200
    assert data["success"] is True
    assert "कुल बिक्री" in data["response"]
    assert "Chotu" not in data["response"]

    # Also ensure resolver rejects false positive if LLM accidentally put "Chotu" on a vocative sentence
    with app_instance.app_context():
        customers = Customer.query.filter_by(shop_id=seeded_shop["shop_id"]).all()
        products = Product.query.filter_by(shop_id=seeded_shop["shop_id"]).all()
        nlu_bad = _nlu_payload("query_records", customer="Chotu", addressed_assistant=True)
        resolved = resolve_llm_entities(nlu_bad, products, customers, transcript="Chotu, aaj ki sale kitni hui?")
        assert resolved["customer"] is None
        assert resolved["customer_status"] == "NOT_PROVIDED"


# 3. Correctly extract Ramesh from a sentence addressed to Chotu
def test_03_extract_ramesh_when_addressed_to_chotu(app_instance, seeded_shop):
    with app_instance.app_context():
        # Even if DB also has a customer named Chotu, "Chotu, Ramesh ko..." must select Ramesh.
        db.session.add(Customer(name="Chotu", shop_id=seeded_shop["shop_id"]))
        db.session.commit()

        products = Product.query.filter_by(shop_id=seeded_shop["shop_id"]).all()
        customers = Customer.query.filter_by(shop_id=seeded_shop["shop_id"]).all()

        nlu = _nlu_payload(
            "record_sale",
            customer="Ramesh",
            items=[{"product": "Basmati Rice", "quantity": 2, "unit": "kg", "pack_name": None}],
            payment_method="cash",
            addressed_assistant=True,
        )
        entities = resolve_llm_entities(
            nlu, products, customers, transcript="Chotu, Ramesh ko 2 kg Basmati Rice de do"
        )
        assert entities["customer"] is not None
        assert entities["customer"].name == "Ramesh"


# 4. Multiple natural variations & Devanagari transliteration without hardcoded sentence regexes
def test_04_natural_variations_and_devanagari_entities(app_instance, seeded_shop):
    with app_instance.app_context():
        products = Product.query.filter_by(shop_id=seeded_shop["shop_id"]).all()
        customers = Customer.query.filter_by(shop_id=seeded_shop["shop_id"]).all()

        variants = [
            ("Ramesh ko 2 kilo Sugar de do", "Ramesh", "Sugar"),
            ("Ramesh ke naam 2 kg cheeni laga do", "Ramesh", "Sugar"),
            ("Do kilo sugar Ramesh ko diya hai", "Ramesh", "Sugar"),
            ("रमेश ने 2 किलो चीनी खरीदा", "रमेश", "चीनी"),
        ]
        for idx, (transcript, cust_txt, prod_txt) in enumerate(variants, start=1):
            nlu = _nlu_payload(
                "record_sale",
                customer=cust_txt,
                items=[{"product": prod_txt, "quantity": idx, "unit": "kg", "pack_name": None}],
                payment_method="cash",
            )
            entities = resolve_llm_entities(nlu, products, customers, transcript=transcript)
            assert entities["customer"].id == seeded_shop["ramesh_id"]
            assert entities["product"].id == seeded_shop["sugar_id"]
            assert entities["quantity"] == Decimal(str(idx))


# 5. Record a customer repayment (one-shot & multi-turn)
def test_05_customer_repayment_one_shot_and_multiturn(app_instance, seeded_shop):
    with app_instance.app_context():
        customers = Customer.query.filter_by(shop_id=seeded_shop["shop_id"]).all()

        # One-shot repayment (previously broken!)
        res1 = begin_payment_conversation(
            user_id=seeded_shop["owner_id"],
            shop_id=seeded_shop["shop_id"],
            transcript="Ramesh ne 300 rupaye cash wapas kiye",
            entities={"customer": "Ramesh", "amount": 300, "payment_method": "cash"},
            customers=customers,
        )
        assert res1["status"] == "PAYMENT_RECORDED"
        ramesh = db.session.get(Customer, seeded_shop["ramesh_id"])
        assert Decimal(str(ramesh.outstanding_balance)) == Decimal("500.00")

        # Multi-turn repayment
        res2 = begin_payment_conversation(
            user_id=seeded_shop["owner_id"],
            shop_id=seeded_shop["shop_id"],
            transcript="Mohan ne 150 rupaye diye",
            entities={"customer": "Mohan", "amount": 150, "payment_method": None},
            customers=customers,
        )
        assert res2["status"] == "CONTINUE"
        res3 = handle_payment_reply(
            user_id=seeded_shop["owner_id"],
            shop_id=seeded_shop["shop_id"],
            reply="UPI se",
            customers=customers,
            nlu_result=_nlu_payload("record_payment", payment_method="upi"),
        )
        assert res3["status"] == "PAYMENT_RECORDED"
        mohan = db.session.get(Customer, seeded_shop["mohan_id"])
        assert Decimal(str(mohan.outstanding_balance)) == Decimal("200.00")
        assert CustomerPayment.query.filter_by(shop_id=seeded_shop["shop_id"]).count() == 2


# 6. Distinguish repayment from credit sale
def test_06_distinguish_credit_sale_from_repayment(app_instance, seeded_shop):
    with app_instance.app_context():
        products = Product.query.filter_by(shop_id=seeded_shop["shop_id"]).all()
        customers = Customer.query.filter_by(shop_id=seeded_shop["shop_id"]).all()

        # Credit sale: "Ramesh ko 500 rupaye ka samaan (Sugar) udhaar diya"
        sale_nlu = _nlu_payload(
            "record_sale",
            customer="Ramesh",
            items=[{"product": "Sugar", "quantity": 5, "unit": "kg", "pack_name": None}],
            payment_method="udhaar",
        )
        sale_entities = resolve_llm_entities(sale_nlu, products, customers)
        sale_res = begin_sale(seeded_shop["owner_id"], seeded_shop["shop_id"], sale_entities, products, customers)
        assert sale_res["status"] == "COMPLETED"
        ramesh = db.session.get(Customer, seeded_shop["ramesh_id"])
        # 800 + (5 * 44 = 220) = 1020
        assert Decimal(str(ramesh.outstanding_balance)) == Decimal("1020.00")

        # Repayment: "Ramesh ne 500 rupaye udhaar chukaya"
        pay_res = begin_payment_conversation(
            user_id=seeded_shop["owner_id"],
            shop_id=seeded_shop["shop_id"],
            transcript="Ramesh ne 500 rupaye udhaar chukaya",
            entities={"customer": "Ramesh", "amount": 500, "payment_method": "cash"},
            customers=customers,
        )
        assert pay_res["status"] == "PAYMENT_RECORDED"
        db.session.refresh(ramesh)
        assert Decimal(str(ramesh.outstanding_balance)) == Decimal("520.00")


# 7. Query daily sales using natural Hindi & 8. Query customer outstanding balances
def test_07_and_08_query_sales_and_customer_balances(app_instance, seeded_shop, monkeypatch):
    with app_instance.app_context():
        sale = Sale(
            shop_id=seeded_shop["shop_id"],
            customer_id=seeded_shop["ramesh_id"],
            total_amount=Decimal("250.00"),
            paid_amount=Decimal("250.00"),
            payment_method="upi",
        )
        db.session.add(sale)
        db.session.commit()

    client = app_instance.test_client()
    _login_owner(client)

    # 7. Daily sales query
    r_sales = _post_voice(
        client,
        monkeypatch,
        "Aaj ki UPI बिक्री kitni hui?",
        lambda text, context=None, shop_context=None: _nlu_payload(
            "query_records", query_type="sales_summary", payment_method="upi"
        ),
    )
    assert r_sales.status_code == 200
    assert "250.00" in r_sales.get_json()["response"]

    # 8. Customer balance query (with Chotu vocative + Devanagari Mohan)
    r_bal = _post_voice(
        client,
        monkeypatch,
        "Chotu, मोहन का balance batao",
        lambda text, context=None, shop_context=None: _nlu_payload(
            "query_records", customer="मोहन", query_type="customer_balance", addressed_assistant=True
        ),
    )
    assert r_bal.status_code == 200
    bal_resp = r_bal.get_json()["response"]
    assert "Mohan" in bal_resp
    assert "350.00" in bal_resp


# 9. Handle unknown products and resume pending sales
def test_09_unknown_product_creation_and_resume_sale(app_instance, seeded_shop, monkeypatch):
    monkeypatch.setattr("services.conversation.extract_conversation_slots", lambda **kwargs: {})
    monkeypatch.setattr("services.product_conversation.extract_conversation_slots", lambda **kwargs: {})

    with app_instance.app_context():
        products = Product.query.filter_by(shop_id=seeded_shop["shop_id"]).all()
        customers = Customer.query.filter_by(shop_id=seeded_shop["shop_id"]).all()

        nlu = _nlu_payload(
            "record_sale",
            customer="Ramesh",
            items=[{"product": "Kesar Badam", "quantity": 2, "unit": "kg", "pack_name": None}],
            payment_method="udhaar",
        )
        entities = resolve_llm_entities(nlu, products, customers)
        res1 = begin_sale(seeded_shop["owner_id"], seeded_shop["shop_id"], entities, products, customers)
        assert res1["status"] == "CONTINUE"
        assert "add kar doon" in res1["response"]

        # Approve product creation
        res2 = handle_conversation_reply(seeded_shop["owner_id"], seeded_shop["shop_id"], "haan", products, customers)
        assert res2["status"] == "CONTINUE"  # asks cost price (unit kg already known!)

        res3 = handle_conversation_reply(seeded_shop["owner_id"], seeded_shop["shop_id"], "400", products, customers)
        assert res3["status"] == "CONTINUE"  # asks selling price

        res4 = handle_conversation_reply(seeded_shop["owner_id"], seeded_shop["shop_id"], "500", products, customers)
        assert res4["status"] == "CONTINUE"  # asks stock

        res5 = handle_conversation_reply(seeded_shop["owner_id"], seeded_shop["shop_id"], "10", products, customers)
        assert res5["status"] == "COMPLETED"
        assert res5["total_amount"] == "1000.00"

        created = Product.query.filter_by(shop_id=seeded_shop["shop_id"], name="Kesar Badam").first()
        assert created is not None
        assert Decimal(str(created.stock_quantity)) == Decimal("8.000")

        ramesh = db.session.get(Customer, seeded_shop["ramesh_id"])
        assert Decimal(str(ramesh.outstanding_balance)) == Decimal("1800.00")


# 10. Handle missing quantities
def test_10_handle_missing_quantity(app_instance, seeded_shop, monkeypatch):
    monkeypatch.setattr("services.conversation.extract_conversation_slots", lambda **kwargs: {})

    with app_instance.app_context():
        products = Product.query.filter_by(shop_id=seeded_shop["shop_id"]).all()
        customers = Customer.query.filter_by(shop_id=seeded_shop["shop_id"]).all()

        nlu = _nlu_payload(
            "record_sale",
            customer="Ramesh",
            items=[{"product": "Sugar", "quantity": None, "unit": None, "pack_name": None}],
            payment_method="cash",
        )
        entities = resolve_llm_entities(nlu, products, customers)
        res1 = begin_sale(seeded_shop["owner_id"], seeded_shop["shop_id"], entities, products, customers)
        assert res1["status"] == "CONTINUE"
        assert "quantity" in res1["response"].lower()

        res2 = handle_conversation_reply(
            seeded_shop["owner_id"], seeded_shop["shop_id"], "दो किलो", products, customers
        )
        assert res2["status"] == "COMPLETED"
        assert res2["total_amount"] == "88.00"


# 11. Handle similar customer and product names
def test_11_similar_customer_and_product_names(app_instance, seeded_shop, monkeypatch):
    monkeypatch.setattr("services.conversation.extract_conversation_slots", lambda **kwargs: {})

    with app_instance.app_context():
        db.session.add_all([
            Customer(name="Amit Kumar", shop_id=seeded_shop["shop_id"]),
            Customer(name="Amit Verma", shop_id=seeded_shop["shop_id"]),
        ])
        db.session.commit()

        products = Product.query.filter_by(shop_id=seeded_shop["shop_id"]).all()
        customers = Customer.query.filter_by(shop_id=seeded_shop["shop_id"]).all()

        # Ambiguous product ("rice" -> Basmati Rice vs Kolam Rice) & ambiguous customer ("Amit")
        nlu = _nlu_payload(
            "record_sale",
            customer="Amit",
            items=[{"product": "rice", "quantity": 2, "unit": "kg", "pack_name": None}],
            payment_method="cash",
        )
        entities = resolve_llm_entities(nlu, products, customers)
        assert entities["product_status"] == "AMBIGUOUS"
        assert entities["customer_status"] == "AMBIGUOUS"

        res1 = begin_product_clarification(seeded_shop["owner_id"], seeded_shop["shop_id"], entities)
        assert res1["status"] == "CONTINUE"
        assert "Basmati Rice" in res1["response"] and "Kolam Rice" in res1["response"]

        # Clarify product -> now asks ambiguous customer
        res2 = handle_conversation_reply(
            seeded_shop["owner_id"], seeded_shop["shop_id"], "Basmati Rice", products, customers
        )
        assert res2["status"] == "CONTINUE"
        assert "Amit Kumar" in res2["response"] and "Amit Verma" in res2["response"]

        # Clarify customer (needs_confirmation due to partial/clarification or completes cleanly)
        res3 = handle_conversation_reply(
            seeded_shop["owner_id"], seeded_shop["shop_id"], "Amit Verma", products, customers
        )
        if res3["status"] == "CONTINUE":
            res3 = handle_conversation_reply(
                seeded_shop["owner_id"], seeded_shop["shop_id"], "haan", products, customers
            )
        assert res3["status"] == "COMPLETED"
        assert res3["total_amount"] == "180.00"


# 12. Support pack pricing, fractional quantities, unit conversion, and calculate
def test_12_pack_pricing_fractional_quantities_and_calculate(app_instance, seeded_shop, monkeypatch):
    monkeypatch.setattr("services.conversation.extract_conversation_slots", lambda **kwargs: {})

    with app_instance.app_context():
        products = Product.query.filter_by(shop_id=seeded_shop["shop_id"]).all()
        customers = Customer.query.filter_by(shop_id=seeded_shop["shop_id"]).all()

        # A. Pack sale (2 x 5 kg bag of Basmati Rice @ 425 = 850, deducts 10 kg)
        nlu_pack = _nlu_payload(
            "record_sale",
            customer="Ramesh",
            items=[{"product": "Basmati Rice", "quantity": 2, "unit": "bag", "pack_name": "5 kg bag"}],
            payment_method="cash",
        )
        entities_pack = resolve_llm_entities(nlu_pack, products, customers)
        res_pack = begin_sale(seeded_shop["owner_id"], seeded_shop["shop_id"], entities_pack, products, customers)
        assert res_pack["status"] == "COMPLETED"
        assert res_pack["total_amount"] == "850.00"

        basmati = db.session.get(Product, seeded_shop["basmati_id"])
        assert Decimal(str(basmati.stock_quantity)) == Decimal("40.000")
        sale_item = SaleItem.query.filter_by(sale_id=res_pack["sale_id"]).first()
        assert sale_item.pack_name == "5 kg bag"

        # B. Fractional quantity via unit conversion (500 g -> 0.5 kg, triggers confirmation)
        nlu_frac = _nlu_payload(
            "record_sale",
            items=[{"product": "Sugar", "quantity": 500, "unit": "g", "pack_name": None}],
            payment_method="cash",
        )
        entities_frac = resolve_llm_entities(nlu_frac, products, customers)
        res_frac = begin_sale(seeded_shop["owner_id"], seeded_shop["shop_id"], entities_frac, products, customers)
        assert res_frac["status"] == "CONTINUE"
        assert "Confirm kar doon?" in res_frac["response"]

        res_frac_ok = handle_conversation_reply(
            seeded_shop["owner_id"], seeded_shop["shop_id"], "confirm", products, customers
        )
        assert res_frac_ok["status"] == "COMPLETED"
        assert res_frac_ok["total_amount"] == "22.00"

        # C. Deterministic calculation intent
        calc_prod = handle_calculation_request(
            _nlu_payload("calculate", items=[{"product": "Basmati Rice", "quantity": 1.5, "unit": "kg", "pack_name": None}]),
            products,
        )
        assert calc_prod["status"] == "CALCULATION_COMPLETED"
        assert "135.00" in calc_prod["response"]

        calc_math = handle_calculation_request(
            _nlu_payload("calculate", calculation="250 + 175"),
            products,
        )
        assert calc_math["status"] == "CALCULATION_COMPLETED"
        assert "425" in calc_math["response"]


# 14. Prevent duplicate transactions
def test_14_prevent_duplicate_transactions(app_instance, seeded_shop):
    with app_instance.app_context():
        pending = {
            "customer_id": seeded_shop["ramesh_id"],
            "payment_method": "cash",
            "items": [{
                "product_id": seeded_shop["sugar_id"],
                "quantity": "2",
                "unit": "kg",
            }],
        }
        sale1 = record_confirmed_sale(seeded_shop["owner_id"], seeded_shop["shop_id"], pending)
        assert sale1.id is not None

        with pytest.raises(DuplicateTransactionError):
            record_confirmed_sale(seeded_shop["owner_id"], seeded_shop["shop_id"], pending)

        assert Sale.query.filter_by(shop_id=seeded_shop["shop_id"]).count() == 1


# 15. Verify persistence after restarting the application
def test_15_persistence_across_app_restart(tmp_path, monkeypatch):
    from app import create_app

    db_file = tmp_path / "restart_persist.db"
    monkeypatch.setattr("services.conversation.extract_conversation_slots", lambda **kwargs: {})

    def _build_fresh_app():
        return create_app(
            test_config={
                "TESTING": True,
                "SECRET_KEY": "restart-test-secret",
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_file}",
            }
        )

    app1 = _build_fresh_app()
    with app1.app_context():
        shop = Shop(shop_name="Persist Mart")
        db.session.add(shop)
        db.session.flush()
        owner = User(
            username="Owner",
            email="p@test.com",
            password_hash=generate_password_hash("password123"),
            role="owner",
            shop_id=shop.id,
        )
        prod = Product(
            name="Sugar",
            cost_price=Decimal("35.00"),
            price=Decimal("40.00"),
            unit="kg",
            stock_quantity=Decimal("20.000"),
            shop_id=shop.id,
        )
        cust = Customer(name="Ramesh", shop_id=shop.id)
        db.session.add_all([owner, prod, cust])
        db.session.commit()

        # Start an incomplete conversation before "restart"
        entities = resolve_llm_entities(
            _nlu_payload(
                "record_sale",
                customer="Ramesh",
                items=[{"product": "Sugar", "quantity": None, "unit": None, "pack_name": None}],
                payment_method="cash",
            ),
            [prod],
            [cust],
        )
        res = begin_sale(owner.id, shop.id, entities, [prod], [cust])
        assert res["status"] == "CONTINUE"
        owner_id, shop_id, prod_id = owner.id, shop.id, prod.id
        db.session.remove()
        db.engine.dispose()

    # Simulate fresh process / app restart
    app2 = _build_fresh_app()
    with app2.app_context():
        assert ConversationState.query.filter_by(user_id=owner_id, shop_id=shop_id, state="active").count() == 1
        products = Product.query.filter_by(shop_id=shop_id).all()
        customers = Customer.query.filter_by(shop_id=shop_id).all()

        res2 = handle_conversation_reply(owner_id, shop_id, "3 kg", products, customers)
        assert res2["status"] == "COMPLETED"
        assert res2["total_amount"] == "120.00"

        updated_prod = db.session.get(Product, prod_id)
        assert Decimal(str(updated_prod.stock_quantity)) == Decimal("17.000")
        db.session.remove()
        db.engine.dispose()


# 16. Verify the complete voice interaction pipeline (/voice/transcribe STT -> NLU -> DB -> TTS)
def test_16_complete_voice_pipeline_endpoint(app_instance, seeded_shop, monkeypatch):
    client = app_instance.test_client()
    login_resp = _login_owner(client)
    assert login_resp.status_code in (200, 302)

    resp = _post_voice(
        client,
        monkeypatch,
        "Chotu, Ramesh ko 2 kilo Sugar udhaar de do",
        lambda text, context=None, shop_context=None: _nlu_payload(
            "record_sale",
            customer="Ramesh",
            items=[{"product": "Sugar", "quantity": 2, "unit": "kg", "pack_name": None}],
            payment_method="udhaar",
            addressed_assistant=True,
        ),
    )

    assert resp.status_code == 200
    payload = resp.get_json()
    assert payload["success"] is True
    assert payload["transcript"] == "Chotu, Ramesh ko 2 kilo Sugar udhaar de do"
    assert payload["conversation"]["status"] == "COMPLETED"
    assert payload["conversation"]["total_amount"] == "88.00"
    assert base64.b64decode(payload["audio"]) == b"RIFFfakewavdata"

    with app_instance.app_context():
        ramesh = db.session.get(Customer, seeded_shop["ramesh_id"])
        assert Decimal(str(ramesh.outstanding_balance)) == Decimal("888.00")


def test_17_chotu_ambiguous_customer_and_employee_missing_product_recovery(app_instance, seeded_shop, monkeypatch):
    from services.llm_service import validate_result

    monkeypatch.setattr("services.conversation.extract_conversation_slots", lambda **kwargs: {})

    # 1. Validate Groq structured NLU JSON contract
    validated = validate_result({
        "intent": "record_sale",
        "confidence": "high",
        "language": "hinglish",
        "addressed_assistant": True,
        "entities": {
            "customer": "Ramesh",
            "items": [{"product": "Sugar", "quantity": "2", "unit": "kg", "pack_name": None}],
            "amount": None,
            "payment_method": "GPay",
            "query_type": None,
            "calculation": None,
        },
        "missing_info": [],
        "needs_clarification": False,
        "clarification_reason": None,
        "response": None,
    })
    assert validated["entities"]["payment_method"] == "upi"
    assert validated["addressed_assistant"] is True

    with app_instance.app_context():
        products = Product.query.filter_by(shop_id=seeded_shop["shop_id"]).all()
        customers = Customer.query.filter_by(shop_id=seeded_shop["shop_id"]).all()

        # 2. "Chotu ko 2 kg Sugar cash de do" when Chotu is NOT in DB -> asks clarification instead of creating Chotu
        nlu_chotu = _nlu_payload(
            "record_sale",
            customer="Chotu",
            items=[{"product": "Sugar", "quantity": 2, "unit": "kg", "pack_name": None}],
            payment_method="cash",
        )
        entities_chotu = resolve_llm_entities(
            nlu_chotu, products, customers, transcript="Chotu ko 2 kg Sugar cash de do"
        )
        assert entities_chotu["customer_status"] == "CHOTU_AMBIGUOUS"

        res_chotu = begin_sale(seeded_shop["owner_id"], seeded_shop["shop_id"], entities_chotu, products, customers)
        assert res_chotu["status"] == "CONTINUE"
        assert "walk-in" in res_chotu["response"].lower()

        res_walkin = handle_conversation_reply(
            seeded_shop["owner_id"], seeded_shop["shop_id"], "walk-in sale hai", products, customers
        )
        assert res_walkin["status"] == "COMPLETED"

        # 3. Employee blocked from adding unknown product can recover with existing product
        nlu_emp = _nlu_payload(
            "record_sale",
            customer="Ramesh",
            items=[{"product": "Unknown Item", "quantity": 2, "unit": "kg", "pack_name": None}],
            payment_method="cash",
        )
        entities_emp = resolve_llm_entities(nlu_emp, products, customers)
        res_emp1 = begin_sale(seeded_shop["employee_id"], seeded_shop["shop_id"], entities_emp, products, customers)
        assert res_emp1["status"] == "CONTINUE"

        res_emp2 = handle_conversation_reply(
            seeded_shop["employee_id"], seeded_shop["shop_id"], "haan", products, customers
        )
        assert res_emp2["status"] == "PERMISSION_DENIED"

        res_emp3 = handle_conversation_reply(
            seeded_shop["employee_id"], seeded_shop["shop_id"], "Sugar", products, customers
        )
        assert res_emp3["status"] == "COMPLETED"
        assert res_emp3["total_amount"] == "88.00"


def _make_pcm_wav_bytes(freq_hz=140.0, duration_s=1.2, harmonic_scale=0.4):
    import wave
    import numpy as np

    sr = 16000
    t = np.linspace(0, duration_s, int(sr * duration_s), endpoint=False)
    sig = (
        0.35 * np.sin(2 * np.pi * freq_hz * t)
        + harmonic_scale * np.sin(2 * np.pi * (freq_hz * 2.0) * t)
        + 0.1 * np.sin(2 * np.pi * (freq_hz * 3.0) * t)
    ) * 32767.0
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(sig.astype(np.int16).tobytes())
    return buf.getvalue()


def test_18_voice_lock_enrollment_and_speaker_rejection(app_instance, seeded_shop, monkeypatch):
    client = app_instance.test_client()
    _login_owner(client)

    # 1. Initially unlocked
    status_resp = client.get("/voice/profile/status")
    assert status_resp.status_code == 200
    assert status_resp.get_json()["enrolled"] is False

    # 2. Enroll shopkeeper voice (2 samples of low-pitched voice ~135 Hz)
    owner_wav_1 = _make_pcm_wav_bytes(freq_hz=135.0, harmonic_scale=0.45)
    enroll_resp = client.post(
        "/voice/profile/enroll",
        data={"audio": (io.BytesIO(owner_wav_1), "enroll.wav"), "reset": "1"},
        content_type="multipart/form-data",
    )
    assert enroll_resp.status_code == 200
    assert enroll_resp.get_json()["enrolled"] is True

    owner_wav_1b = _make_pcm_wav_bytes(freq_hz=140.0, harmonic_scale=0.43)
    enroll_resp2 = client.post(
        "/voice/profile/enroll",
        data={"audio": (io.BytesIO(owner_wav_1b), "enroll2.wav"), "reset": "0"},
        content_type="multipart/form-data",
    )
    assert enroll_resp2.status_code == 200
    assert enroll_resp2.get_json()["samples"] == 2

    # 3. Same shopkeeper voice (slightly different sample ~138 Hz) -> authorized & runs pipeline
    owner_wav_2 = _make_pcm_wav_bytes(freq_hz=138.0, harmonic_scale=0.42)
    monkeypatch.setattr(
        "routes.voice.transcribe_audio",
        lambda path, language_code="hi-IN": {"success": True, "transcript": "Namaste Chotu"},
    )
    monkeypatch.setattr("routes.voice.synthesize_speech", lambda text: b"mp3bytes")
    monkeypatch.setenv("GNANI_API_KEY", "dummy-gnani-key")

    ok_resp = client.post(
        "/voice/transcribe",
        data={"audio": (io.BytesIO(owner_wav_2), "cmd.wav")},
        content_type="multipart/form-data",
    )
    assert ok_resp.status_code == 200
    assert ok_resp.get_json()["success"] is True

    # 4. Different speaker voice (~270 Hz, different spectral profile) -> rejected with 403 BEFORE STT/NLU!
    stt_called = False

    def _fail_if_called(*args, **kwargs):
        nonlocal stt_called
        stt_called = True
        return {"success": True, "transcript": "Ramesh ko 2 kg Sugar cash de do"}

    monkeypatch.setattr("routes.voice.transcribe_audio", _fail_if_called)
    other_wav = _make_pcm_wav_bytes(freq_hz=270.0, harmonic_scale=0.05)

    deny_resp = client.post(
        "/voice/transcribe",
        data={"audio": (io.BytesIO(other_wav), "other.wav")},
        content_type="multipart/form-data",
    )
    assert deny_resp.status_code == 403
    deny_data = deny_resp.get_json()
    assert deny_data["unauthorized_voice"] is True
    assert stt_called is False

    # 5. Reset voice profile unlocks again
    reset_resp = client.post("/voice/profile/reset")
    assert reset_resp.status_code == 200
    assert reset_resp.get_json()["enrolled"] is False


def test_19_greeting_out_of_scope_and_pending_interruption(app_instance, seeded_shop, monkeypatch):
    from services.llm_service import validate_result

    # 1. validate_result accepts out_of_scope and greeting responses
    out_scope = validate_result({
        "intent": "out_of_scope",
        "confidence": "high",
        "language": "hinglish",
        "addressed_assistant": True,
        "entities": {
            "customer": None,
            "items": [],
            "amount": None,
            "payment_method": None,
            "query_type": None,
            "calculation": None,
        },
        "missing_info": [],
        "needs_clarification": False,
        "clarification_reason": None,
        "response": "Maaf kijiye, main sirf dukaan ki sales, stock aur udhaar mein madad kar sakta hoon.",
    })
    assert out_scope["intent"] == "out_of_scope"

    # 2. Active add_product_consent conversation does NOT trap "Chotu, kaise ho?"
    monkeypatch.setattr(
        "services.conversation_manager.interpret_conversation_reply",
        lambda reply, pending: {"action": "unclear", "confidence": "low"},
    )
    monkeypatch.setattr(
        "services.conversation_manager.understand_user_message",
        lambda text, context=None, shop_context=None: _nlu_payload(
            "greeting",
            addressed_assistant=True,
            response="Main bilkul theek hoon! Aap kaise hain? Aaj dukaan ka kya kaam karun?",
        ),
    )

    with app_instance.app_context():
        products = Product.query.filter_by(shop_id=seeded_shop["shop_id"]).all()
        customers = Customer.query.filter_by(shop_id=seeded_shop["shop_id"]).all()

        nlu = _nlu_payload(
            "record_sale",
            items=[{"product": "Dal", "quantity": 1, "unit": "kg", "pack_name": None}],
            payment_method="cash",
        )
        entities = resolve_llm_entities(nlu, products, customers)
        res1 = begin_sale(seeded_shop["owner_id"], seeded_shop["shop_id"], entities, products, customers)
        assert res1["status"] == "CONTINUE"
        assert "add kar doon" in res1["response"]

        # User says "Chotu, kaise ho?" instead of yes/no
        res2 = handle_conversation_reply(
            seeded_shop["owner_id"], seeded_shop["shop_id"], "Chotu, kaise ho?", products, customers
        )
        assert res2["status"] == "CONVERSATIONAL_INTERRUPTION"
        assert "theek hoon" in res2["response"]

        # Cancel clears it cleanly
        res3 = handle_conversation_reply(
            seeded_shop["owner_id"], seeded_shop["shop_id"], "cancel karo", products, customers
        )
        assert res3["status"] == "CANCELLED"


def test_20_period_aware_sales_and_udhaar_queries(app_instance, seeded_shop, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from services.sales_services import _get_india_tz

    india_tz = _get_india_tz()
    now_local = datetime.now(india_tz)
    today_local = now_local.date()

    def _utc_for_day(d):
        return datetime(d.year, d.month, d.day, 15, 0, tzinfo=india_tz).astimezone(timezone.utc).replace(tzinfo=None)

    this_monday = today_local - timedelta(days=today_local.weekday())
    last_week_day = this_monday - timedelta(days=3)  # Inside last calendar week
    prev_day = today_local - timedelta(days=1)

    with app_instance.app_context():
        ramesh_id = seeded_shop["ramesh_id"]
        shop_id = seeded_shop["shop_id"]

        # Today sale: 100 cash
        db.session.add(Sale(
            shop_id=shop_id, customer_id=ramesh_id,
            total_amount=Decimal("100.00"), paid_amount=Decimal("100.00"),
            payment_method="cash", created_at=_utc_for_day(today_local),
        ))
        # Yesterday or earlier this week sale: 250 cash
        in_week_day = this_monday if this_monday < today_local else today_local
        db.session.add(Sale(
            shop_id=shop_id, customer_id=ramesh_id,
            total_amount=Decimal("250.00"), paid_amount=Decimal("250.00"),
            payment_method="upi", created_at=_utc_for_day(in_week_day),
        ))
        # Last week udhaar sale: 190 udhaar (even though Ramesh balance is 800 all-time)
        db.session.add(Sale(
            shop_id=shop_id, customer_id=ramesh_id,
            total_amount=Decimal("190.00"), paid_amount=Decimal("0.00"),
            payment_method="udhaar", created_at=_utc_for_day(last_week_day),
        ))
        db.session.commit()

    client = app_instance.test_client()
    _login_owner(client)

    # 1. "what is sale of this week" -> should report this week's total (350.00), NOT 1-day (100.00)
    r_week = _post_voice(
        client,
        monkeypatch,
        "what is sale of this week",
        lambda text, context=None, shop_context=None: {
            **_nlu_payload("query_records", query_type="sales_summary"),
            "entities": {
                "customer": None, "items": [], "amount": None,
                "payment_method": None, "query_type": "sales_summary",
                "period": "weekly", "calculation": None,
            },
        },
    )
    assert r_week.status_code == 200
    assert "350.00" in r_week.get_json()["response"]
    assert "इस हफ्ते" in r_week.get_json()["response"]

    # 2. "pichle hafte kitna udhar hua" -> should report 190.00, NOT total outstanding (1150.00)
    r_last_udhaar = _post_voice(
        client,
        monkeypatch,
        "pichle hafte kitna udhar hua",
        lambda text, context=None, shop_context=None: {
            **_nlu_payload("query_records", query_type="total_udhaar"),
            "entities": {
                "customer": None, "items": [], "amount": None,
                "payment_method": None, "query_type": "total_udhaar",
                "period": "weekly", "calculation": None,
            },
        },
    )
    assert r_last_udhaar.status_code == 200
    resp_lu = r_last_udhaar.get_json()["response"]
    assert "190.00" in resp_lu
    assert "पिछले हफ्ते" in resp_lu

    # 3. All-time udhaar query ("pura udhaar kitna hai") -> total outstanding 1150.00
    r_all_udhaar = _post_voice(
        client,
        monkeypatch,
        "pura udhaar kitna hai",
        lambda text, context=None, shop_context=None: {
            **_nlu_payload("query_records", query_type="total_udhaar"),
            "entities": {
                "customer": None, "items": [], "amount": None,
                "payment_method": None, "query_type": "total_udhaar",
                "period": None, "calculation": None,
            },
        },
    )
    assert r_all_udhaar.status_code == 200
    assert "1150.00" in r_all_udhaar.get_json()["response"]

    # 4. Verify yesterday boundary resolves strictly to prev_day
    from services.sales_services import resolve_query_period
    y_info = resolve_query_period(transcript="kal kitni sale hui")
    assert y_info["period_key"] == "yesterday"
    assert y_info["start_date"] == prev_day.isoformat()


def test_21_stt_upstream_503_and_empty_audio_422(app_instance, seeded_shop, monkeypatch):
    client = app_instance.test_client()
    _login_owner(client)

    with app_instance.app_context():
        sales_before = Sale.query.filter_by(shop_id=seeded_shop["shop_id"]).count()

    # 1. Zero-byte audio must return 422 cleanly (not 500)
    r_zero = client.post(
        "/voice/transcribe",
        data={"audio": (io.BytesIO(b""), "empty.wav")},
        content_type="multipart/form-data",
    )
    assert r_zero.status_code == 422
    assert r_zero.get_json()["success"] is False

    # 2. Malformed audio that fails FFmpeg / decode must return 422 cleanly
    r_bad = client.post(
        "/voice/transcribe",
        data={"audio": (io.BytesIO(b"not-a-valid-wav-payload-12345"), "bad.wav")},
        content_type="multipart/form-data",
    )
    assert r_bad.status_code == 422
    assert r_bad.get_json()["success"] is False

    # 3. Simulated upstream Gnani 504 / timeout must return 503 with Hinglish message and NO raw HTML
    def _mock_504(*args, **kwargs):
        raise RuntimeError("HTTP 504: <html>504 Gateway time-out</html>")

    monkeypatch.setattr("routes.voice.transcribe_audio", _mock_504)
    r_503 = client.post(
        "/voice/transcribe",
        data={"audio": (io.BytesIO(b"RIFFfakewavbytes"), "cmd.wav")},
        content_type="multipart/form-data",
    )
    assert r_503.status_code == 503
    payload = r_503.get_json()
    assert payload["success"] is False
    assert "<html>" not in payload["error"]
    assert "504" not in payload["error"]

    with app_instance.app_context():
        assert Sale.query.filter_by(shop_id=seeded_shop["shop_id"]).count() == sales_before


def test_22_employee_inventory_permissions_and_restocking(app_instance, seeded_shop, monkeypatch):
    emp_client = app_instance.test_client()
    emp_client.post("/login", data={"email": "raju@shop.test", "password": "password123"})

    # Employee can view inventory
    r_view = emp_client.get("/inventory")
    assert r_view.status_code == 200

    # Employee cannot create products, add packs, or restock
    r_add = emp_client.post("/inventory", data={
        "name": "EmpForbiddenProd", "unit": "kg", "cost_price": "10", "price": "20", "stock": "5"
    })
    assert r_add.status_code == 403
    r_pack = emp_client.post(f"/inventory/{seeded_shop['sugar_id']}/packs", data={
        "pack_name": "2kg", "quantity": "2", "price": "85"
    })
    assert r_pack.status_code == 403
    r_emp_restock = emp_client.post(f"/inventory/{seeded_shop['sugar_id']}/restock", data={"quantity": "5"})
    assert r_emp_restock.status_code == 403

    with app_instance.app_context():
        assert Product.query.filter_by(name="EmpForbiddenProd").first() is None
        sugar = db.session.get(Product, seeded_shop["sugar_id"])
        assert Decimal(str(sugar.stock_quantity)) == Decimal("30.000")

    # Owner can restock with Decimal arithmetic and rejects invalid/negative quantities
    owner_client = app_instance.test_client()
    _login_owner(owner_client)

    r_bad_qty = owner_client.post(
        f"/inventory/{seeded_shop['sugar_id']}/restock",
        json={"quantity": "-5"},
    )
    assert r_bad_qty.status_code == 400

    r_restock = owner_client.post(
        f"/inventory/{seeded_shop['sugar_id']}/restock",
        data={"quantity": "12.5"},
        follow_redirects=True,
    )
    assert r_restock.status_code == 200
    assert b"42.500 kg" in r_restock.data

    with app_instance.app_context():
        sugar = db.session.get(Product, seeded_shop["sugar_id"])
        assert Decimal(str(sugar.stock_quantity)) == Decimal("42.500")

        # Other shop's product cannot be restocked (404)
        other_shop = Shop(shop_name="Other Shop")
        db.session.add(other_shop)
        db.session.flush()
        other_prod = Product(name="Tea", price=Decimal("100.00"), unit="kg", stock_quantity=Decimal("5.000"), shop_id=other_shop.id)
        db.session.add(other_prod)
        db.session.commit()
        other_pid = other_prod.id

    r_cross = owner_client.post(f"/inventory/{other_pid}/restock", json={"quantity": "3"})
    assert r_cross.status_code == 404

    # DB failure during restock must rollback and preserve existing stock (42.500 kg)
    monkeypatch.setattr("routes.shop_data.db.session.commit", lambda: (_ for _ in ()).throw(RuntimeError("Simulated DB failure")))
    r_db_fail = owner_client.post(
        f"/inventory/{seeded_shop['sugar_id']}/restock",
        json={"quantity": "5"},
    )
    assert r_db_fail.status_code == 500
    monkeypatch.undo()
    with app_instance.app_context():
        sugar_after = db.session.get(Product, seeded_shop["sugar_id"])
        assert Decimal(str(sugar_after.stock_quantity)) == Decimal("42.500")


def test_23_conversational_interruption_during_sale_clarification(app_instance, seeded_shop, monkeypatch):
    monkeypatch.setattr("services.conversation.extract_conversation_slots", lambda **kwargs: {})
    monkeypatch.setattr("services.conversation.interpret_conversation_reply", lambda reply, pending: {"action": "unclear", "confidence": "low"})

    with app_instance.app_context():
        products = Product.query.filter_by(shop_id=seeded_shop["shop_id"]).all()
        customers = Customer.query.filter_by(shop_id=seeded_shop["shop_id"]).all()

        nlu = _nlu_payload(
            "record_sale",
            customer="Ramesh",
            items=[{"product": "Sugar", "quantity": None, "unit": None, "pack_name": None}],
            payment_method="cash",
        )
        entities = resolve_llm_entities(nlu, products, customers)
        res1 = begin_sale(seeded_shop["owner_id"], seeded_shop["shop_id"], entities, products, customers)
        assert res1["status"] == "CONTINUE"
        assert res1["pending"]["awaiting"] == "quantity"

        # 1. Greeting interruption while awaiting quantity -> responds naturally without cancelling or executing
        res_greet = handle_conversation_reply(
            seeded_shop["owner_id"], seeded_shop["shop_id"], "Chotu, kaise ho?", products, customers
        )
        assert res_greet["status"] == "CONVERSATIONAL_INTERRUPTION"
        assert Sale.query.filter_by(shop_id=seeded_shop["shop_id"]).count() == 0

        # 2. Out-of-scope interruption -> responds politely, preserves pending state
        monkeypatch.setattr(
            "services.nlu_service.understand_user_message",
            lambda text, context=None, shop_context=None: _nlu_payload(
                "out_of_scope",
                response="Maaf kijiye, main sirf dukaan ke kaam mein madad kar sakta hoon.",
            ),
        )
        res_oos = handle_conversation_reply(
            seeded_shop["owner_id"], seeded_shop["shop_id"], "Aaj cricket match kaun jeeta?", products, customers
        )
        assert res_oos["status"] == "CONVERSATIONAL_INTERRUPTION"
        assert "dukaan" in res_oos["response"]
        assert Sale.query.filter_by(shop_id=seeded_shop["shop_id"]).count() == 0

        # 3. Genuine quantity answer resumes and completes original sale cleanly
        res_done = handle_conversation_reply(
            seeded_shop["owner_id"], seeded_shop["shop_id"], "2 kilo", products, customers
        )
        assert res_done["status"] == "COMPLETED"
        assert res_done["total_amount"] == "88.00"
        sugar = db.session.get(Product, seeded_shop["sugar_id"])
        assert Decimal(str(sugar.stock_quantity)) == Decimal("28.000")
