from services.conversation import (
    CANCEL_PHRASES,
    NO_PHRASES,
    YES_PHRASES,
    check_conversational_interruption,
    start_product_clarification,
    process_clarification,
    start_sale_conversation,
    ask_next_question
)
from services.conversation_interpreter import interpret_conversation_reply
from services.conversation_store import (
    get_active_conversation,
    save_conversation,
    finish_conversation
)
from services.sales_services import (
    DuplicateTransactionError,
    record_confirmed_sale,
    record_customer_payment
)
from database.db import db
from database.models import Customer, User
from services.entity_extractor import (
    extract_amount,
    extract_payment_method,
    normalize
)
from services.entity_resolver import resolve_customer_entity
from services.llm_service import build_shop_context
from services.nlu_service import understand_user_message
from services.product_conversation import (
    start_product_conversation,
    process_product_reply
)
from services.product_service import create_product


def begin_product_clarification(user_id, shop_id, entities):
    """Start and persist a conversation when product matching is ambiguous."""

    if entities.get("product_status") != "AMBIGUOUS":
        raise ValueError(
            "Product clarification requires AMBIGUOUS status."
        )

    pending, response = start_product_clarification(entities)

    save_conversation(
        user_id=user_id,
        shop_id=shop_id,
        state_data=pending
    )

    return {
        "status": "CONTINUE",
        "pending": pending,
        "response": response
    }


def _is_yes(text):
    return normalize(text) in YES_PHRASES


def _is_no(text):
    return normalize(text) in NO_PHRASES


def _cancel_product_creation(user_id, shop_id):
    """Cancel product creation and its original pending sale."""
    finish_conversation(
        user_id=user_id,
        shop_id=shop_id,
        status="cancelled"
    )

    return {
        "status": "CANCELLED",
        "pending": None,
        "response": "Theek hai, product addition aur pending sale cancel kar di."
    }


def _start_product_creation_from_sale(
    user_id,
    shop_id,
    reply,
    pending
):
    """Ask for permission and start product registration if approved."""
    if _is_no(reply):
        items = pending.get("items", [])
        index = pending.get("current_item_index", 0)

        if index < len(items):
            item = items[index]
            item["product_name"] = None
            item["product_status"] = "NOT_PROVIDED"
            item["product_id"] = None
            item["candidate_product_ids"] = []

        pending["awaiting"] = None

        return {
            "status": "DECLINED",
            "pending": pending,
            "response": "Theek hai. Koi existing product select kar sakte hain."
        }

    if not _is_yes(reply):
        if normalize(reply) in CANCEL_PHRASES:
            finish_conversation(user_id=user_id, shop_id=shop_id, status="cancelled")
            return {
                "status": "CANCELLED",
                "pending": None,
                "response": "Theek hai, transaction cancel kar diya."
            }

        interpreted = interpret_conversation_reply(reply, pending)
        if interpreted["confidence"] in {"high", "medium"}:
            if interpreted["action"] == "reject":
                return _start_product_creation_from_sale(user_id, shop_id, "nahi", pending)
            if interpreted["action"] == "cancel":
                finish_conversation(user_id=user_id, shop_id=shop_id, status="cancelled")
                return {
                    "status": "CANCELLED",
                    "pending": None,
                    "response": "Theek hai, transaction cancel kar diya."
                }
            if interpreted["action"] != "approve":
                interruption = check_conversational_interruption(reply, pending)
                if interruption is not None:
                    return interruption
                return {
                    "status": "NEEDS_CLARIFICATION",
                    "pending": pending,
                    "response": "Kya main ye product add kar doon? Haan ya nahi bataiye."
                }
        else:
            interruption = check_conversational_interruption(reply, pending)
            if interruption is not None:
                return interruption
            return {
                "status": "NEEDS_CLARIFICATION",
                "pending": pending,
                "response": "Kya main ye product add kar doon? Haan ya nahi bataiye."
            }

    # Only an owner can create a product.
    user = User.query.filter_by(
        id=user_id,
        shop_id=shop_id
    ).first()

    if not user or user.role != "owner":
        items = pending.get("items", [])
        index = pending.get("current_item_index", 0)
        if index < len(items):
            items[index]["product_name"] = None
            items[index]["product_status"] = "NOT_PROVIDED"
            items[index]["product_id"] = None
            items[index]["candidate_product_ids"] = []
        pending["awaiting"] = "product"
        save_conversation(user_id=user_id, shop_id=shop_id, state_data=pending)

        return {
            "status": "PERMISSION_DENIED",
            "pending": pending,
            "response": (
                "Naya product sirf shop owner add kar sakta hai. "
                "Aap kisi existing product ka naam bata sakte hain."
            )
        }

    items = pending.get("items", [])
    index = pending.get("current_item_index", 0)

    if index >= len(items):
        return {
            "status": "ERROR",
            "pending": pending,
            "response": "Pending product details nahi mil paayi."
        }

    item = items[index]
    product_name = item.get("product_name")

    if not product_name:
        return {
            "status": "ERROR",
            "pending": pending,
            "response": "Product ka naam nahi mila. Dobara bataiye."
        }

    product_pending, response = start_product_conversation(
        product_name=product_name,
        unit=item.get("unit"),
        original_sale=pending
    )

    save_conversation(
        user_id=user_id,
        shop_id=shop_id,
        state_data=product_pending
    )

    return {
        "status": "CONTINUE",
        "pending": product_pending,
        "response": response
    }


