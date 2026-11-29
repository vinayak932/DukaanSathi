import os
import tempfile
import base64
from decimal import Decimal
from pathlib import Path
from flask import Blueprint, request, jsonify, current_app as app
from flask_login import login_required, current_user
from sqlalchemy.orm import joinedload

from services.calculator import handle_calculation_request
from services.analytics_voice import ANALYTICS_QUERY_TYPES, handle_analytics_query
from services.intent_parser import detect_inventory_query_type, detect_sales_query_type
from services.sales_services import (
    get_sales_summary_for_period,
    get_udhaar_summary_for_period,
    resolve_query_period,
)
from services.gnani_service import (
    InvalidAudioError,
    STTUpstreamError,
    prepare_pcm_wav,
    transcribe_audio,
    synthesize_speech,
    TTS_AUDIO_MIME,
)
from services.voice_auth import (
    enroll_user_voice,
    get_shop_verified_profiles,
    reset_user_voice,
    verify_shop_speaker,
)
from services.nlu_service import understand_user_message
from services.llm_service import build_shop_context
from services.entity_extractor import (
    extract_payment_method,
    strip_assistant_vocative,
)
from services.entity_resolver import (
    resolve_llm_entities,
    resolve_customer_entity,
    resolve_product_item,
)
from services.conversation_store import get_active_conversation
from services.conversation_manager import (
    begin_sale,
    begin_product_clarification,
    handle_conversation_reply,
    begin_payment_conversation,
    handle_payment_reply,
)
from services.purchase_voice import (
    begin_purchase_conversation,
    handle_purchase_reply,
    handle_receiving_status_query,
    handle_reorder_recommendation_query,
)

from database.models import Product, Customer

voice = Blueprint("voice", __name__)

ALLOWED_AUDIO_EXTENSIONS = {
    ".wav",
    ".mp3",
    ".m4a",
    ".ogg",
    ".webm",
    ".flac",
    ".aac"
}


def generate_response_audio(response_text):
    """Generate optional WAV audio without affecting business operations."""
    if not response_text:
        return None

    try:
        audio_bytes = synthesize_speech(response_text)
        return base64.b64encode(audio_bytes).decode("utf-8")
    except Exception:
        app.logger.exception("Timbre TTS failed")
        return None


def _infer_query_type(nlu_result, transcript):
    entities = nlu_result.get("entities") or {}
    query_type = entities.get("query_type")
    if query_type:
        return query_type

    lowered = transcript.lower()
    if any(w in lowered for w in ["stock", "inventory", "बचा", "बची", "बचे", "खत्म", "कम स्टॉक"]):
        inv_type = detect_inventory_query_type(transcript)
        if inv_type in ("out_of_stock", "low_stock"):
            return inv_type
        return "product_stock"

    if any(w in lowered for w in ["बिक्री", "सेल", "bikri", "sales", "sale", "becha", "kamaya"]):
        return "sales_summary"

    if any(w in lowered for w in ["kitne customer", "kitne grahak", "कितने ग्राहक", "कितने कस्टमर"]):
        return "customers_with_udhaar"

    if entities.get("customer"):
        return "customer_balance"

    if any(w in lowered for w in ["udhaar", "udhar", "उधार", "उधारी", "बाकी", "balance", "खाता"]):
        return "total_udhaar"

    return None


