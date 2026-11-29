import re
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
import unicodedata


UNIT_ALIASES = {
    "kg": "kg", "kilo": "kg", "kilos": "kg",
    "kilogram": "kg", "kilograms": "kg",
    "किलो": "kg", "किलोग्राम": "kg", "केजी": "kg",

    "g": "g", "gm": "g", "gms": "g", "gram": "g", "grams": "g",
    "ग्राम": "g", "ग्राम्स": "g",

    "litre": "litre", "liter": "litre",
    "litres": "litre", "liters": "litre", "l": "litre", "ltr": "litre",
    "लीटर": "litre", "लिटर": "litre",

    "ml": "ml", "millilitre": "ml", "milliliter": "ml",
    "मिलीलीटर": "ml", "मिली लीटर": "ml", "एमएल": "ml",

    "piece": "piece", "pieces": "piece", "pc": "piece", "pcs": "piece",
    "पीस": "piece", "नग": "piece", "अदद": "piece",

    "packet": "packet", "packets": "packet", "pack": "packet", "packs": "packet",
    "pkt": "packet", "पैकेट": "packet", "पैकेट्स": "packet", "पैक": "packet",

    "bottle": "bottle", "bottles": "bottle",
    "बोतल": "bottle", "बोतलें": "bottle",

    "box": "box", "boxes": "box",
    "बॉक्स": "box", "डिब्बा": "box", "डिब्बे": "box",

    "dozen": "dozen", "dozens": "dozen",
    "दर्जन": "dozen",

    "bag": "bag", "bags": "bag", "bori": "bag",
    "बैग": "bag", "बोरी": "bag",
}

PAYMENT_ALIASES = {
    "cash": "cash",
    "nagad": "cash",
    "nakad": "cash",
    "नकद": "cash",
    "कैश": "cash",

    "upi": "upi",
    "online": "upi",
    "phonepe": "upi",
    "phone pe": "upi",
    "google pay": "upi",
    "gpay": "upi",
    "g pay": "upi",
    "paytm": "upi",
    "bhim": "upi",
    "यूपीआई": "upi",
    "ऑनलाइन": "upi",
    "फोनपे": "upi",
    "गूगल पे": "upi",
    "पेटीएम": "upi",

    "udhaar": "udhaar",
    "udhar": "udhaar",
    "udhaari": "udhaar",
    "udhari": "udhaar",
    "credit": "udhaar",
    "khata": "udhaar",
    "khate": "udhaar",
    "baki": "udhaar",
    "baaki": "udhaar",
    "उधार": "udhaar",
    "उधारी": "udhaar",
    "क्रेडिट": "udhaar",
    "खाते": "udhaar",
}

# Supplementary common Hindi-English shop vocabulary.
# Primary understanding comes from Groq + DB context + transliteration/fuzzy matching.
WORD_SYNONYMS = {
    "chawal": "rice",
    "chaawal": "rice",
    "चावल": "rice",
    "cheeni": "sugar",
    "chini": "sugar",
    "shakkar": "sugar",
    "शक्कर": "sugar",
    "चीनी": "sugar",
    "aata": "flour",
    "atta": "flour",
    "आटा": "flour",
    "tel": "oil",
    "तेल": "oil",
    "namak": "salt",
    "नमक": "salt",
    "doodh": "milk",
    "dudh": "milk",
    "दूध": "milk",
    "daal": "dal",
    "दाल": "dal",
    "chai": "tea",
    "चाय": "tea",
    "sabun": "soap",
    "साबुन": "soap",
    "anda": "egg",
    "ande": "egg",
    "अंडा": "egg",
    "अंडे": "egg",
    "paani": "water",
    "पानी": "water",
    "राइस": "rice",
    "बासमती": "basmati",
}

DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