def handle_product_creation_reply(
    user_id,
    shop_id,
    reply,
    pending,
    products,
    customers
):
    """Handle product registration and resume the original sale."""
    answer = normalize(reply)

    if answer in CANCEL_PHRASES:
        return _cancel_product_creation(user_id, shop_id)

    before_product = dict(pending.get("new_product") or {})

    result = process_product_reply(
        reply=reply,
        pending=pending
    )

    if result["status"] != "READY_TO_CREATE":
        after_product = dict((result.get("pending") or {}).get("new_product") or {})
        if result["status"] == "CONTINUE" and after_product == before_product:
            interruption = check_conversational_interruption(reply, pending)
            if interruption is not None:
                return interruption

        save_conversation(
            user_id=user_id,
            shop_id=shop_id,
            state_data=result["pending"]
        )
        return result

    user = User.query.filter_by(
        id=user_id,
        shop_id=shop_id
    ).first()

    if not user or user.role != "owner":
        return {
            "status": "PERMISSION_DENIED",
            "pending": pending,
            "response": "Sirf shop owner naya product add kar sakta hai."
        }

    try:
        new_product = result["pending"]["new_product"]

        product = create_product(
            user=user,
            name=new_product["name"],
            cost_price=new_product["cost_price"],
            selling_price=new_product["selling_price"],
            unit=new_product["unit"],
            stock_quantity=new_product["stock_quantity"]
        )

        original_sale = result["pending"].get("original_sale")

        if not original_sale:
            finish_conversation(
                user_id=user_id,
                shop_id=shop_id,
                status="completed"
            )

            return {
                "status": "PRODUCT_CREATED",
                "response": (
                    f"{product.name} inventory mein successfully add ho gaya."
                )
            }

        items = original_sale.get("items", [])
        index = original_sale.get("current_item_index", 0)

        if index >= len(items):
            finish_conversation(
                user_id=user_id,
                shop_id=shop_id,
                status="completed"
            )

            return {
                "status": "PRODUCT_CREATED",
                "response": (
                    f"{product.name} add ho gaya, "
                    "lekin original sale state restore nahi ho paayi."
                )
            }

        item = items[index]
        item["product_id"] = product.id
        item["product_name"] = product.name
        item["product_status"] = "FOUND"
        item["unit"] = product.unit
        item["candidate_product_ids"] = []
        item["unit_incompatible"] = False

        original_sale["awaiting"] = None

        products = list(products)
        products.append(product)

        original_sale, response = ask_next_question(
            original_sale,
            products,
            customers
        )

        save_conversation(
            user_id=user_id,
            shop_id=shop_id,
            state_data=original_sale
        )

        if original_sale.get("awaiting") == "ready_to_record":
            sale_result = finalize_confirmed_sale(user_id, shop_id)
            if sale_result.get("status") == "COMPLETED":
                sale_result["response"] = (
                    f"{product.name} inventory mein add ho gaya aur "
                    f"{sale_result['response']}"
                )
            return sale_result

        return {
            "status": "PRODUCT_CREATED",
            "pending": original_sale,
            "response": (
                f"{product.name} successfully add ho gaya. "
                f"{response}"
            )
        }

    except (ValueError, PermissionError) as error:
        save_conversation(
            user_id=user_id,
            shop_id=shop_id,
            state_data=result["pending"]
        )

        return {
            "status": "ERROR",
            "pending": result["pending"],
            "response": str(error)
        }

    except Exception:
        db.session.rollback()

        save_conversation(
            user_id=user_id,
            shop_id=shop_id,
            state_data=result["pending"]
        )

        return {
            "status": "ERROR",
            "pending": result["pending"],
            "response": (
                "Product add nahi ho paaya. "
                "Kripya dobara koshish karein."
            )
        }


