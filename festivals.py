"""Offline multi-faith South Indian festival calendar, themes, and inline SVGs.

All 6 visual themes are implemented completely offline using pure CSS and
inline SVG artwork:
- Sankranti / Pongal (kites, muggu/rangoli, sugarcane, boiling pongal pot)
- Ugadi (mango leaf toranam, neem flowers, raw mangoes)
- Vinayaka Chavithi (modaks, marigold flowers, leaf decorations)
- Onam (pookalam, snake boat / vallam)
- Dasara (marigold garlands, traditional oil lamps)
- Deepavali (diyas, soft non-flashing fireworks)

Includes verified 2026 & 2027 dates for Hindu, Muslim, Christian, Sikh,
Buddhist, Jain, Parsi, and New Year observances celebrated in South India,
with lunar moon-sighting flags and solemn-day guardrails.
"""

from __future__ import annotations

from markupsafe import Markup

FESTIVAL_META = {
    "sankranti": {
        "key": "sankranti",
        "name": "Sankranti / Pongal",
        "religion": "Hindu",
        "en_greeting": "Happy Sankranti & Pongal!",
        "te_greeting": "సంక్రాంతి శుభాకాంక్షలు!",
        "subtitle": "May the harvest bring sweetness and prosperity.",
        "built": True,
        "is_solemn": False,
    },
    "ugadi": {
        "key": "ugadi",
        "name": "Ugadi",
        "religion": "Hindu",
        "en_greeting": "Happy Ugadi!",
        "te_greeting": "ఉగాది శుభాకాంక్షలు!",
        "subtitle": "Wishing you joy, health, and sweet new beginnings.",
        "built": True,
        "is_solemn": False,
    },
    "vinayaka": {
        "key": "vinayaka",
        "name": "Vinayaka Chavithi",
        "religion": "Hindu",
        "en_greeting": "Happy Vinayaka Chavithi!",
        "te_greeting": "వినాయక చవితి శుభాకాంక్షలు!",
        "subtitle": "Wishing you wisdom and auspicious beginnings.",
        "built": True,
        "is_solemn": False,
    },
    "onam": {
        "key": "onam",
        "name": "Onam",
        "religion": "Hindu",
        "en_greeting": "Happy Onam!",
        "te_greeting": "ఓనం శుభాకాంక్షలు!",
        "subtitle": "Celebrating harmony, harvest, and abundance.",
        "built": True,
        "is_solemn": False,
    },
    "dasara": {
        "key": "dasara",
        "name": "Dasara",
        "religion": "Hindu",
        "en_greeting": "Happy Dasara!",
        "te_greeting": "దసరా శుభాకాంక్షలు!",
        "subtitle": "Wishing you victory, light, and happiness.",
        "built": True,
        "is_solemn": False,
    },
    "deepavali": {
        "key": "deepavali",
        "name": "Deepavali",
        "religion": "Hindu",
        "en_greeting": "Happy Deepavali!",
        "te_greeting": "దీపావళి శుభాకాంక్షలు!",
        "subtitle": "May every lamp brighten your home and days.",
        "built": True,
        "is_solemn": False,
    },
    "eid_fitr": {
        "key": "eid_fitr",
        "name": "Eid al-Fitr",
        "religion": "Muslim",
        "en_greeting": "Eid Mubarak!",
        "te_greeting": "ఈద్ ముబారక్!",
        "subtitle": "Warm wishes of peace, joy, and togetherness.",
        "built": True,
        "is_solemn": False,
    },
    "christmas": {
        "key": "christmas",
        "name": "Christmas",
        "religion": "Christian",
        "en_greeting": "Merry Christmas!",
        "te_greeting": "క్రిస్మస్ శుభాకాంక్షలు!",
        "subtitle": "Wishing you warmth, joy, and festive cheer.",
        "built": True,
        "is_solemn": False,
    },
    "new_year": {
        "key": "new_year",
        "name": "New Year's Day",
        "religion": "New Year",
        "en_greeting": "Happy New Year!",
        "te_greeting": "నూతన సంవత్సర శుభాకాంక్షలు!",
        "subtitle": "Cheers to fresh bakes, sweet moments, and bright beginnings.",
        "built": True,
        "is_solemn": False,
    },
    "mahavir_jayanti": {
        "key": "mahavir_jayanti",
        "name": "Mahavir Jayanti",
        "religion": "Jain",
        "en_greeting": "Happy Mahavir Jayanti!",
        "te_greeting": "మహావీర్ జయంతి శుభాకాంక్షలు!",
        "subtitle": "Wishing you peace, compassion, and harmony.",
        "built": True,
        "is_solemn": False,
    },
    "easter": {
        "key": "easter",
        "name": "Easter Sunday",
        "religion": "Christian",
        "en_greeting": "Happy Easter!",
        "te_greeting": "ఈస్టర్ శుభాకాంక్షలు!",
        "subtitle": "Wishing you hope, renewal, and sweet celebrations.",
        "built": True,
        "is_solemn": False,
    },
    "vaisakhi": {
        "key": "vaisakhi",
        "name": "Vaisakhi",
        "religion": "Sikh",
        "en_greeting": "Happy Vaisakhi!",
        "te_greeting": "వైశాఖి శుభాకాంక్షలు!",
        "subtitle": "Celebrating harvest, joy, and shared sweetness.",
        "built": True,
        "is_solemn": False,
    },
    "buddha_purnima": {
        "key": "buddha_purnima",
        "name": "Buddha Purnima",
        "religion": "Buddhist",
        "en_greeting": "Happy Buddha Purnima!",
        "te_greeting": "బుద్ధ పూర్ణిమ శుభాకాంక్షలు!",
        "subtitle": "Wishing you serenity, kindness, and light.",
        "built": True,
        "is_solemn": False,
    },
    "eid_adha": {
        "key": "eid_adha",
        "name": "Eid al-Adha",
        "religion": "Muslim",
        "en_greeting": "Eid Mubarak!",
        "te_greeting": "ఈద్ ఉల్-అధా శుభాకాంక్షలు!",
        "subtitle": "Warm wishes of generosity, peace, and togetherness.",
        "built": True,
        "is_solemn": False,
    },
    "navroz": {
        "key": "navroz",
        "name": "Navroz (Parsi New Year)",
        "religion": "Parsi",
        "en_greeting": "Navroz Mubarak!",
        "te_greeting": "నవ్రోజ్ శుభాకాంక్షలు!",
        "subtitle": "Wishing you a joyful and prosperous new year.",
        "built": True,
        "is_solemn": False,
    },
    "milad_nabi": {
        "key": "milad_nabi",
        "name": "Milad un-Nabi",
        "religion": "Muslim",
        "en_greeting": "Eid Milad un-Nabi Mubarak!",
        "te_greeting": "మిలాద్-ఉన్-నబీ శుభాకాంక్షలు!",
        "subtitle": "Warm wishes of peace, kindness, and blessings.",
        "built": True,
        "is_solemn": False,
    },
    "guru_nanak": {
        "key": "guru_nanak",
        "name": "Guru Nanak Jayanti",
        "religion": "Sikh",
        "en_greeting": "Happy Gurpurab!",
        "te_greeting": "గురు నానక్ జయంతి శుభాకాంక్షలు!",
        "subtitle": "Wishing you peace, service, and shared warmth.",
        "built": True,
        "is_solemn": False,
    },
}