NUMBER_WORDS = {
    "zero": Decimal("0"), "shunya": Decimal("0"), "शून्य": Decimal("0"),
    "quarter": Decimal("0.25"), "paav": Decimal("0.25"), "pao": Decimal("0.25"),
    "पाव": Decimal("0.25"), "चौथाई": Decimal("0.25"),
    "half": Decimal("0.5"), "aadha": Decimal("0.5"), "adha": Decimal("0.5"),
    "aadhi": Decimal("0.5"), "आधा": Decimal("0.5"), "आधी": Decimal("0.5"),
    "sava": Decimal("1.25"), "सवा": Decimal("1.25"),
    "dedh": Decimal("1.5"), "डेढ़": Decimal("1.5"), "डेढ़": Decimal("1.5"),
    "dhai": Decimal("2.5"), "ढाई": Decimal("2.5"),
    "one": Decimal("1"), "ek": Decimal("1"), "एक": Decimal("1"),
    "two": Decimal("2"), "do": Decimal("2"), "दो": Decimal("2"),
    "three": Decimal("3"), "teen": Decimal("3"), "तीन": Decimal("3"),
    "four": Decimal("4"), "char": Decimal("4"), "chaar": Decimal("4"), "चार": Decimal("4"),
    "five": Decimal("5"), "paanch": Decimal("5"), "panch": Decimal("5"), "पांच": Decimal("5"), "पाँच": Decimal("5"),
    "six": Decimal("6"), "chhah": Decimal("6"), "chhe": Decimal("6"), "छह": Decimal("6"), "छे": Decimal("6"),
    "seven": Decimal("7"), "saat": Decimal("7"), "सात": Decimal("7"),
    "eight": Decimal("8"), "aath": Decimal("8"), "आठ": Decimal("8"),
    "nine": Decimal("9"), "nau": Decimal("9"), "नौ": Decimal("9"),
    "ten": Decimal("10"), "das": Decimal("10"), "दस": Decimal("10"),
    "eleven": Decimal("11"), "gyarah": Decimal("11"), "ग्यारह": Decimal("11"),
    "twelve": Decimal("12"), "barah": Decimal("12"), "बारह": Decimal("12"),
    "fifteen": Decimal("15"), "pandrah": Decimal("15"), "पंद्रह": Decimal("15"),
    "twenty": Decimal("20"), "bees": Decimal("20"), "बीस": Decimal("20"),
    "twenty five": Decimal("25"), "pachees": Decimal("25"), "पच्चीस": Decimal("25"),
    "thirty": Decimal("30"), "tees": Decimal("30"), "तीस": Decimal("30"),
    "forty": Decimal("40"), "chalis": Decimal("40"), "चालीस": Decimal("40"),
    "fifty": Decimal("50"), "pachas": Decimal("50"), "पचास": Decimal("50"),
    "hundred": Decimal("100"), "sau": Decimal("100"), "सौ": Decimal("100"),
    "five hundred": Decimal("500"), "paanch sau": Decimal("500"), "पांच सौ": Decimal("500"),
    "thousand": Decimal("1000"), "hazaar": Decimal("1000"), "hazar": Decimal("1000"), "हजार": Decimal("1000"), "हज़ार": Decimal("1000"),
}

FUZZY_THRESHOLD = 0.84
FUZZY_MIN_MARGIN = 0.08

_DEVANAGARI_INDEPENDENT_VOWELS = {
    "अ": "a", "आ": "aa", "इ": "i", "ई": "ee", "उ": "u", "ऊ": "oo",
    "ऋ": "ri", "ए": "e", "ऐ": "ai", "ओ": "o", "औ": "au",
    "ऑ": "o", "ऍ": "e",
}

_DEVANAGARI_MATRAS = {
    "ा": "aa", "ि": "i", "ी": "ee", "ु": "u", "ू": "oo",
    "ृ": "ri", "े": "e", "ै": "ai", "ो": "o", "ौ": "au",
    "ॉ": "o", "ॅ": "e",
}