def _handle_query_records(nlu_result, transcript, shop_id, products, customers):
    entities = nlu_result.get("entities") or {}
    addressed_assistant = bool(nlu_result.get("addressed_assistant", False))
    query_type = _infer_query_type(nlu_result, transcript)

    if query_type in ANALYTICS_QUERY_TYPES:
        return handle_analytics_query(
            query_type=query_type,
            shop_id=shop_id,
            period=entities.get("period"),
        )

    if query_type == "reorder_recommendation":
        return handle_reorder_recommendation_query(
            shop_id=shop_id,
            products=products,
            nlu_result=nlu_result,
            transcript=transcript,
        )

    if query_type == "receiving_status":
        return handle_receiving_status_query(shop_id=shop_id)

    if query_type == "out_of_stock":
        matching = [p for p in products if Decimal(str(p.stock_quantity)) <= 0]
        if matching:
            names = ", ".join(p.name for p in matching)
            response = f"इन products का stock खत्म हो गया है: {names}।"
        else:
            response = "आपकी दुकान में कोई product out of stock नहीं है।"
        return {"status": "QUERY_COMPLETED", "response": response}

    if query_type == "low_stock":
        matching = [
            p for p in products
            if (
                p.low_stock_threshold is not None
                and Decimal(str(p.stock_quantity)) <= Decimal(str(p.low_stock_threshold))
                and Decimal(str(p.stock_quantity)) > 0
            )
        ]
        if matching:
            details = ", ".join(f"{p.name}: {p.stock_quantity} {p.unit}" for p in matching)
            response = f"कम stock वाले products हैं: {details}।"
        else:
            response = (
                "Configured low-stock thresholds के अनुसार "
                "अभी कोई product कम stock में नहीं है।"
            )
        return {"status": "QUERY_COMPLETED", "response": response}

    if query_type in ("product_stock", "product_price"):
        items = entities.get("items") or []
        spoken_product = items[0].get("product") if items else None
        resolved = resolve_product_item(
            {"product": spoken_product or strip_assistant_vocative(transcript)},
            products
        )

        if resolved["product_status"] == "FOUND" and resolved["product"] is not None:
            product = resolved["product"]
            if query_type == "product_price":
                response = f"{product.name} का rate ₹{product.price} per {product.unit} है।"
            else:
                response = f"{product.name} का stock {product.stock_quantity} {product.unit} बचा है।"
        elif resolved["product_status"] == "AMBIGUOUS":
            names = ", ".join(p.name for p in resolved["product_candidates"])
            response = f"कृपया इनमें से एक product स्पष्ट करें: {names}।"
        else:
            response = "यह product आपकी inventory में नहीं मिला। कृपया उसका नाम दोबारा बताएं।"

        return {"status": "QUERY_COMPLETED", "response": response}

    if query_type == "sales_summary":
        method = entities.get("payment_method") or extract_payment_method(transcript)
        if method not in ("cash", "upi", "udhaar"):
            detected = detect_sales_query_type(transcript)
            method = detected if detected != "total" else None

        summary = get_sales_summary_for_period(
            shop_id,
            period=entities.get("period"),
            transcript=transcript,
            payment_method=method,
        )
        labels = {
            "cash": "नकद बिक्री",
            "upi": "UPI बिक्री",
            "udhaar": "उधार बिक्री",
            None: "कुल बिक्री",
        }
        label = labels.get(method, "कुल बिक्री")
        period_label = summary["label_hi"]
        tx_count = summary["transaction_count"]

        if summary["period_key"] == "today":
            response = f"{period_label} की {label} ₹{summary['total_sales']:.2f} हुई है।"
        elif tx_count == 0:
            response = f"{period_label} में कोई {label} दर्ज नहीं हुई है।"
        else:
            response = (
                f"{period_label} की {label} ₹{summary['total_sales']:.2f} हुई है "
                f"({tx_count} transactions)।"
            )

        return {
            "status": "QUERY_COMPLETED",
            "response": response,
            "details": summary,
        }

    if query_type == "customer_balance":
        spoken_customer = entities.get("customer")
        cust_res = resolve_customer_entity(
            spoken_customer or strip_assistant_vocative(transcript),
            customers,
            transcript=transcript,
            addressed_assistant=addressed_assistant,
        )

        if cust_res["customer_status"] == "FOUND" and cust_res["customer"] is not None:
            customer = cust_res["customer"]
            balance = Decimal(str(customer.outstanding_balance or "0")).quantize(Decimal("0.01"))
            period_info = resolve_query_period(period=entities.get("period"), transcript=transcript)
            if period_info is not None:
                stats = get_udhaar_summary_for_period(shop_id, period_info, customer_id=customer.id)
                parts = [f"{period_info['label_hi']} में {customer.name} का ₹{stats['udhaar_total']} नया उधार हुआ"]
                if stats["repaid_total"] > 0:
                    parts.append(f"और ₹{stats['repaid_total']} जमा हुए")
                response = f"{' '.join(parts)}। कुल बकाया ₹{balance} है।"
            else:
                response = f"{customer.name} का कुल बकाया उधार ₹{balance} है।"
            return {"status": "QUERY_COMPLETED", "response": response}

        if cust_res["customer_status"] == "AMBIGUOUS":
            names = ", ".join(c.name for c in cust_res["customer_candidates"])
            return {
                "status": "NEEDS_CLARIFICATION",
                "response": f"कृपया customer का नाम स्पष्ट करें: {names}।"
            }

        if spoken_customer:
            return {
                "status": "NOT_FOUND",
                "response": f"{spoken_customer} नाम का कोई customer रिकॉर्ड में नहीं मिला।"
            }

        # No specific customer -> fall through to shop total / period udhaar
        query_type = "total_udhaar"

    if query_type == "customers_with_udhaar":
        pending_customers = [
            c for c in customers
            if Decimal(str(c.outstanding_balance or "0")) > 0
        ]
        if not pending_customers:
            return {
                "status": "QUERY_COMPLETED",
                "response": "अभी किसी customer का उधार बाकी नहीं है।"
            }
        details = ", ".join(
            f"{c.name} (₹{Decimal(str(c.outstanding_balance)).quantize(Decimal('0.01'))})"
            for c in pending_customers[:5]
        )
        return {
            "status": "QUERY_COMPLETED",
            "response": f"आपके {len(pending_customers)} customers का उधार बाकी है: {details}।"
        }

    if query_type == "total_udhaar":
        period_info = resolve_query_period(period=entities.get("period"), transcript=transcript)
        if period_info is not None:
            stats = get_udhaar_summary_for_period(shop_id, period_info)
            if stats["udhaar_count"] == 0 and stats["repaid_count"] == 0:
                response = f"{stats['label_hi']} में कोई नया उधार या उधार वसूली दर्ज नहीं हुई है।"
            else:
                bill_word = "bill" if stats["udhaar_count"] == 1 else "bills"
                parts = [f"{stats['label_hi']} में कुल ₹{stats['udhaar_total']} का नया उधार ({stats['udhaar_count']} {bill_word}) हुआ"]
                if stats["repaid_total"] > 0:
                    parts.append(f"और ₹{stats['repaid_total']} उधार वापस मिले")
                response = f"{' '.join(parts)}।"
            return {
                "status": "QUERY_COMPLETED",
                "response": response,
                "details": {
                    "period_key": stats["period_key"],
                    "start_date": stats["start_date"],
                    "end_date": stats["end_date"],
                    "udhaar_total": float(stats["udhaar_total"]),
                    "udhaar_count": stats["udhaar_count"],
                    "repaid_total": float(stats["repaid_total"]),
                },
            }

        pending_customers = [
            c for c in customers
            if Decimal(str(c.outstanding_balance or "0")) > 0
        ]
        total_outstanding = sum(
            (Decimal(str(c.outstanding_balance or "0")) for c in pending_customers),
            Decimal("0.00")
        ).quantize(Decimal("0.01"))
        return {
            "status": "QUERY_COMPLETED",
            "response": f"आपकी दुकान का कुल बकाया उधार ₹{total_outstanding} है।"
        }

    return {
        "status": "NEEDS_CLARIFICATION",
        "response": "Kya jaankari chahiye? Aaj ki sale, kisi product ka stock, ya customer ka udhaar puch sakte hain."
    }