def handle_conversation_reply(
    user_id,
    shop_id,
    reply,
    products,
    customers
):
    pending = get_active_conversation(user_id, shop_id)

    if pending is None:
        return {
            "status": "NO_PENDING",
            "pending": None,
            "response": "Abhi koi transaction pending nahi hai."
        }

    if pending.get("workflow") == "product_creation":
        return handle_product_creation_reply(
            user_id=user_id,
            shop_id=shop_id,
            reply=reply,
            pending=pending,
            products=products,
            customers=customers
        )

    if pending.get("awaiting") == "add_product_consent":
        result = _start_product_creation_from_sale(
            user_id=user_id,
            shop_id=shop_id,
            reply=reply,
            pending=pending
        )

        if result["status"] == "DECLINED":
            pending = result["pending"]
            pending, response = ask_next_question(pending, products, customers)
            save_conversation(user_id=user_id, shop_id=shop_id, state_data=pending)

            return {
                "status": "CONTINUE",
                "pending": pending,
                "response": "Theek hai. " + response
            }

        return result

    result = process_clarification(
        reply=reply,
        pending=pending,
        products=products,
        customers=customers
    )

    result_status = result["status"]

    if result_status == "CUSTOMER_CREATION_APPROVED":
        customer_name = (pending.get("customer_name") or "").strip()

        if not customer_name:
            return {
                "status": "ERROR",
                "pending": pending,
                "response": (
                    "Customer ka naam nahi mila. "
                    "Kripya naam dobara bataiye."
                )
            }

        try:
            customer = Customer.query.filter(
                Customer.shop_id == shop_id,
                db.func.lower(Customer.name) == customer_name.lower()
            ).first()

            if customer is None:
                customer = Customer(
                    name=customer_name,
                    phone=None,
                    shop_id=shop_id
                )
                db.session.add(customer)
                db.session.commit()

            pending["customer_id"] = customer.id
            pending["customer_status"] = "FOUND"
            pending.pop("customer_name", None)
            pending["customer_candidate_ids"] = []

            customers = list(customers)
            if all(existing.id != customer.id for existing in customers):
                customers.append(customer)

            pending, response = ask_next_question(pending, products, customers)
            save_conversation(user_id, shop_id, pending)

            if pending.get("awaiting") == "ready_to_record":
                return finalize_confirmed_sale(user_id, shop_id)

            return {
                "status": "CONTINUE",
                "pending": pending,
                "response": response
            }

        except Exception:
            db.session.rollback()
            return {
                "status": "ERROR",
                "pending": pending,
                "response": (
                    "Customer add nahi ho paaya. "
                    "Kripya dobara koshish karein."
                )
            }

    if result_status == "CANCELLED":
        finish_conversation(user_id, shop_id, status="cancelled")
        return result

    updated_pending = result.get("pending")
    if updated_pending is not None:
        save_conversation(user_id, shop_id, updated_pending)

    if result_status == "READY_TO_RECORD":
        return finalize_confirmed_sale(user_id, shop_id)

    return result