_DEVANAGARI_CONSONANTS = {
    "क": "k", "ख": "kh", "ग": "g", "घ": "gh", "ङ": "ng",
    "च": "ch", "छ": "chh", "ज": "j", "झ": "jh", "ञ": "ny",
    "ट": "t", "ठ": "th", "ड": "d", "ढ": "dh", "ण": "n",
    "त": "t", "थ": "th", "द": "d", "ध": "dh", "न": "n",
    "प": "p", "फ": "ph", "ब": "b", "भ": "bh", "म": "m",
    "य": "y", "र": "r", "ल": "l", "व": "v",
    "श": "sh", "ष": "sh", "स": "s", "ह": "h",
    "क़": "q", "ख़": "kh", "ग़": "gh", "ज़": "z", "फ़": "f",
    "ड़": "d", "ढ़": "dh", "य़": "y",
}

_DEVANAGARI_MODIFIERS = {
    "ं": "n", "ँ": "n", "ः": "h",
}

_HALANT = "्"
_NUKTA = "़"


def _transliterate_devanagari_word(word):
    """Deterministically transliterate a Devanagari word to approximate Roman script."""
    out = []
    n = len(word)
    i = 0

    while i < n:
        ch = word[i]
        next_ch = word[i + 1] if i + 1 < n else ""

        # Check consonant + nukta pair.
        if next_ch == _NUKTA and (ch + next_ch) in _DEVANAGARI_CONSONANTS:
            base = _DEVANAGARI_CONSONANTS[ch + next_ch]
            i += 2
        elif ch in _DEVANAGARI_CONSONANTS:
            base = _DEVANAGARI_CONSONANTS[ch]
            i += 1
        elif ch in _DEVANAGARI_INDEPENDENT_VOWELS:
            out.append(_DEVANAGARI_INDEPENDENT_VOWELS[ch])
            i += 1
            continue
        elif ch in _DEVANAGARI_MATRAS:
            out.append(_DEVANAGARI_MATRAS[ch])
            i += 1
            continue
        elif ch in _DEVANAGARI_MODIFIERS:
            out.append(_DEVANAGARI_MODIFIERS[ch])
            i += 1
            continue
        elif ch == _HALANT or ch == _NUKTA:
            i += 1
            continue
        else:
            out.append(ch)
            i += 1
            continue

        out.append(base)
        following = word[i] if i < n else ""

        if following == _HALANT:
            i += 1
        elif following in _DEVANAGARI_MATRAS:
            out.append(_DEVANAGARI_MATRAS[following])
            i += 1
        elif following in _DEVANAGARI_MODIFIERS:
            # Inherent 'a' before anusvara/chandrabindu (e.g. सं -> san)
            out.append("a")
            out.append(_DEVANAGARI_MODIFIERS[following])
            i += 1
        elif following in _DEVANAGARI_CONSONANTS or following in _DEVANAGARI_INDEPENDENT_VOWELS:
            # Inherent schwa inside word, but omit at word end (e.g. रमेश -> ramesh).
            out.append("a")

    return "".join(out)


def transliterate_to_roman(text):
    """Transliterate any Devanagari words inside text into Roman script."""
    if not text:
        return ""

    tokens = str(text).split()
    converted = []
    for token in tokens:
        if any("\u0900" <= c <= "\u097F" for c in token):
            converted.append(_transliterate_devanagari_word(token))
        else:
            converted.append(token)
    return " ".join(converted)