# Verified 2026 & 2027 dates (India / IST — Time and Date & Drik Panchang).
# Tuples:
# (theme_key, year, name, religion, start_date, end_date,
#  may_shift_lunar, is_solemn, is_enabled, special_suggestion, special_dietary)
DEFAULT_FESTIVAL_DATES = [
    # --- 2026 ---
    ("new_year", 2026, "New Year's Day", "New Year", "2026-01-01", "2026-01-01", 0, 0, 1, "Celebration Cake", "eggless"),
    ("sankranti", 2026, "Sankranti / Pongal", "Hindu", "2026-01-13", "2026-01-16", 0, 0, 1, "Sweet Pongal Cup", "eggless"),
    ("ugadi", 2026, "Ugadi", "Hindu", "2026-03-18", "2026-03-20", 0, 0, 1, "Jaggery-Coconut Tart", "eggless"),
    ("eid_fitr", 2026, "Eid al-Fitr", "Muslim", "2026-03-21", "2026-03-21", 1, 0, 1, "Date & Walnut Cake", "eggless"),
    ("mahavir_jayanti", 2026, "Mahavir Jayanti", "Jain", "2026-03-31", "2026-03-31", 0, 0, 1, "Dry-Fruit Cookie Box", "eggless"),
    ("good_friday", 2026, "Good Friday", "Christian", "2026-04-03", "2026-04-03", 0, 1, 1, "", "standard"),
    ("easter", 2026, "Easter Sunday", "Christian", "2026-04-05", "2026-04-05", 0, 0, 1, "Easter Sponge Cupcake", "egg"),
    ("vaisakhi", 2026, "Vaisakhi", "Sikh", "2026-04-14", "2026-04-14", 0, 0, 1, "Saffron Almond Loaf", "eggless"),
    ("buddha_purnima", 2026, "Buddha Purnima", "Buddhist", "2026-05-01", "2026-05-01", 0, 0, 1, "Honey Sesame Tea Cake", "eggless"),
    ("eid_adha", 2026, "Eid al-Adha", "Muslim", "2026-05-28", "2026-05-28", 1, 0, 1, "Pistachio Rose Cake", "eggless"),
    ("muharram", 2026, "Muharram / Ashura", "Muslim", "2026-06-26", "2026-06-26", 1, 1, 1, "", "standard"),
    ("navroz", 2026, "Navroz (Parsi New Year)", "Parsi", "2026-08-15", "2026-08-15", 0, 0, 1, "Mawa Cupcake", "egg"),
    ("onam", 2026, "Onam", "Hindu", "2026-08-24", "2026-08-27", 0, 0, 1, "Cardamom Banana Bread", "eggless"),
    ("milad_nabi", 2026, "Milad un-Nabi", "Muslim", "2026-08-26", "2026-08-26", 1, 0, 1, "Sweet Khoya Bun", "eggless"),
    ("vinayaka", 2026, "Vinayaka Chavithi", "Hindu", "2026-09-14", "2026-09-16", 0, 0, 1, "Modak Pastry", "eggless"),
    ("dasara", 2026, "Dasara", "Hindu", "2026-10-18", "2026-10-21", 0, 0, 1, "Saffron Coconut Ladoo Pastry", "eggless"),
    ("deepavali", 2026, "Deepavali", "Hindu", "2026-11-07", "2026-11-09", 0, 0, 1, "Kaju Pistachio Gift Box", "eggless"),
    ("guru_nanak", 2026, "Guru Nanak Jayanti", "Sikh", "2026-11-24", "2026-11-24", 0, 0, 1, "Wheat Jaggery Pinni Pack", "eggless"),
    ("christmas", 2026, "Christmas", "Christian", "2026-12-24", "2026-12-26", 0, 0, 1, "Rich Plum Cake", "egg"),
    # --- 2027 ---
    ("new_year", 2027, "New Year's Day", "New Year", "2027-01-01", "2027-01-01", 0, 0, 1, "Celebration Cake", "eggless"),
    ("sankranti", 2027, "Sankranti / Pongal", "Hindu", "2027-01-14", "2027-01-17", 0, 0, 1, "Sweet Pongal Cup", "eggless"),
    ("eid_fitr", 2027, "Eid al-Fitr", "Muslim", "2027-03-10", "2027-03-10", 1, 0, 1, "Date & Walnut Cake", "eggless"),
    ("good_friday", 2027, "Good Friday", "Christian", "2027-03-26", "2027-03-26", 0, 1, 1, "", "standard"),
    ("easter", 2027, "Easter Sunday", "Christian", "2027-03-28", "2027-03-28", 0, 0, 1, "Easter Sponge Cupcake", "egg"),
    ("ugadi", 2027, "Ugadi", "Hindu", "2027-04-06", "2027-04-08", 0, 0, 1, "Jaggery-Coconut Tart", "eggless"),
    ("vaisakhi", 2027, "Vaisakhi", "Sikh", "2027-04-14", "2027-04-14", 0, 0, 1, "Saffron Almond Loaf", "eggless"),
    ("mahavir_jayanti", 2027, "Mahavir Jayanti", "Jain", "2027-04-19", "2027-04-19", 0, 0, 1, "Dry-Fruit Cookie Box", "eggless"),
    ("eid_adha", 2027, "Eid al-Adha", "Muslim", "2027-05-17", "2027-05-17", 1, 0, 1, "Pistachio Rose Cake", "eggless"),
    ("buddha_purnima", 2027, "Buddha Purnima", "Buddhist", "2027-05-20", "2027-05-20", 0, 0, 1, "Honey Sesame Tea Cake", "eggless"),
    ("muharram", 2027, "Muharram / Ashura", "Muslim", "2027-06-16", "2027-06-16", 1, 1, 1, "", "standard"),
    ("navroz", 2027, "Navroz (Parsi New Year)", "Parsi", "2027-08-15", "2027-08-15", 0, 0, 1, "Mawa Cupcake", "egg"),
    ("milad_nabi", 2027, "Milad un-Nabi", "Muslim", "2027-08-15", "2027-08-15", 1, 0, 1, "Sweet Khoya Bun", "eggless"),
    ("vinayaka", 2027, "Vinayaka Chavithi", "Hindu", "2027-09-04", "2027-09-06", 0, 0, 1, "Modak Pastry", "eggless"),
    ("onam", 2027, "Onam", "Hindu", "2027-09-10", "2027-09-13", 0, 0, 1, "Cardamom Banana Bread", "eggless"),
    ("dasara", 2027, "Dasara", "Hindu", "2027-10-07", "2027-10-10", 0, 0, 1, "Saffron Coconut Ladoo Pastry", "eggless"),
    ("deepavali", 2027, "Deepavali", "Hindu", "2027-10-28", "2027-10-30", 0, 0, 1, "Kaju Pistachio Gift Box", "eggless"),
    ("guru_nanak", 2027, "Guru Nanak Jayanti", "Sikh", "2027-11-14", "2027-11-14", 0, 0, 1, "Wheat Jaggery Pinni Pack", "eggless"),
    ("christmas", 2027, "Christmas", "Christian", "2027-12-24", "2027-12-26", 0, 0, 1, "Rich Plum Cake", "egg"),
]