@voice.route("/voice/profile/status", methods=["GET"])
@login_required
def voice_profile_status():
    shop_id = current_user.shop_id
    shop_profiles = get_shop_verified_profiles(shop_id) if shop_id else []
    valid_profiles = []
    for p in shop_profiles:
        path = Path(p.embedding_path)
        if path.is_file() and '"mean"' in path.read_text(encoding="utf-8", errors="ignore"):
            valid_profiles.append(p)
    user_enrolled = any(p.user_id == current_user.id for p in valid_profiles)
    return jsonify({
        "success": True,
        "enrolled": bool(valid_profiles),
        "user_enrolled": user_enrolled,
    }), 200


@voice.route("/voice/profile/enroll", methods=["POST"])
@login_required
def voice_profile_enroll():
    if not current_user.shop_id:
        return jsonify({"success": False, "error": "Your account is not linked to a shop."}), 400

    audio = request.files.get("audio")
    if not audio or not audio.filename:
        return jsonify({"success": False, "error": "No audio file received."}), 400

    extension = Path(audio.filename).suffix.lower()
    if extension not in ALLOWED_AUDIO_EXTENSIONS:
        return jsonify({"success": False, "error": "Unsupported audio file format."}), 400

    temp_path = None
    wav_path = None
    needs_cleanup = False

    try:
        with tempfile.NamedTemporaryFile(suffix=extension, delete=False) as temp_file:
            temp_path = temp_file.name
            audio.save(temp_path)

        wav_path, needs_cleanup = prepare_pcm_wav(temp_path)
        reset_existing = request.form.get("reset") == "1"
        samples = enroll_user_voice(current_user, wav_path, reset_existing=reset_existing)
        return jsonify({
            "success": True,
            "enrolled": True,
            "samples": samples,
            "message": "Voice profile saved. Only enrolled shopkeeper voice can now input commands."
        }), 200
    except ValueError as err:
        return jsonify({"success": False, "error": str(err)}), 422
    except Exception as error:
        app.logger.exception("Voice enrollment failed")
        return jsonify({"success": False, "error": str(error)}), 500
    finally:
        if needs_cleanup and wav_path and os.path.exists(wav_path):
            os.remove(wav_path)
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)