def complete_user_conversation(user_id, shop_id):
    return finish_conversation(
        user_id=user_id,
        shop_id=shop_id,
        status="completed"
    )


def cancel_user_conversation(user_id, shop_id):
    return finish_conversation(
        user_id=user_id,
        shop_id=shop_id,
        status="cancelled"
    )


def finalize_confirmed_sale(user_id, shop_id):
    """Save a sale and complete the conversation after successful commit."""
    pending = get_active_conversation(user_id, shop_id)

    if pending is None:
        return {
            "status": "NO_PENDING",
            "response": "Abhi koi transaction pending nahi hai."
        }

    try:
        sale = record_confirmed_sale(
            user_id=user_id,
            shop_id=shop_id,
            pending=pending
        )

        finish_conversation(
            user_id=user_id,
            shop_id=shop_id,
            status="completed"
        )

        return {
            "status": "COMPLETED",
            "sale_id": sale.id,
            "total_amount": str(sale.total_amount),
            "response": (
                f"Sale record ho gayi! "
                f"Kul ₹{sale.total_amount}."
            )
        }

    except DuplicateTransactionError as error:
        finish_conversation(
            user_id=user_id,
            shop_id=shop_id,
            status="cancelled"
        )
        return {
            "status": "DUPLICATE_PREVENTED",
            "response": str(error)
        }

    except ValueError as error:
        return {
            "status": "ERROR",
            "response": str(error)
        }

    except Exception:
        db.session.rollback()
        return {
            "status": "ERROR",
            "response": (
                "Sale record nahi ho paayi. "
                "Kripya dobara koshish karein."
            )
        }


def begin_sale(user_id, shop_id, entities, products, customers):
    """Start a sale and record it if all required information is available."""
    pending = start_sale_conversation(entities)

    pending, response = ask_next_question(
        pending,
        products,
        customers
    )

    save_conversation(
        user_id,
        shop_id,
        pending
    )

    if pending.get("awaiting") == "ready_to_record":
        return finalize_confirmed_sale(user_id, shop_id)

    return {
        "status": "CONTINUE",
        "pending": pending,
        "response": response
    }


def _is_full_settlement(text):
    normalized = normalize(text)

    phrases = [
        "clear",
        "settle",
        "क्लियर",
        "सेटल",
        "चुकता",
        "पूरा उधार",
        "सारा उधार",
        "पूरा बकाया",
        "सारा बकाया",
        "पूरा हिसाब",
        "poora udhaar",
        "saara udhaar",
        "poora hisab",
        "saara hisab",
        "poora baaki",
        "saara baaki",
    ]

    return any(phrase in normalized for phrase in phrases)


def _payment_question(pending, customers=None):
    if pending.get("customer_status") == "CHOTU_AMBIGUOUS" and not pending.get("customer_id"):
        pending["awaiting"] = "chotu_customer_clarification"
        return "Kya Chotu kisi customer ka naam hai? Kripya customer ka naam clearly bataiye."

    if pending.get("customer_status") == "AMBIGUOUS" and not pending.get("customer_id"):
        pending["awaiting"] = "customer"
        cand_ids = set(pending.get("customer_candidate_ids") or [])
        names = [c.name for c in (customers or []) if c.id in cand_ids]
        if names:
            return f"Kaunse customer ne paise diye? {', '.join(names)} mein se bataiye."
        return "Customer ka poora naam bataiye."

    if not pending.get("customer_id"):
        pending["awaiting"] = "customer"
        spoken_name = pending.get("customer_name")
        if spoken_name:
            return f"{spoken_name} naam ka customer nahi mila. Kripya sahi customer ka naam bataiye."
        return "Kis customer ne udhaar ke paise wapas diye?"

    if pending.get("amount") is None:
        pending["awaiting"] = "amount"
        return f"{pending['customer_name']} se kitne rupaye mile?"

    if pending.get("payment_method") is None:
        pending["awaiting"] = "payment_method"
        return "Paise cash mein mile ya UPI se?"

    if pending.get("needs_confirmation"):
        pending["awaiting"] = "confirm_payment"
        return (
            f"{pending['customer_name']} se ₹{pending['amount']} "
            f"{pending['payment_method'].upper()} mein record kar doon?"
        )

    pending["awaiting"] = "ready_to_record"
    return None