# =========================================================
# 1. SANKRANTI / PONGAL SVGs
# =========================================================
def _sankranti_muggu_svg() -> Markup:
    return Markup(
        '<svg class="fest-art fest-muggu" viewBox="0 0 96 96" aria-hidden="true">'
        '<circle cx="48" cy="48" r="42" fill="#7c2d12" stroke="#f59e0b" stroke-width="2.5"/>'
        '<circle cx="48" cy="48" r="35" fill="none" stroke="#fff7ed" stroke-width="1.5" stroke-dasharray="3 3"/>'
        '<g fill="#fff7ed" stroke="#ea580c" stroke-width="1.4">'
        '<path d="M48 12 C56 26, 56 34, 48 42 C40 34, 40 26, 48 12 Z"/>'
        '<path d="M48 84 C56 70, 56 62, 48 54 C40 62, 40 70, 48 84 Z"/>'
        '<path d="M12 48 C26 40, 34 40, 42 48 C34 56, 26 56, 12 48 Z"/>'
        '<path d="M84 48 C70 40, 62 40, 54 48 C62 56, 70 56, 84 48 Z"/>'
        '</g>'
        '<g fill="#fbbf24" stroke="#fff7ed" stroke-width="1.2" transform="rotate(45 48 48)">'
        '<path d="M48 15 C55 27, 55 34, 48 42 C41 34, 41 27, 48 15 Z"/>'
        '<path d="M48 81 C55 69, 55 62, 48 54 C41 62, 41 69, 48 81 Z"/>'
        '<path d="M15 48 C27 41, 34 41, 42 48 C34 55, 27 55, 15 48 Z"/>'
        '<path d="M81 48 C69 41, 62 41, 54 48 C62 55, 69 55, 81 48 Z"/>'
        '</g>'
        '<g fill="#fff7ed">'
        '<circle cx="48" cy="8" r="2.2"/><circle cx="48" cy="88" r="2.2"/>'
        '<circle cx="8" cy="48" r="2.2"/><circle cx="88" cy="48" r="2.2"/>'
        '<circle cx="20" cy="20" r="2"/><circle cx="76" cy="20" r="2"/>'
        '<circle cx="20" cy="76" r="2"/><circle cx="76" cy="76" r="2"/>'
        '</g>'
        '<circle cx="48" cy="48" r="10" fill="#dc2626" stroke="#fef08a" stroke-width="2"/>'
        '<circle cx="48" cy="48" r="4" fill="#fde047"/>'
        '</svg>'
    )


def _sankranti_sugarcane_svg() -> Markup:
    return Markup(
        '<svg class="fest-art fest-cane" viewBox="0 0 88 96" aria-hidden="true">'
        '<path d="M24 22 C8 10, 4 22, 18 32" fill="#15803d"/>'
        '<path d="M26 20 C36 4, 48 8, 34 26" fill="#16a34a"/>'
        '<path d="M64 22 C80 10, 84 22, 70 32" fill="#15803d"/>'
        '<path d="M62 20 C52 4, 40 8, 54 26" fill="#16a34a"/>'
        '<g transform="rotate(-12 36 56)">'
        '<rect x="28" y="18" width="11" height="72" rx="4" fill="#65a30d" stroke="#365314" stroke-width="1.4"/>'
        '<line x1="28" y1="34" x2="39" y2="34" stroke="#ecfccb" stroke-width="2"/>'
        '<line x1="28" y1="52" x2="39" y2="52" stroke="#ecfccb" stroke-width="2"/>'
        '<line x1="28" y1="70" x2="39" y2="70" stroke="#ecfccb" stroke-width="2"/>'
        '</g>'
        '<g transform="rotate(12 52 56)">'
        '<rect x="49" y="18" width="11" height="72" rx="4" fill="#4d7c0f" stroke="#365314" stroke-width="1.4"/>'
        '<line x1="49" y1="36" x2="60" y2="36" stroke="#ecfccb" stroke-width="2"/>'
        '<line x1="49" y1="54" x2="60" y2="54" stroke="#ecfccb" stroke-width="2"/>'
        '<line x1="49" y1="72" x2="60" y2="72" stroke="#ecfccb" stroke-width="2"/>'
        '</g>'
        '<ellipse cx="44" cy="58" rx="14" ry="4" fill="#f59e0b" stroke="#92400e" stroke-width="1.2"/>'
        '</svg>'
    )


def _sankranti_pot_svg() -> Markup:
    return Markup(
        '<svg class="fest-art fest-pot" viewBox="0 0 96 96" aria-hidden="true">'
        # Darker warm steam wisps so they read crisply on cream banners
        '<g class="fest-steam" fill="none" stroke="#c2410c" stroke-width="2.2" stroke-linecap="round" opacity="0.65">'
        '<path d="M38 24 C34 16, 42 12, 38 6"/>'
        '<path d="M48 22 C44 14, 52 9, 48 3"/>'
        '<path d="M58 24 C54 16, 62 12, 58 6"/>'
        '</g>'
        '<path d="M24 85 L72 80" stroke="#78350f" stroke-width="6" stroke-linecap="round"/>'
        '<path d="M26 80 L70 86" stroke="#92400e" stroke-width="5.5" stroke-linecap="round"/>'
        '<path d="M38 80 Q44 68 48 76 Q54 66 58 80 Z" fill="#f97316"/>'
        '<path d="M43 80 Q48 72 53 80 Z" fill="#fde047"/>'
        '<ellipse cx="48" cy="59" rx="25" ry="20" fill="#b45309" stroke="#7c2d12" stroke-width="2"/>'
        '<path d="M24 57 Q48 64 72 57" fill="none" stroke="#fff7ed" stroke-width="2.2"/>'
        '<path d="M25 63 Q48 70 71 63" fill="none" stroke="#fde047" stroke-width="1.8"/>'
        '<circle cx="48" cy="60" r="2.8" fill="#dc2626"/>'
        '<rect x="31" y="34" width="34" height="10" rx="3" fill="#c2410c" stroke="#7c2d12" stroke-width="1.8"/>'
        '<ellipse cx="48" cy="34" rx="20" ry="5" fill="#9a3412" stroke="#7c2d12" stroke-width="1.6"/>'
        '<path d="M29 34 Q36 23 48 25 Q60 23 67 34 Q63 40 59 38 Q56 46 52 38 Q48 44 43 38 Q37 46 34 38 Q30 40 29 34 Z" '
        'fill="#fffbeb" stroke="#f59e0b" stroke-width="1.4"/>'
        '</svg>'
    )