def phonetic_key(text, apply_product_synonyms=False):
    """
    Build a script-independent phonetic comparison key for Indian names and products.
    Handles Devanagari/Roman/Hinglish spelling variations (e.g. 'रमेश' <-> 'ramesh').
    """
    norm = normalize(text)
    if not norm:
        return ""

    if apply_product_synonyms:
        words = [WORD_SYNONYMS.get(w, w) for w in norm.split()]
        norm = " ".join(words)
    roman = transliterate_to_roman(norm).lower()

    # Phonetic folding for common Hindi-English transliteration differences
    roman = roman.replace("chh", "ch")
    roman = roman.replace("sh", "s")
    roman = roman.replace("ph", "f")
    roman = roman.replace("v", "w")
    roman = roman.replace("z", "j")
    roman = roman.replace("q", "k")
    roman = roman.replace("aa", "a")
    roman = roman.replace("ee", "i")
    roman = roman.replace("oo", "u")
    roman = roman.replace("ai", "e")
    roman = roman.replace("au", "o")
    # Collapse repeated consecutive letters (e.g. maggi -> magi, atta -> ata)
    roman = re.sub(r"([a-z])\1+", r"\1", roman)
    return re.sub(r"\s+", " ", roman).strip()


def normalize(text):
    if text is None:
        return ""

    text = unicodedata.normalize("NFKC", str(text))
    text = text.translate(DEVANAGARI_DIGITS)
    text = text.lower().strip()

    # Remove punctuation while preserving Hindi (including matras) and English words.
    text = re.sub(
        r"[^\w\s\u0900-\u097F]",
        " ",
        text,
        flags=re.UNICODE
    )

    text = re.sub(r"\s+", " ", text).strip()
    return text


def normalize_product_phrase(text):
    words = normalize(text).split()

    return " ".join(
        WORD_SYNONYMS.get(word, word)
        for word in words
    )


def normalize_unit(unit):
    if not unit:
        return None
    cleaned = normalize(unit)
    return UNIT_ALIASES.get(cleaned, cleaned)


def convert_quantity_to_product_unit(quantity, spoken_unit, product_unit):
    """
    Convert compatible spoken units into the product's stored stock unit.
    Returns (converted_quantity, is_compatible).
    """
    if quantity is None:
        return None, False

    qty = Decimal(str(quantity))
    if not spoken_unit:
        return qty, True

    src = normalize_unit(spoken_unit)
    dst = normalize_unit(product_unit)

    if not src or not dst or src == dst:
        return qty, True

    conversions = {
        ("g", "kg"): Decimal("0.001"),
        ("kg", "g"): Decimal("1000"),
        ("ml", "litre"): Decimal("0.001"),
        ("litre", "ml"): Decimal("1000"),
        ("dozen", "piece"): Decimal("12"),
    }

    factor = conversions.get((src, dst))
    if factor is None:
        return None, False

    return (qty * factor).quantize(Decimal("0.001")), True


def strip_assistant_vocative(text):
    """
    Strip vocative addressing of 'Chotu' / 'छोटू' without removing legitimate
    uses where Chotu is the subject/recipient of a transaction (e.g. 'Chotu ko ...').
    """
    if not text:
        return ""

    norm = normalize(text)
    tokens = norm.split()
    if not tokens:
        return ""

    chotu_forms = {"chotu", "chhotu", "छोटू", "छोटु"}
    filler_forms = {"hey", "hi", "hello", "arre", "are", "oye", "ji", "bhai", "अरे", "सुनो", "suno"}
    postpositions = {"ko", "ne", "se", "ka", "ki", "ke", "को", "ने", "से", "का", "की", "के"}

    # Strip leading filler + Chotu when NOT followed by a transaction postposition
    idx = 0
    while idx < len(tokens) and tokens[idx] in filler_forms:
        idx += 1

    if idx < len(tokens) and tokens[idx] in chotu_forms:
        next_tok = tokens[idx + 1] if idx + 1 < len(tokens) else ""
        if next_tok not in postpositions:
            # Drop filler + vocative Chotu (+ optional "ji")
            end_idx = idx + 1
            if end_idx < len(tokens) and tokens[end_idx] in {"ji", "जी"}:
                end_idx += 1
            tokens = tokens[:idx] + tokens[end_idx:]

    # Strip trailing vocative Chotu (e.g. "aaj ki sale kitni hui chotu")
    if len(tokens) >= 2 and tokens[-1] in chotu_forms and tokens[-2] not in postpositions:
        tokens = tokens[:-1]

    return " ".join(tokens).strip()