def _finalize_payment(user_id, shop_id, pending):
    try:
        customer = record_customer_payment(
            shop_id=shop_id,
            customer_id=pending["customer_id"],
            amount=pending["amount"],
            payment_method=pending["payment_method"]
        )

        finish_conversation(
            user_id=user_id,
            shop_id=shop_id,
            status="completed"
        )

        return {
            "status": "PAYMENT_RECORDED",
            "response": (
                f"{customer.name} se "
                f"₹{pending['amount']} "
                f"{pending['payment_method'].upper()} mein mile. "
                f"Ab unka baaki udhaar "
                f"₹{customer.outstanding_balance} hai."
            )
        }

    except DuplicateTransactionError as error:
        finish_conversation(
            user_id=user_id,
            shop_id=shop_id,
            status="cancelled"
        )
        return {
            "status": "DUPLICATE_PREVENTED",
            "response": str(error)
        }

    except ValueError as error:
        pending["amount"] = None
        pending["needs_confirmation"] = False
        pending["awaiting"] = "amount"

        save_conversation(
            user_id,
            shop_id,
            pending
        )

        return {
            "status": "PAYMENT_REJECTED",
            "pending": pending,
            "response": str(error)
        }


def begin_payment_conversation(
    user_id,
    shop_id,
    transcript,
    entities,
    customers,
    addressed_assistant=False,
):
    spoken_customer = entities.get("customer")

    cust_res = resolve_customer_entity(
        spoken_customer,
        customers,
        transcript=transcript,
        addressed_assistant=addressed_assistant,
    )

    # Fallback scan with vocative Chotu stripped only if NLU omitted customer.
    if cust_res["customer_status"] == "NOT_PROVIDED":
        cust_res = resolve_customer_entity(
            transcript,
            customers,
            transcript=transcript,
            addressed_assistant=True,
        )
        # Do not treat the whole transcript as an unknown customer name.
        if cust_res["customer_status"] == "NOT_FOUND":
            cust_res = {
                "customer": None,
                "customer_status": "NOT_PROVIDED",
                "customer_name": None,
                "customer_candidates": [],
                "customer_match_type": None,
            }

    customer = cust_res["customer"]
    customer_candidates = cust_res.get("customer_candidates") or []

    amount = entities.get("amount")
    if amount is None:
        amount = extract_amount(transcript)

    payment_method = entities.get("payment_method")
    if payment_method not in ("cash", "upi"):
        payment_method = extract_payment_method(transcript)
    if payment_method not in ("cash", "upi"):
        payment_method = None

    pending = {
        "type": "customer_payment",
        "customer_id": customer.id if customer else None,
        "customer_name": customer.name if customer else cust_res.get("customer_name"),
        "customer_status": cust_res["customer_status"],
        "customer_candidate_ids": [c.id for c in customer_candidates],
        "amount": str(amount) if amount is not None else None,
        "payment_method": payment_method,
        "needs_confirmation": cust_res.get("customer_match_type") in ("fuzzy", "partial"),
        "awaiting": None
    }

    if (
        customer is not None
        and amount is None
        and _is_full_settlement(transcript)
    ):
        pending["amount"] = str(customer.outstanding_balance or 0)

    response = _payment_question(pending, customers=customers)

    save_conversation(
        user_id=user_id,
        shop_id=shop_id,
        state_data=pending
    )

    if pending["awaiting"] == "ready_to_record":
        return _finalize_payment(user_id, shop_id, pending)

    return {
        "status": "CONTINUE",
        "pending": pending,
        "response": response
    }