def _sankranti_kite_svg(color_a: str = "#ea580c", color_b: str = "#0d9488", css_class: str = "fest-art fest-kite") -> Markup:
    return Markup(
        f'<svg class="{css_class}" viewBox="0 0 64 88" aria-hidden="true">'
        f'<path d="M32 6 L56 30 L32 54 L8 30 Z" fill="{color_a}" stroke="#7c2d12" stroke-width="1.6"/>'
        f'<path d="M32 6 L56 30 L32 30 Z" fill="{color_b}"/>'
        '<path d="M32 54 L8 30 L32 30 Z" fill="#facc15" opacity="0.9"/>'
        '<line x1="32" y1="6" x2="32" y2="54" stroke="#fff7ed" stroke-width="1.3"/>'
        '<path d="M10 30 Q32 22 54 30" fill="none" stroke="#fff7ed" stroke-width="1.3"/>'
        f'<polygon points="32,54 25,63 39,63" fill="{color_b}" stroke="#7c2d12" stroke-width="1.2"/>'
        '<path d="M32 63 C22 70, 42 74, 30 84" fill="none" stroke="#9a3412" stroke-width="1.8" stroke-linecap="round"/>'
        '<circle cx="30" cy="84" r="2.2" fill="#f59e0b"/>'
        '</svg>'
    )


# =========================================================
# 2. UGADI SVGs (mango leaf toranam, neem flowers, raw mangoes)
# =========================================================
def _ugadi_toranam_svg() -> Markup:
    return Markup(
        '<svg class="fest-art fest-sway" viewBox="0 0 96 72" aria-hidden="true">'
        '<path d="M4 12 Q48 22 92 12" fill="none" stroke="#92400e" stroke-width="3" stroke-linecap="round"/>'
        '<g fill="#15803d" stroke="#14532d" stroke-width="1.2">'
        '<path d="M18 14 C10 32, 12 46, 18 56 C24 46, 26 32, 18 14 Z"/>'
        '<path d="M38 16 C30 34, 32 48, 38 60 C44 48, 46 34, 38 16 Z"/>'
        '<path d="M58 16 C50 34, 52 48, 58 60 C64 48, 66 34, 58 16 Z"/>'
        '<path d="M78 14 C70 32, 72 46, 78 56 C84 46, 86 32, 78 14 Z"/>'
        '</g>'
        '<g fill="#f59e0b" stroke="#b45309" stroke-width="0.9">'
        '<circle cx="28" cy="18" r="5"/><circle cx="48" cy="20" r="5.5"/><circle cx="68" cy="18" r="5"/>'
        '</g>'
        '</svg>'
    )


def _ugadi_mango_svg() -> Markup:
    return Markup(
        '<svg class="fest-art" viewBox="0 0 88 92" aria-hidden="true">'
        '<path d="M44 14 Q48 4 58 8" fill="none" stroke="#78350f" stroke-width="3" stroke-linecap="round"/>'
        '<path d="M46 14 C64 4, 72 16, 54 24 Z" fill="#16a34a" stroke="#14532d" stroke-width="1.2"/>'
        '<path d="M44 18 C22 18, 12 44, 24 68 C32 82, 54 84, 62 66 C70 46, 62 20, 44 18 Z" '
        'fill="#65a30d" stroke="#365314" stroke-width="2"/>'
        '<path d="M36 28 C28 38, 28 52, 34 62" fill="none" stroke="#d9f99d" stroke-width="2.5" stroke-linecap="round" opacity="0.8"/>'
        # Small white-gold neem flower sprigs
        '<g transform="translate(64,56)">'
        '<circle cx="0" cy="0" r="3" fill="#fef08a"/><circle cx="6" cy="4" r="3" fill="#fff"/>'
        '<circle cx="-5" cy="7" r="2.8" fill="#fef08a"/><circle cx="2" cy="11" r="2.8" fill="#fff"/>'
        '</g>'
        '</svg>'
    )


def _ugadi_neem_svg() -> Markup:
    return Markup(
        '<svg class="fest-art fest-muggu" viewBox="0 0 92 92" aria-hidden="true">'
        '<path d="M46 80 Q46 42 46 14" fill="none" stroke="#15803d" stroke-width="3"/>'
        '<g fill="#22c55e" stroke="#14532d" stroke-width="1.1">'
        '<path d="M46 62 C30 56, 22 48, 26 42 C36 44, 42 52, 46 62 Z"/>'
        '<path d="M46 62 C62 56, 70 48, 66 42 C56 44, 50 52, 46 62 Z"/>'
        '<path d="M46 44 C30 38, 24 28, 28 22 C38 26, 42 34, 46 44 Z"/>'
        '<path d="M46 44 C62 38, 68 28, 64 22 C54 26, 50 34, 46 44 Z"/>'
        '</g>'
        '<g fill="#fef9c3" stroke="#ca8a04" stroke-width="0.9">'
        '<circle cx="46" cy="14" r="4.5"/><circle cx="38" cy="22" r="4"/><circle cx="54" cy="22" r="4"/>'
        '<circle cx="46" cy="28" r="4"/><circle cx="40" cy="36" r="3.6"/><circle cx="52" cy="36" r="3.6"/>'
        '</g>'
        '</svg>'
    )


# =========================================================
# 3. VINAYAKA CHAVITHI SVGs (modaks, flowers, leaf decor)
# =========================================================
def _vinayaka_modak_svg() -> Markup:
    return Markup(
        '<svg class="fest-art fest-sway" viewBox="0 0 92 92" aria-hidden="true">'
        '<ellipse cx="46" cy="74" rx="34" ry="9" fill="#15803d" stroke="#14532d" stroke-width="1.6"/>'
        '<path d="M46 16 C36 30, 22 46, 24 64 C26 74, 66 74, 68 64 C70 46, 56 30, 46 16 Z" '
        'fill="#fffbeb" stroke="#d97706" stroke-width="2"/>'
        '<g fill="none" stroke="#f59e0b" stroke-width="1.5" stroke-linecap="round">'
        '<path d="M46 18 Q36 42 34 68"/><path d="M46 18 Q46 44 46 70"/><path d="M46 18 Q56 42 58 68"/>'
        '</g>'
        '<circle cx="46" cy="16" r="3" fill="#dc2626"/>'
        '</svg>'
    )