def parse_spoken_number(text):
    """Parse numeric digits or common Hindi/Hinglish/English number words."""
    if text is None:
        return None

    norm = normalize(text)
    if not norm:
        return None

    # Direct numeric token
    digit_match = re.search(r"(?:^|\s)(\d+(?:\.\d+)?)(?=\s|$)", norm)
    if digit_match:
        try:
            val = Decimal(digit_match.group(1))
            if val.is_finite():
                return val
        except InvalidOperation:
            pass

    # Multi-word number phrases first (longest first)
    for phrase in sorted(NUMBER_WORDS, key=len, reverse=True):
        if _contains_phrase_raw(norm, phrase):
            return NUMBER_WORDS[phrase]

    return None


def _contains_phrase_raw(normalized_text, normalized_phrase):
    if not normalized_text or not normalized_phrase:
        return False
    return re.search(
        rf"(?:^|\s){re.escape(normalized_phrase)}(?=\s|$)",
        normalized_text,
        flags=re.UNICODE
    ) is not None


def _contains_phrase(text, phrase):
    phrase = normalize_product_phrase(phrase)
    return _contains_phrase_raw(text, phrase)


def extract_amount(text):
    if not text:
        return None
    norm = normalize(text)

    patterns = [
        r"₹\s*(\d+(?:\.\d+)?)",
        r"(?:^|\s)(\d+(?:\.\d+)?)\s*(?:rupees|rupee|rupaye|rupaiye|rupya|rs|रुपये|रुपए|रुपया|रु)(?=\s|$)",
        r"(?:^|\s)(\d+(?:\.\d+)?)\s*(?:ka|ki|ke|का|की|के)\b",
    ]

    raw_clean = unicodedata.normalize("NFKC", str(text)).translate(DEVANAGARI_DIGITS)
    for pattern in patterns:
        match = re.search(pattern, raw_clean if "₹" in pattern else norm, re.IGNORECASE)
        if match:
            try:
                return Decimal(match.group(1))
            except InvalidOperation:
                return None

    # Try Hindi/English number words followed by currency words
    currency_match = re.search(
        r"(.+?)\s+(?:rupees|rupee|rupaye|rupaiye|rupya|rs|रुपये|रुपए|रुपया)(?=\s|$)",
        norm
    )
    if currency_match:
        val = parse_spoken_number(currency_match.group(1))
        if val is not None:
            return val

    # Standalone number if text is a short numeric reply (used in slot fallback)
    if re.fullmatch(r"\d+(?:\.\d+)?", norm):
        try:
            return Decimal(norm)
        except InvalidOperation:
            return None

    return None


def extract_quantity(text):
    if not text:
        return None, None
    norm = normalize(text)

    unit_pattern = "|".join(
        re.escape(u) for u in sorted(UNIT_ALIASES.keys(), key=len, reverse=True)
    )

    match = re.search(
        rf"(?:^|\s)(\d+(?:\.\d+)?)\s*({unit_pattern})(?=\s|$)",
        norm,
        flags=re.UNICODE
    )
    if match:
        try:
            quantity = Decimal(match.group(1))
            spoken_unit = match.group(2).lower()
            return quantity, UNIT_ALIASES.get(spoken_unit)
        except InvalidOperation:
            pass

    # Number word + unit (e.g. "दो किलो", "आधा किलो", "ek packet")
    word_unit_match = re.search(
        rf"(.+?)\s+({unit_pattern})(?=\s|$)",
        norm,
        flags=re.UNICODE
    )
    if word_unit_match:
        val = parse_spoken_number(word_unit_match.group(1))
        if val is not None:
            spoken_unit = word_unit_match.group(2).lower()
            return val, UNIT_ALIASES.get(spoken_unit)

    # Pure number reply without unit (e.g., "2" or "2.5" or "दो")
    if re.fullmatch(r"\d+(?:\.\d+)?", norm):
        try:
            return Decimal(norm), None
        except InvalidOperation:
            return None, None

    word_only = NUMBER_WORDS.get(norm)
    if word_only is not None:
        return word_only, None

    return None, None