def handle_payment_reply(
    user_id,
    shop_id,
    reply,
    customers,
    nlu_result=None
):
    pending = get_active_conversation(user_id, shop_id)

    if pending is None or pending.get("type") != "customer_payment":
        return {
            "status": "NO_PENDING",
            "response": "Koi repayment conversation pending nahi hai."
        }

    answer = normalize(reply)

    if answer in CANCEL_PHRASES:
        finish_conversation(user_id=user_id, shop_id=shop_id, status="cancelled")
        return {
            "status": "CANCELLED",
            "pending": None,
            "response": "Theek hai, repayment cancel kar diya."
        }

    if pending.get("awaiting") == "confirm_payment":
        if answer in YES_PHRASES:
            pending["needs_confirmation"] = False
            pending["awaiting"] = "ready_to_record"
            save_conversation(user_id, shop_id, pending)
            return _finalize_payment(user_id, shop_id, pending)
        if answer in NO_PHRASES:
            finish_conversation(user_id=user_id, shop_id=shop_id, status="cancelled")
            return {
                "status": "CANCELLED",
                "pending": None,
                "response": "Theek hai, repayment cancel kar diya."
            }

    if nlu_result is None:
        shop_context = build_shop_context(customers=customers)
        nlu_result = understand_user_message(
            reply,
            context=pending,
            shop_context=shop_context
        )

    if nlu_result.get("intent") in ("greeting", "out_of_scope") and nlu_result.get("response"):
        return {
            "status": "CONVERSATIONAL_INTERRUPTION",
            "pending": pending,
            "response": nlu_result["response"],
        }

    entities = nlu_result.get("entities") or {}

    # 1. Resolve customer if still missing.
    if not pending.get("customer_id"):
        cand_ids = pending.get("customer_candidate_ids") or []
        cands = [c for c in customers if c.id in set(cand_ids)]

        if answer.isdigit() and cands:
            num = int(answer)
            if 1 <= num <= len(cands):
                selected = cands[num - 1]
                pending["customer_id"] = selected.id
                pending["customer_name"] = selected.name
                pending["customer_status"] = "FOUND"
                pending["customer_candidate_ids"] = []

        if not pending.get("customer_id"):
            spoken_cust = entities.get("customer")
            search_list = cands if cands else customers
            cust_res = resolve_customer_entity(
                spoken_cust or reply,
                search_list,
                transcript=reply,
                addressed_assistant=bool(nlu_result.get("addressed_assistant", False)),
            )
            if cust_res["customer"]:
                pending["customer_id"] = cust_res["customer"].id
                pending["customer_name"] = cust_res["customer"].name
                pending["customer_status"] = "FOUND"
                pending["customer_candidate_ids"] = []
                if cust_res.get("customer_match_type") in ("fuzzy", "partial"):
                    pending["needs_confirmation"] = True
            elif cust_res["customer_status"] == "AMBIGUOUS":
                pending["customer_status"] = "AMBIGUOUS"
                pending["customer_candidate_ids"] = [c.id for c in cust_res["customer_candidates"]]
            elif spoken_cust:
                pending["customer_name"] = spoken_cust
                pending["customer_status"] = cust_res["customer_status"]

    # 2. Resolve amount.
    if pending.get("amount") is None:
        amount = extract_amount(reply)
        if amount is None:
            amount = entities.get("amount")

        if amount is not None:
            pending["amount"] = str(amount)
        elif pending.get("customer_id") and _is_full_settlement(reply):
            customer = next(
                (item for item in customers if item.id == pending["customer_id"]),
                None
            )
            if customer:
                pending["amount"] = str(customer.outstanding_balance or 0)

    # 3. Resolve payment method.
    if pending.get("payment_method") is None:
        method = extract_payment_method(reply)
        if method not in ("cash", "upi"):
            method = entities.get("payment_method")
        if method in ("cash", "upi"):
            pending["payment_method"] = method

    response = _payment_question(pending, customers=customers)

    if pending["awaiting"] != "ready_to_record":
        save_conversation(user_id, shop_id, pending)
        return {
            "status": "CONTINUE",
            "pending": pending,
            "response": response
        }

    return _finalize_payment(user_id, shop_id, pending)