def _vinayaka_hibiscus_svg() -> Markup:
    return Markup(
        '<svg class="fest-art fest-muggu" viewBox="0 0 92 92" aria-hidden="true">'
        '<g fill="#dc2626" stroke="#7f1d1d" stroke-width="1.2">'
        '<circle cx="46" cy="26" r="14"/><circle cx="65" cy="40" r="14"/>'
        '<circle cx="58" cy="62" r="14"/><circle cx="34" cy="62" r="14"/>'
        '<circle cx="27" cy="40" r="14"/>'
        '</g>'
        '<circle cx="46" cy="46" r="10" fill="#991b1b"/>'
        '<line x1="46" y1="46" x2="46" y2="20" stroke="#fde047" stroke-width="2.2"/>'
        '<circle cx="46" cy="20" r="3.2" fill="#facc15"/>'
        '<circle cx="41" cy="26" r="2" fill="#fde047"/><circle cx="51" cy="26" r="2" fill="#fde047"/>'
        '</svg>'
    )


def _vinayaka_leaves_svg() -> Markup:
    return Markup(
        '<svg class="fest-art" viewBox="0 0 92 92" aria-hidden="true">'
        '<path d="M46 84 C16 68, 12 34, 46 10 C80 34, 76 68, 46 84 Z" fill="#16a34a" stroke="#14532d" stroke-width="2"/>'
        '<path d="M46 80 L46 16" stroke="#dcfce7" stroke-width="2"/>'
        '<g stroke="#dcfce7" stroke-width="1.4" opacity="0.8">'
        '<line x1="46" y1="62" x2="28" y2="48"/><line x1="46" y1="62" x2="64" y2="48"/>'
        '<line x1="46" y1="44" x2="30" y2="32"/><line x1="46" y1="44" x2="62" y2="32"/>'
        '</g>'
        '<circle cx="46" cy="52" r="7" fill="#f59e0b" stroke="#78350f" stroke-width="1.2"/>'
        '</svg>'
    )


# =========================================================
# 4. ONAM SVGs (pookalam & snake boat)
# =========================================================
def _onam_pookalam_svg() -> Markup:
    return Markup(
        '<svg class="fest-art fest-muggu" viewBox="0 0 96 96" aria-hidden="true">'
        '<circle cx="48" cy="48" r="42" fill="#15803d"/>'
        '<circle cx="48" cy="48" r="36" fill="#f59e0b"/>'
        '<circle cx="48" cy="48" r="29" fill="#fff7ed"/>'
        '<g fill="#ea580c">'
        '<circle cx="48" cy="23" r="6"/><circle cx="66" cy="30" r="6"/><circle cx="73" cy="48" r="6"/>'
        '<circle cx="66" cy="66" r="6"/><circle cx="48" cy="73" r="6"/><circle cx="30" cy="66" r="6"/>'
        '<circle cx="23" cy="48" r="6"/><circle cx="30" cy="30" r="6"/>'
        '</g>'
        '<circle cx="48" cy="48" r="19" fill="#9d174d"/>'
        '<circle cx="48" cy="48" r="12" fill="#facc15"/>'
        '<circle cx="48" cy="48" r="5" fill="#fffbeb"/>'
        '</svg>'
    )


def _onam_boat_svg() -> Markup:
    return Markup(
        '<svg class="fest-art fest-sway" viewBox="0 0 112 72" aria-hidden="true">'
        # Water ripple
        '<path d="M8 58 Q28 52 48 58 T88 58 T106 58" fill="none" stroke="#0284c7" stroke-width="2.5" stroke-linecap="round"/>'
        # Snake boat hull
        '<path d="M10 46 Q46 58 88 46 Q100 32 104 12 Q94 34 80 40 Q46 48 16 40 Z" '
        'fill="#78350f" stroke="#451a03" stroke-width="1.6"/>'
        # Gold trim & tiny ceremonial umbrella
        '<path d="M16 42 Q46 50 82 42" fill="none" stroke="#facc15" stroke-width="2"/>'
        '<line x1="56" y1="40" x2="56" y2="20" stroke="#92400e" stroke-width="2"/>'
        '<path d="M40 24 Q56 12 72 24 Z" fill="#dc2626" stroke="#facc15" stroke-width="1.5"/>'
        # Rowers silhouettes
        '<g fill="#fef3c7" stroke="#78350f" stroke-width="1">'
        '<circle cx="28" cy="36" r="3"/><circle cx="38" cy="37" r="3"/><circle cx="70" cy="36" r="3"/>'
        '</g>'
        '</svg>'
    )


# =========================================================
# 5. DASARA SVGs (marigold garlands & oil lamps)
# =========================================================
def _dasara_garland_svg() -> Markup:
    return Markup(
        '<svg class="fest-art fest-sway" viewBox="0 0 96 76" aria-hidden="true">'
        '<path d="M6 12 Q48 64 90 12" fill="none" stroke="#78350f" stroke-width="1.6"/>'
        '<g stroke="#9a3412" stroke-width="1">'
        '<circle cx="14" cy="20" r="6" fill="#f97316"/>'
        '<circle cx="24" cy="30" r="6" fill="#facc15"/>'
        '<circle cx="36" cy="37" r="6" fill="#f97316"/>'
        '<circle cx="48" cy="40" r="6.5" fill="#facc15"/>'
        '<circle cx="60" cy="37" r="6" fill="#f97316"/>'
        '<circle cx="72" cy="30" r="6" fill="#facc15"/>'
        '<circle cx="82" cy="20" r="6" fill="#f97316"/>'
        '</g>'
        '<path d="M48 47 L42 64 L54 64 Z" fill="#dc2626"/>'
        '</svg>'
    )


def _diya_svg(css_class: str = "fest-art") -> Markup:
    return Markup(
        f'<svg class="{css_class}" viewBox="0 0 88 88" aria-hidden="true">'
        '<ellipse cx="44" cy="28" rx="13" ry="18" fill="#fef08a" opacity="0.55"/>'
        '<path d="M44 16 Q54 32 44 44 Q34 32 44 16 Z" fill="#f97316"/>'
        '<path d="M44 24 Q49 34 44 41 Q39 34 44 24 Z" fill="#fef08a"/>'
        '<path d="M16 48 Q44 42 72 48 Q68 72 44 74 Q20 72 16 48 Z" '
        'fill="#b45309" stroke="#78350f" stroke-width="2"/>'
        '<path d="M18 48 Q44 55 70 48" fill="none" stroke="#facc15" stroke-width="2.2"/>'
        '<circle cx="32" cy="60" r="2.2" fill="#fde047"/>'
        '<circle cx="44" cy="62" r="2.4" fill="#fde047"/>'
        '<circle cx="56" cy="60" r="2.2" fill="#fde047"/>'
        '</svg>'
    )


