import logging

from services.intent_parser import detect_intent
from services.llm_service import understand_message


logger = logging.getLogger(__name__)


def build_safe_response(
    response="Maaf kijiye, main samajh nahi paaya. Kripya dobara boliye."
):
    return {
        "intent": "unknown",
        "confidence": "low",
        "language": "hinglish",
        "addressed_assistant": False,
        "entities": {
            "customer": None,
            "items": [],
            "amount": None,
            "payment_method": None,
            "query_type": None,
            "calculation": None,
        },
        "missing_info": [],
        "needs_clarification": True,
        "clarification_reason": "AI service unavailable or unable to interpret the message.",
        "response": response
    }


def understand_user_message(text, context=None, shop_context=None):

    if not text or not text.strip():
        return build_safe_response("Kripya dobara boliye.")

    # Only fast-path pure greetings when no conversation is pending.
    if context is None:
        rule_result = detect_intent(text)
        if (
            rule_result["intent"] == "greeting"
            and rule_result["confidence"] == "high"
        ):
            return {
                "intent": "greeting",
                "confidence": "high",
                "language": "hinglish",
                "addressed_assistant": "chotu" in text.lower() or "छोटू" in text,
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
                "response": "Namaste! Main Chotu hoon. Bataiye, kya kaam hai?"
            }

    try:
        return understand_message(
            text,
            context=context,
            shop_context=shop_context
        )

    except Exception:
        logger.exception("Groq NLU failed.")

        if context:
            return {
                "intent": "record_payment" if context.get("type") == "customer_payment" else "unknown",
                "confidence": "low",
                "language": "hinglish",
                "addressed_assistant": False,
                "entities": {
                    "customer": None,
                    "items": [],
                    "amount": None,
                    "payment_method": None,
                    "query_type": None,
                    "calculation": None,
                },
                "missing_info": [],
                "needs_clarification": True,
                "clarification_reason": "Groq unavailable during ongoing conversation reply.",
                "response": "Maaf kijiye, dobara bataiye."
            }

        # Never start a new transaction based only on regex intent.
        return build_safe_response(
            "Abhi AI service se connection nahi ho pa raha hai. "
            "Kripya thodi der baad dobara boliye."
        )