@voice.route("/voice/profile/reset", methods=["POST"])
@login_required
def voice_profile_reset():
    reset_user_voice(current_user.id)
    shop_profiles = get_shop_verified_profiles(current_user.shop_id) if current_user.shop_id else []
    return jsonify({
        "success": True,
        "enrolled": bool(shop_profiles),
        "message": "Voice profile removed."
    }), 200


@voice.route("/voice/transcribe", methods=["POST"])
@login_required
def transcribe():
    audio = request.files.get("audio")

    if not audio or not audio.filename:
        return jsonify({
            "success": False,
            "error": "No audio file received."
        }), 400

    extension = Path(audio.filename).suffix.lower()

    if extension not in ALLOWED_AUDIO_EXTENSIONS:
        return jsonify({
            "success": False,
            "error": "Unsupported audio file format."
        }), 400

    temp_path = None
    prepared_wav = None
    cleanup_wav = False

    try:
        with tempfile.NamedTemporaryFile(
            suffix=extension,
            delete=False
        ) as temp_file:
            temp_path = temp_file.name
            audio.save(temp_path)

        audio_size = os.path.getsize(temp_path)
        if audio_size == 0:
            return jsonify({
                "success": False,
                "error": "Aawaz empty hai. Kripya dobara boliye."
            }), 422

        # Limit uploaded audio to 16 MB.
        if audio_size > 16 * 1024 * 1024:
            return jsonify({
                "success": False,
                "error": "Audio file is too large. Maximum size is 16 MB."
            }), 413

        user_id = current_user.id
        shop_id = current_user.shop_id

        if not shop_id:
            return jsonify({
                "success": False,
                "error": "Your account is not linked to a shop."
            }), 400

        # 0. Fast acoustic speaker verification (~4 ms) when Voice Lock is enrolled.
        if get_shop_verified_profiles(shop_id):
            try:
                prepared_wav, cleanup_wav = prepare_pcm_wav(temp_path)
                voice_check = verify_shop_speaker(shop_id, prepared_wav)
            except (InvalidAudioError, ValueError) as err:
                return jsonify({
                    "success": False,
                    "error": str(err)
                }), 422

            if not voice_check["authorized"]:
                app.logger.info(
                    "Voice verification rejected shop=%s score=%s",
                    shop_id,
                    voice_check.get("score"),
                )
                deny_msg = "Aawaz verify nahi hui. Sirf shopkeeper hi Chotu ko command de sakte hain."
                return jsonify({
                    "success": False,
                    "unauthorized_voice": True,
                    "voice_score": voice_check.get("score"),
                    "error": deny_msg,
                    "response": deny_msg,
                }), 403
            app.logger.info(
                "Voice verification passed shop=%s score=%s",
                shop_id,
                voice_check.get("score"),
            )

        # 1. Speech to text (reuse prepared WAV if already converted).
        try:
            stt_result = transcribe_audio(
                prepared_wav or temp_path,
                language_code="hi-IN"
            )
        except (InvalidAudioError, ValueError):
            app.logger.warning("Invalid or empty audio received on /voice/transcribe")
            return jsonify({
                "success": False,
                "error": "Audio clear nahi hai ya empty hai. Kripya dobara boliye."
            }), 422
        except (STTUpstreamError, Exception):
            app.logger.exception("Gnani STT upstream error on /voice/transcribe")
            return jsonify({
                "success": False,
                "error": "Abhi speech service busy hai. Kripya thodi der baad dobara boliye."
            }), 503

        transcript = stt_result.get("transcript", "").strip()

        if not transcript:
            return jsonify({
                "success": False,
                "error": "Speech could not be recognised."
            }), 422

        # 2. Load this shop's products (with aliases & packs) and customers.
        products = (
            Product.query
            .options(joinedload(Product.aliases), joinedload(Product.packs))
            .filter_by(shop_id=shop_id)
            .all()
        )

        customers = Customer.query.filter_by(
            shop_id=shop_id
        ).all()

        shop_context = build_shop_context(products, customers)

        # 3. Retrieve any active conversation.
        active_conversation = get_active_conversation(
            user_id,
            shop_id
        )

        conversation_result = None

        # --------------------------------------------------
        # 4. Handle existing conversations FIRST (avoid redundant NLU calls).
        # --------------------------------------------------
        if active_conversation is not None:
            if active_conversation.get("type") == "customer_payment":
                nlu_result = understand_user_message(
                    transcript,
                    context=active_conversation,
                    shop_context=shop_context
                )
                intent = nlu_result.get("intent")

                # Do not allow a clearly separate new sale to silently overwrite repayment.
                if intent == "record_sale":
                    conversation_result = {
                        "status": "PENDING_TRANSACTION_EXISTS",
                        "response": (
                            "Ek repayment abhi pending hai. "
                            "Pehle usse complete ya cancel kar dijiye."
                        )
                    }
                elif intent in ("greeting", "out_of_scope") and nlu_result.get("response"):
                    conversation_result = {
                        "status": "CONVERSATIONAL_INTERRUPTION",
                        "response": nlu_result["response"],
                    }
                elif intent == "query_records":
                    conversation_result = _handle_query_records(
                        nlu_result=nlu_result,
                        transcript=transcript,
                        shop_id=shop_id,
                        products=products,
                        customers=customers
                    )
                elif intent == "calculate":
                    conversation_result = handle_calculation_request(
                        nlu_result=nlu_result,
                        products=products
                    )
                else:
                    conversation_result = handle_payment_reply(
                        user_id=user_id,
                        shop_id=shop_id,
                        reply=transcript,
                        customers=customers,
                        nlu_result=nlu_result
                    )
                    nlu_result = {
                        "intent": "conversation_reply",
                        "confidence": "not_applicable"
                    }
            elif active_conversation.get("type") == "purchase_order":
                conversation_result = handle_purchase_reply(
                    user_id=user_id,
                    shop_id=shop_id,
                    user_role=getattr(current_user, "role", "employee"),
                    reply=transcript,
                )
                nlu_result = {
                    "intent": "conversation_reply",
                    "confidence": "not_applicable"
                }
            else:
                conversation_result = handle_conversation_reply(
                    user_id=user_id,
                    shop_id=shop_id,
                    reply=transcript,
                    products=products,
                    customers=customers
                )
                nlu_result = {
                    "intent": "conversation_reply",
                    "confidence": "not_applicable"
                }

        else:
            # 5. Run DB-grounded NLU for new utterances.
            nlu_result = understand_user_message(
                transcript,
                shop_context=shop_context
            )
            intent = nlu_result.get("intent")

            if intent == "record_payment":
                entities = nlu_result.get("entities") or {}
                conversation_result = begin_payment_conversation(
                    user_id=user_id,
                    shop_id=shop_id,
                    transcript=transcript,
                    entities=entities,
                    customers=customers,
                    addressed_assistant=bool(nlu_result.get("addressed_assistant", False)),
                )

            elif intent == "record_sale":
                entities = resolve_llm_entities(
                    nlu_result,
                    products,
                    customers,
                    transcript=transcript
                )

                if entities.get("product_status") == "AMBIGUOUS":
                    conversation_result = begin_product_clarification(
                        user_id=user_id,
                        shop_id=shop_id,
                        entities=entities
                    )
                else:
                    conversation_result = begin_sale(
                        user_id=user_id,
                        shop_id=shop_id,
                        entities=entities,
                        products=products,
                        customers=customers
                    )

            elif intent == "query_records":
                conversation_result = _handle_query_records(
                    nlu_result=nlu_result,
                    transcript=transcript,
                    shop_id=shop_id,
                    products=products,
                    customers=customers
                )

            elif intent == "manage_purchase":
                conversation_result = begin_purchase_conversation(
                    user_id=user_id,
                    shop_id=shop_id,
                    user_role=getattr(current_user, "role", "employee"),
                    nlu_result=nlu_result,
                    transcript=transcript,
                    products=products,
                )

            elif intent == "calculate":
                conversation_result = handle_calculation_request(
                    nlu_result=nlu_result,
                    products=products
                )

            else:
                response_text = (
                    nlu_result.get("response")
                    or "Maaf kijiye, main samajh nahi paaya. Kripya dobara boliye."
                )
                audio_base64 = generate_response_audio(response_text)

                return jsonify({
                    "success": True,
                    "transcript": transcript,
                    "intent": nlu_result,
                    "response": response_text,
                    "audio": audio_base64,
                    "audio_mime": TTS_AUDIO_MIME,
                }), 200

        # --------------------------------------------------
        # 6. Return Chotu's response.
        # --------------------------------------------------
        response_text = (
            (conversation_result or {}).get("response")
            or "Maaf kijiye, main samajh nahi paaya. Kripya dobara boliye."
        )
        audio_base64 = generate_response_audio(response_text)

        return jsonify({
            "success": True,
            "transcript": transcript,
            "intent": nlu_result,
            "conversation": {
                "status": conversation_result.get("status"),
                "response": response_text,
                "sale_id": conversation_result.get("sale_id"),
                "total_amount": conversation_result.get("total_amount"),
                "details": conversation_result.get("details"),
            },
            "response": response_text,
            "audio": audio_base64,
            "audio_mime": TTS_AUDIO_MIME,
            "end_to_end_latency": stt_result.get("end_to_end_latency"),
            "processing_time": stt_result.get("processing_time"),
            "model": stt_result.get("model")
        }), 200

    except Exception as error:
        app.logger.exception("Voice processing failed")

        return jsonify({
            "success": False,
            "error": str(error)
        }), 500

    finally:
        if cleanup_wav and prepared_wav and os.path.exists(prepared_wav):
            os.remove(prepared_wav)
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)