# =========================================================
# 6. DEEPAVALI SVGs (diyas & soft non-flashing fireworks)
# =========================================================
def _deepavali_firework_svg(css_class: str = "fest-art fest-bloom") -> Markup:
    return Markup(
        f'<svg class="{css_class}" viewBox="0 0 88 88" aria-hidden="true">'
        '<g stroke-linecap="round" stroke-width="2.4">'
        '<line x1="44" y1="44" x2="44" y2="12" stroke="#facc15"/>'
        '<line x1="44" y1="44" x2="44" y2="76" stroke="#facc15"/>'
        '<line x1="44" y1="44" x2="12" y2="44" stroke="#f97316"/>'
        '<line x1="44" y1="44" x2="76" y2="44" stroke="#f97316"/>'
        '<line x1="44" y1="44" x2="22" y2="22" stroke="#fb7185"/>'
        '<line x1="44" y1="44" x2="66" y2="22" stroke="#fb7185"/>'
        '<line x1="44" y1="44" x2="22" y2="66" stroke="#38bdf8"/>'
        '<line x1="44" y1="44" x2="66" y2="66" stroke="#38bdf8"/>'
        '</g>'
        '<g fill="#fef08a">'
        '<circle cx="44" cy="9" r="3"/><circle cx="44" cy="79" r="3"/>'
        '<circle cx="9" cy="44" r="3"/><circle cx="79" cy="44" r="3"/>'
        '<circle cx="19" cy="19" r="2.6"/><circle cx="69" cy="19" r="2.6"/>'
        '<circle cx="19" cy="69" r="2.6"/><circle cx="69" cy="69" r="2.6"/>'
        '</g>'
        '<circle cx="44" cy="44" r="5.5" fill="#fff"/>'
        '</svg>'
    )


# =========================================================
# 7. EID & CHRISTMAS SVGs (for the 3-festival specials pilot)
# =========================================================
def _eid_crescent_svg() -> Markup:
    return Markup(
        '<svg class="fest-art fest-sway" viewBox="0 0 88 88" aria-hidden="true">'
        '<path d="M52 14 A30 30 0 1 0 74 58 A23 23 0 1 1 52 14 Z" fill="#facc15" stroke="#ca8a04" stroke-width="1.6"/>'
        '<polygon points="62,24 64.5,30.5 71.5,31 66,35.5 67.8,42 62,38.2 56.2,42 58,35.5 52.5,31 59.5,30.5" fill="#fef08a" stroke="#ca8a04" stroke-width="1"/>'
        '</svg>'
    )


def _christmas_tree_svg() -> Markup:
    return Markup(
        '<svg class="fest-art fest-muggu" viewBox="0 0 88 92" aria-hidden="true">'
        '<polygon points="44,8 46.5,14 53,14.5 48,18.5 49.5,25 44,21.5 38.5,25 40,18.5 35,14.5 41.5,14" fill="#facc15"/>'
        '<polygon points="44,22 22,50 66,50" fill="#15803d"/>'
        '<polygon points="44,36 16,70 72,70" fill="#166534"/>'
        '<rect x="38" y="70" width="12" height="14" rx="2" fill="#78350f"/>'
        '<g><circle cx="38" cy="44" r="3" fill="#dc2626"/><circle cx="52" cy="54" r="3" fill="#facc15"/><circle cx="32" cy="60" r="3" fill="#38bdf8"/></g>'
        '</svg>'
    )


# =========================================================
# 8. NEW YEAR & REMAINING MULTI-FAITH CELEBRATION SVGs
# =========================================================
def _new_year_star_svg(css_class: str = "fest-art fest-bloom") -> Markup:
    return Markup(
        f'<svg class="{css_class}" viewBox="0 0 88 88" aria-hidden="true">'
        '<g stroke="#facc15" stroke-width="2.4" stroke-linecap="round">'
        '<line x1="44" y1="8" x2="44" y2="20"/><line x1="44" y1="68" x2="44" y2="80"/>'
        '<line x1="8" y1="44" x2="20" y2="44"/><line x1="68" y1="44" x2="80" y2="44"/>'
        '<line x1="18" y1="18" x2="27" y2="27"/><line x1="61" y1="61" x2="70" y2="70"/>'
        '<line x1="70" y1="18" x2="61" y2="27"/><line x1="27" y1="61" x2="18" y2="70"/>'
        '</g>'
        '<polygon points="44,18 50,34 67,35 53,46 58,63 44,53 30,63 35,46 21,35 38,34" '
        'fill="#fde047" stroke="#ca8a04" stroke-width="1.6"/>'
        '<circle cx="44" cy="44" r="6" fill="#fffbeb"/>'
        '</svg>'
    )


def _new_year_confetti_svg(css_class: str = "fest-art fest-sway") -> Markup:
    return Markup(
        f'<svg class="{css_class}" viewBox="0 0 88 88" aria-hidden="true">'
        '<path d="M18 72 L40 24 L64 48 Z" fill="#f59e0b" stroke="#92400e" stroke-width="1.8" stroke-linejoin="round"/>'
        '<path d="M27 52 L53 40" stroke="#fef08a" stroke-width="2.2"/>'
        '<path d="M46 24 Q58 14 70 20" fill="none" stroke="#38bdf8" stroke-width="2.8" stroke-linecap="round"/>'
        '<path d="M56 32 Q68 28 74 38" fill="none" stroke="#fb7185" stroke-width="2.6" stroke-linecap="round"/>'
        '<circle cx="66" cy="14" r="3.6" fill="#facc15"/>'
        '<circle cx="42" cy="12" r="3" fill="#a78bfa"/>'
        '<rect x="68" y="46" width="7" height="7" rx="1.5" fill="#4ade80" transform="rotate(20 71 49)"/>'
        '</svg>'
    )


def _lotus_svg(petal_color: str = "#f472b6", center_color: str = "#facc15", css_class: str = "fest-art fest-muggu") -> Markup:
    return Markup(
        f'<svg class="{css_class}" viewBox="0 0 92 92" aria-hidden="true">'
        '<ellipse cx="46" cy="68" rx="30" ry="7" fill="#15803d" opacity="0.8"/>'
        f'<path d="M46 20 C56 34, 56 50, 46 64 C36 50, 36 34, 46 20 Z" fill="{petal_color}" stroke="#fff" stroke-width="1.4"/>'
        f'<path d="M46 64 C28 56, 20 44, 24 30 C36 36, 42 48, 46 64 Z" fill="{petal_color}" stroke="#fff" stroke-width="1.4" opacity="0.92"/>'
        f'<path d="M46 64 C64 56, 72 44, 68 30 C56 36, 50 48, 46 64 Z" fill="{petal_color}" stroke="#fff" stroke-width="1.4" opacity="0.92"/>'
        f'<path d="M46 64 C22 64, 12 56, 14 46 C26 46, 36 54, 46 64 Z" fill="{petal_color}" stroke="#fff" stroke-width="1.2" opacity="0.8"/>'
        f'<path d="M46 64 C70 64, 80 56, 78 46 C66 46, 56 54, 46 64 Z" fill="{petal_color}" stroke="#fff" stroke-width="1.2" opacity="0.8"/>'
        f'<circle cx="46" cy="54" r="6" fill="{center_color}"/>'
        '</svg>'
    )