def _product_names(product):
    names = [product.name]

    names.extend(
        alias.alias
        for alias in getattr(product, "aliases", [])
        if getattr(alias, "alias", None)
    )

    return list(dict.fromkeys(
        name for name in names
        if name and str(name).strip()
    ))


def _fuzzy_score_phrases(text_key, phrase_key):
    phrase_tokens = phrase_key.split()
    if not phrase_tokens or any(len(token) < 3 for token in phrase_tokens):
        return 0.0

    text_tokens = text_key.split()
    width = len(phrase_tokens)
    if len(text_tokens) < width:
        # Also compare full string when spoken phrase has fewer words than DB name
        if len(phrase_key) >= 4 and len(text_key) >= 3:
            return SequenceMatcher(None, phrase_key, text_key).ratio()
        return 0.0

    best = 0.0
    for start in range(len(text_tokens) - width + 1):
        window = " ".join(text_tokens[start:start + width])
        best = max(best, SequenceMatcher(None, phrase_key, window).ratio())

    return best


def find_product_match(text, products):
    normalized_text = normalize_product_phrase(text)
    phonetic_text = phonetic_key(text, apply_product_synonyms=True)

    if not normalized_text:
        return {
            "status": "NOT_FOUND",
            "product": None,
            "candidates": [],
            "match_type": None
        }

    exact_matches = []
    partial_matches = []
    phonetic_exact = []

    spoken_tokens = set(normalized_text.split())
    spoken_phonetic_tokens = set(phonetic_text.split())

    for product in products:
        for name in _product_names(product):
            normalized_name = normalize_product_phrase(name)
            phonetic_name = phonetic_key(name, apply_product_synonyms=True)

            if not normalized_name:
                continue

            # 1. Exact full match (spoken == DB name/alias)
            if normalized_text == normalized_name:
                exact_matches.append((product, len(normalized_name) + 1000))
                continue

            # 2. Full DB name appears as phrase inside spoken text (e.g. "basmati rice" in "basmati rice packet")
            if _contains_phrase_raw(normalized_text, normalized_name):
                exact_matches.append((product, len(normalized_name)))
                continue

            # 3. Phonetic/transliterated exact match (e.g. "टाटा साल्ट" == "tata salt")
            if phonetic_text and phonetic_name and (
                phonetic_text == phonetic_name
                or _contains_phrase_raw(phonetic_text, phonetic_name)
            ):
                phonetic_exact.append((product, len(phonetic_name)))
                continue

            # 4. Generic/subset token match (e.g. spoken "rice" matches "Basmati Rice", "Kolam Rice")
            name_tokens = set(normalized_name.split())
            name_phonetic_tokens = set(phonetic_name.split())
            if (
                _contains_phrase_raw(normalized_name, normalized_text)
                or (spoken_tokens and spoken_tokens.issubset(name_tokens))
                or (spoken_phonetic_tokens and spoken_phonetic_tokens.issubset(name_phonetic_tokens))
            ):
                partial_matches.append(product)

    if exact_matches:
        best_length = max(length for _, length in exact_matches)
        best_products = list({
            product.id: product
            for product, length in exact_matches
            if length == best_length
        }.values())

        if len(best_products) == 1:
            return {
                "status": "FOUND",
                "product": best_products[0],
                "candidates": best_products,
                "match_type": "exact"
            }

        return {
            "status": "AMBIGUOUS",
            "product": None,
            "candidates": best_products,
            "match_type": "exact"
        }

    if phonetic_exact:
        best_length = max(length for _, length in phonetic_exact)
        best_products = list({
            product.id: product
            for product, length in phonetic_exact
            if length == best_length
        }.values())

        if len(best_products) == 1:
            return {
                "status": "FOUND",
                "product": best_products[0],
                "candidates": best_products,
                "match_type": "phonetic"
            }

        return {
            "status": "AMBIGUOUS",
            "product": None,
            "candidates": best_products,
            "match_type": "phonetic"
        }

    if partial_matches:
        unique_products = list({
            product.id: product
            for product in partial_matches
        }.values())

        if len(unique_products) == 1:
            return {
                "status": "FOUND",
                "product": unique_products[0],
                "candidates": unique_products,
                "match_type": "generic"
            }

        return {
            "status": "AMBIGUOUS",
            "product": None,
            "candidates": unique_products,
            "match_type": "generic"
        }

    # 5. Controlled fuzzy matching on phonetic keys
    fuzzy_candidates = []
    for product in products:
        score = max(
            (
                max(
                    _fuzzy_score_phrases(normalized_text, normalize_product_phrase(name)),
                    _fuzzy_score_phrases(phonetic_text, phonetic_key(name, apply_product_synonyms=True))
                )
                for name in _product_names(product)
            ),
            default=0.0
        )

        if score >= FUZZY_THRESHOLD:
            fuzzy_candidates.append((product, score))

    fuzzy_candidates.sort(key=lambda item: item[1], reverse=True)

    if not fuzzy_candidates:
        return {
            "status": "NOT_FOUND",
            "product": None,
            "candidates": [],
            "match_type": None
        }

    if (
        len(fuzzy_candidates) > 1
        and fuzzy_candidates[0][1] - fuzzy_candidates[1][1] < FUZZY_MIN_MARGIN
    ):
        close_matches = [
            product
            for product, score in fuzzy_candidates
            if fuzzy_candidates[0][1] - score < FUZZY_MIN_MARGIN
        ]

        return {
            "status": "AMBIGUOUS",
            "product": None,
            "candidates": close_matches,
            "match_type": "fuzzy"
        }

    selected = fuzzy_candidates[0][0]
    return {
        "status": "FOUND",
        "product": selected,
        "candidates": [selected],
        "match_type": "fuzzy"
    }