def _easter_egg_svg(css_class: str = "fest-art fest-sway") -> Markup:
    return Markup(
        f'<svg class="{css_class}" viewBox="0 0 88 92" aria-hidden="true">'
        '<path d="M44 12 C24 12, 16 40, 18 58 C20 76, 32 82, 44 82 C56 82, 68 76, 70 58 C72 40, 64 12, 44 12 Z" '
        'fill="#fef3c7" stroke="#d97706" stroke-width="2"/>'
        '<path d="M20 44 Q32 34 44 44 T68 44" fill="none" stroke="#ec4899" stroke-width="3.2"/>'
        '<path d="M22 58 Q33 50 44 58 T66 58" fill="none" stroke="#38bdf8" stroke-width="3.2"/>'
        '<circle cx="34" cy="28" r="3" fill="#a855f7"/><circle cx="54" cy="28" r="3" fill="#22c55e"/>'
        '<circle cx="44" cy="69" r="3.5" fill="#f59e0b"/>'
        '</svg>'
    )


def _wheat_sheaf_svg(css_class: str = "fest-art fest-sway") -> Markup:
    return Markup(
        f'<svg class="{css_class}" viewBox="0 0 88 92" aria-hidden="true">'
        '<path d="M44 82 Q42 48 44 14" fill="none" stroke="#b45309" stroke-width="3" stroke-linecap="round"/>'
        '<g fill="#facc15" stroke="#a16207" stroke-width="1.2">'
        '<ellipse cx="36" cy="28" rx="6" ry="10" transform="rotate(-28 36 28)"/>'
        '<ellipse cx="52" cy="28" rx="6" ry="10" transform="rotate(28 52 28)"/>'
        '<ellipse cx="34" cy="44" rx="6" ry="10" transform="rotate(-32 34 44)"/>'
        '<ellipse cx="54" cy="44" rx="6" ry="10" transform="rotate(32 54 44)"/>'
        '<ellipse cx="44" cy="16" rx="5.5" ry="9"/>'
        '</g>'
        '<path d="M28 60 L60 60" stroke="#dc2626" stroke-width="3.5" stroke-linecap="round"/>'
        '</svg>'
    )


def _lantern_svg(body_color: str = "#f59e0b", css_class: str = "fest-art fest-sway") -> Markup:
    return Markup(
        f'<svg class="{css_class}" viewBox="0 0 88 96" aria-hidden="true">'
        '<line x1="44" y1="6" x2="44" y2="20" stroke="#ca8a04" stroke-width="2.5"/>'
        '<path d="M30 22 Q44 10 58 22 Z" fill="#92400e"/>'
        f'<rect x="26" y="24" width="36" height="44" rx="10" fill="{body_color}" stroke="#78350f" stroke-width="2"/>'
        '<ellipse cx="44" cy="46" rx="9" ry="14" fill="#fef9c3" opacity="0.9"/>'
        '<path d="M32 68 L56 68 L50 78 L38 78 Z" fill="#92400e"/>'
        '<line x1="44" y1="78" x2="44" y2="88" stroke="#facc15" stroke-width="2.5" stroke-linecap="round"/>'
        '</svg>'
    )


def get_theme_artwork(theme_key: str) -> dict:
    if theme_key == "sankranti":
        return {
            "left_primary": _sankranti_sugarcane_svg(),
            "left_secondary": _sankranti_muggu_svg(),
            "right_primary": _sankranti_pot_svg(),
            "right_kite": _sankranti_kite_svg("#ea580c", "#0d9488"),
            "celebrate_1": _sankranti_kite_svg("#f59e0b", "#db2777", "fest-pop-item p1"),
            "celebrate_2": _sankranti_muggu_svg(),
            "celebrate_3": _sankranti_kite_svg("#0d9488", "#ea580c", "fest-pop-item p3"),
        }
    if theme_key == "ugadi":
        return {
            "left_primary": _ugadi_toranam_svg(),
            "left_secondary": _ugadi_mango_svg(),
            "right_primary": _ugadi_neem_svg(),
            "right_kite": _ugadi_toranam_svg(),
            "celebrate_1": _ugadi_mango_svg(),
            "celebrate_2": _ugadi_neem_svg(),
            "celebrate_3": _ugadi_mango_svg(),
        }
    if theme_key == "vinayaka":
        return {
            "left_primary": _vinayaka_modak_svg(),
            "left_secondary": _vinayaka_hibiscus_svg(),
            "right_primary": _vinayaka_leaves_svg(),
            "right_kite": _vinayaka_modak_svg(),
            "celebrate_1": _vinayaka_modak_svg(),
            "celebrate_2": _vinayaka_hibiscus_svg(),
            "celebrate_3": _vinayaka_modak_svg(),
        }
    if theme_key == "onam":
        return {
            "left_primary": _onam_pookalam_svg(),
            "left_secondary": _diya_svg(),
            "right_primary": _onam_boat_svg(),
            "right_kite": _onam_pookalam_svg(),
            "celebrate_1": _onam_pookalam_svg(),
            "celebrate_2": _onam_boat_svg(),
            "celebrate_3": _onam_pookalam_svg(),
        }
    if theme_key == "dasara":
        return {
            "left_primary": _dasara_garland_svg(),
            "left_secondary": _diya_svg(),
            "right_primary": _diya_svg(),
            "right_kite": _dasara_garland_svg(),
            "celebrate_1": _diya_svg("fest-pop-item p1"),
            "celebrate_2": _dasara_garland_svg(),
            "celebrate_3": _diya_svg("fest-pop-item p3"),
        }
    if theme_key == "deepavali":
        return {
            "left_primary": _deepavali_firework_svg(),
            "left_secondary": _diya_svg(),
            "right_primary": _diya_svg(),
            "right_kite": _deepavali_firework_svg(),
            "celebrate_1": _deepavali_firework_svg("fest-pop-item p1"),
            "celebrate_2": _diya_svg(),
            "celebrate_3": _deepavali_firework_svg("fest-pop-item p3"),
        }
    if theme_key == "eid_fitr":
        return {
            "left_primary": _eid_crescent_svg(),
            "left_secondary": _deepavali_firework_svg(),
            "right_primary": _deepavali_firework_svg(),
            "right_kite": _eid_crescent_svg(),
            "celebrate_1": _eid_crescent_svg(),
            "celebrate_2": _deepavali_firework_svg(),
            "celebrate_3": _eid_crescent_svg(),
        }
    if theme_key == "christmas":
        return {
            "left_primary": _christmas_tree_svg(),
            "left_secondary": _deepavali_firework_svg(),
            "right_primary": _deepavali_firework_svg(),
            "right_kite": _christmas_tree_svg(),
            "celebrate_1": _christmas_tree_svg(),
            "celebrate_2": _deepavali_firework_svg(),
            "celebrate_3": _christmas_tree_svg(),
        }
    if theme_key == "new_year":
        return {
            "left_primary": _new_year_confetti_svg(),
            "left_secondary": _new_year_star_svg(),
            "right_primary": _new_year_star_svg(),
            "right_kite": _deepavali_firework_svg(),
            "celebrate_1": _new_year_confetti_svg("fest-pop-item p1"),
            "celebrate_2": _new_year_star_svg("fest-pop-item p2"),
            "celebrate_3": _deepavali_firework_svg("fest-pop-item p3"),
        }
    if theme_key == "mahavir_jayanti":
        return {
            "left_primary": _lotus_svg("#fb923c", "#fef08a"),
            "left_secondary": _diya_svg(),
            "right_primary": _diya_svg(),
            "right_kite": _lotus_svg("#fbbf24", "#fffbeb"),
            "celebrate_1": _lotus_svg("#fb923c", "#fef08a", "fest-pop-item p1"),
            "celebrate_2": _diya_svg("fest-pop-item p2"),
            "celebrate_3": _lotus_svg("#fbbf24", "#fffbeb", "fest-pop-item p3"),
        }
    if theme_key == "easter":
        return {
            "left_primary": _easter_egg_svg(),
            "left_secondary": _lotus_svg("#f9a8d4", "#fde047"),
            "right_primary": _lotus_svg("#a5f3fc", "#fde047"),
            "right_kite": _easter_egg_svg(),
            "celebrate_1": _easter_egg_svg("fest-pop-item p1"),
            "celebrate_2": _lotus_svg("#f9a8d4", "#fde047", "fest-pop-item p2"),
            "celebrate_3": _easter_egg_svg("fest-pop-item p3"),
        }
    if theme_key == "vaisakhi":
        return {
            "left_primary": _wheat_sheaf_svg(),
            "left_secondary": _dasara_garland_svg(),
            "right_primary": _diya_svg(),
            "right_kite": _wheat_sheaf_svg(),
            "celebrate_1": _wheat_sheaf_svg("fest-pop-item p1"),
            "celebrate_2": _diya_svg("fest-pop-item p2"),
            "celebrate_3": _wheat_sheaf_svg("fest-pop-item p3"),
        }
    if theme_key == "buddha_purnima":
        return {
            "left_primary": _lotus_svg("#f9a8d4", "#fde047"),
            "left_secondary": _lantern_svg("#f59e0b"),
            "right_primary": _lantern_svg("#fbbf24"),
            "right_kite": _lotus_svg("#fbcfe8", "#fef08a"),
            "celebrate_1": _lotus_svg("#f9a8d4", "#fde047", "fest-pop-item p1"),
            "celebrate_2": _lantern_svg("#f59e0b", "fest-pop-item p2"),
            "celebrate_3": _lotus_svg("#fbcfe8", "#fef08a", "fest-pop-item p3"),
        }
    if theme_key == "eid_adha":
        return {
            "left_primary": _eid_crescent_svg(),
            "left_secondary": _lantern_svg("#0d9488"),
            "right_primary": _lantern_svg("#f59e0b"),
            "right_kite": _eid_crescent_svg(),
            "celebrate_1": _eid_crescent_svg(),
            "celebrate_2": _lantern_svg("#f59e0b", "fest-pop-item p2"),
            "celebrate_3": _eid_crescent_svg(),
        }
    if theme_key == "navroz":
        return {
            "left_primary": _lotus_svg("#f59e0b", "#fef9c3"),
            "left_secondary": _new_year_star_svg(),
            "right_primary": _wheat_sheaf_svg(),
            "right_kite": _lotus_svg("#fb7185", "#fde047"),
            "celebrate_1": _lotus_svg("#f59e0b", "#fef9c3", "fest-pop-item p1"),
            "celebrate_2": _new_year_star_svg("fest-pop-item p2"),
            "celebrate_3": _wheat_sheaf_svg("fest-pop-item p3"),
        }
    if theme_key == "milad_nabi":
        return {
            "left_primary": _eid_crescent_svg(),
            "left_secondary": _lantern_svg("#16a34a"),
            "right_primary": _lantern_svg("#15803d"),
            "right_kite": _new_year_star_svg(),
            "celebrate_1": _eid_crescent_svg(),
            "celebrate_2": _lantern_svg("#16a34a", "fest-pop-item p2"),
            "celebrate_3": _new_year_star_svg("fest-pop-item p3"),
        }
    if theme_key == "guru_nanak":
        return {
            "left_primary": _diya_svg(),
            "left_secondary": _wheat_sheaf_svg(),
            "right_primary": _lantern_svg("#f59e0b"),
            "right_kite": _diya_svg(),
            "celebrate_1": _diya_svg("fest-pop-item p1"),
            "celebrate_2": _wheat_sheaf_svg("fest-pop-item p2"),
            "celebrate_3": _lantern_svg("#f59e0b", "fest-pop-item p3"),
        }
    return {}


def is_solemn_day(con, day_iso: str) -> dict | None:
    """Return the solemn festival row if `day_iso` is an active solemn day."""
    row = con.execute(
        """SELECT theme_key, name, religion, start_date, end_date
           FROM festival_dates
           WHERE is_enabled = 1 AND is_solemn = 1
             AND start_date <= ? AND end_date >= ?
           ORDER BY start_date ASC
           LIMIT 1""",
        (day_iso, day_iso),
    ).fetchone()
    return dict(row) if row else None


def resolve_active_theme(con, settings: dict, today_iso: str) -> dict | None:
    """Return active theme metadata dict, or None for normal design."""
    mode = (settings.get("theme_mode") or "auto").strip().lower()
    if mode == "off":
        return None

    animations_on = bool(settings.get("animations_enabled", 1))

    if mode != "auto":
        meta = FESTIVAL_META.get(mode)
        if meta and meta["built"]:
            return {
                **meta,
                "is_preview": True,
                "animations_enabled": animations_on,
                "artwork": get_theme_artwork(mode),
            }
        return None

    # Solemn days ALWAYS override celebrations & animations.
    solemn = is_solemn_day(con, today_iso)
    if solemn:
        return {
            "key": "solemn",
            "name": solemn["name"],
            "en_greeting": f"Observing {solemn['name']}",
            "te_greeting": "",
            "subtitle": "Solemn day — no festive offers or animations are shown.",
            "is_solemn": True,
            "is_preview": False,
            "animations_enabled": False,
            "artwork": {},
        }

    rows = con.execute(
        """SELECT theme_key, name, start_date, end_date, may_shift_lunar
           FROM festival_dates
           WHERE is_enabled = 1 AND is_solemn = 0
             AND start_date <= ? AND end_date >= ?
           ORDER BY start_date ASC""",
        (today_iso, today_iso),
    ).fetchall()
    for row in rows:
        meta = FESTIVAL_META.get(row["theme_key"])
        if meta and meta["built"]:
            return {
                **meta,
                "name": row["name"] or meta["name"],
                "start_date": row["start_date"],
                "end_date": row["end_date"],
                "may_shift_lunar": bool(row["may_shift_lunar"]),
                "is_preview": False,
                "animations_enabled": animations_on,
                "artwork": get_theme_artwork(row["theme_key"]),
            }
    return None