def find_product(text, products):
    """Backward-compatible helper."""
    return find_product_match(text, products)["product"]


def find_customer_match(text, customers, strip_vocative=False):
    """
    Resolve a spoken customer name or utterance against the shop's customer list.
    Returns status FOUND | AMBIGUOUS | NOT_FOUND | NOT_PROVIDED with candidates.
    """
    cleaned_input = strip_assistant_vocative(text) if strip_vocative else normalize(text)
    if not cleaned_input:
        return {
            "status": "NOT_PROVIDED",
            "customer": None,
            "candidates": [],
            "match_type": None
        }

    phonetic_input = phonetic_key(cleaned_input)
    input_tokens = set(cleaned_input.split())
    input_phonetic_tokens = set(phonetic_input.split())

    exact_matches = []
    phonetic_matches = []
    partial_matches = []

    for customer in customers:
        cust_norm = normalize(customer.name)
        cust_phonetic = phonetic_key(customer.name)
        if not cust_norm:
            continue

        if cleaned_input == cust_norm:
            exact_matches.append((customer, len(cust_norm) + 1000))
        elif _contains_phrase_raw(cleaned_input, cust_norm):
            exact_matches.append((customer, len(cust_norm)))
        elif phonetic_input and cust_phonetic and (
            phonetic_input == cust_phonetic
            or _contains_phrase_raw(phonetic_input, cust_phonetic)
        ):
            phonetic_matches.append((customer, len(cust_phonetic)))
        else:
            cust_tokens = set(cust_norm.split())
            cust_p_tokens = set(cust_phonetic.split())
            # Match first name / partial name only when it's a whole token >= 3 chars
            if (
                (len(cleaned_input) >= 3 and _contains_phrase_raw(cust_norm, cleaned_input))
                or (len(phonetic_input) >= 3 and _contains_phrase_raw(cust_phonetic, phonetic_input))
                or (input_tokens and all(len(t) >= 3 for t in input_tokens) and input_tokens.issubset(cust_tokens))
                or (input_phonetic_tokens and all(len(t) >= 3 for t in input_phonetic_tokens) and input_phonetic_tokens.issubset(cust_p_tokens))
            ):
                partial_matches.append(customer)

    if exact_matches:
        best_len = max(length for _, length in exact_matches)
        best = list({
            c.id: c for c, length in exact_matches if length == best_len
        }.values())
        if len(best) == 1:
            return {"status": "FOUND", "customer": best[0], "candidates": best, "match_type": "exact"}
        return {"status": "AMBIGUOUS", "customer": None, "candidates": best, "match_type": "exact"}

    if phonetic_matches:
        best_len = max(length for _, length in phonetic_matches)
        best = list({
            c.id: c for c, length in phonetic_matches if length == best_len
        }.values())
        if len(best) == 1:
            return {"status": "FOUND", "customer": best[0], "candidates": best, "match_type": "phonetic"}
        return {"status": "AMBIGUOUS", "customer": None, "candidates": best, "match_type": "phonetic"}

    if partial_matches:
        unique = list({c.id: c for c in partial_matches}.values())
        if len(unique) == 1:
            return {"status": "FOUND", "customer": unique[0], "candidates": unique, "match_type": "partial"}
        return {"status": "AMBIGUOUS", "customer": None, "candidates": unique, "match_type": "partial"}

    # Controlled fuzzy match on phonetic keys
    fuzzy_candidates = []
    for customer in customers:
        score = max(
            _fuzzy_score_phrases(cleaned_input, normalize(customer.name)),
            _fuzzy_score_phrases(phonetic_input, phonetic_key(customer.name))
        )
        if score >= FUZZY_THRESHOLD:
            fuzzy_candidates.append((customer, score))

    fuzzy_candidates.sort(key=lambda item: item[1], reverse=True)
    if not fuzzy_candidates:
        return {"status": "NOT_FOUND", "customer": None, "candidates": [], "match_type": None}

    if (
        len(fuzzy_candidates) > 1
        and fuzzy_candidates[0][1] - fuzzy_candidates[1][1] < FUZZY_MIN_MARGIN
    ):
        close = [
            c for c, score in fuzzy_candidates
            if fuzzy_candidates[0][1] - score < FUZZY_MIN_MARGIN
        ]
        return {"status": "AMBIGUOUS", "customer": None, "candidates": close, "match_type": "fuzzy"}

    selected = fuzzy_candidates[0][0]
    return {"status": "FOUND", "customer": selected, "candidates": [selected], "match_type": "fuzzy"}


def find_customer(text, customers, strip_vocative=False):
    """Backward-compatible helper returning Customer or None."""
    result = find_customer_match(text, customers, strip_vocative=strip_vocative)
    return result["customer"] if result["status"] == "FOUND" else None


def extract_payment_method(text):
    normalized_text = normalize(text)
    if not normalized_text:
        return None

    for phrase in sorted(PAYMENT_ALIASES.keys(), key=len, reverse=True):
        if _contains_phrase_raw(normalized_text, phrase):
            return PAYMENT_ALIASES[phrase]

    return None


def extract_entities(text, products, customers):
    normalized_text = normalize(text)

    product_match = find_product_match(normalized_text, products)
    quantity, unit = extract_quantity(normalized_text)
    cust_match = find_customer_match(normalized_text, customers, strip_vocative=True)

    return {
        "product": product_match["product"],
        "product_status": product_match["status"],
        "product_candidates": product_match["candidates"],
        "product_match_type": product_match["match_type"],
        "customer": cust_match["customer"],
        "customer_status": cust_match["status"],
        "customer_candidates": cust_match["candidates"],
        "quantity": quantity,
        "unit": unit,
        "amount": extract_amount(normalized_text),
        "payment_method": extract_payment_method(normalized_text)
    }
