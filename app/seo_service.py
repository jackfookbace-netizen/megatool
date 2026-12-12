import re
from typing import List, Dict

# Official Thai pronunciation aliases so buyers typing Thai brand names on Shopee find our listings
BRAND_THAI_NAMES: Dict[str, str] = {
    "DONG CHENG": "ดองเช็ง",
    "DONGCHENG": "ดองเช็ง",
    "JASIC": "เจสิค",
    "MAKITA": "มากีต้า",
    "MAKTEC": "มาคเทค",
    "POLO": "โปโล",
    "BOSCH": "บ๊อช",
    "3M": "3 เอ็ม",
    "WD-40": "ดับเบิ้ลยูดี-40",
    "WD40": "ดับเบิ้ลยูดี-40",
    "MILWAUKEE": "มิลวอกี้",
    "HIKOKI": "ไฮโคกิ",
    "HITACHI": "ฮิตาชิ",
    "PUMPKIN": "พัมคิน",
    "TOTAL": "โททอล",
    "ZINSANO": "ซินซาโน่",
    "RYOBI": "เรียวบิ",
    "OKURA": "โอคุระ",
    "ROWEL": "โรเวล",
    "TRANE": "เทรน",
    "EBARA": "เอบาร่า",
    "INGCO": "อิงโก้",
    "DEWALT": "ดีวอลท์",
    "STANLEY": "สแตนเลย์",
    "KARCHER": "คาร์เชอร์",
    "IRWIN": "เออร์วิน",
    "KNIPEX": "คนิเป็กซ์",
    "BAHCO": "บาโก้",
    "FORCE": "ฟอร์ซ",
    "NACHI": "นาชิ",
    "MITSUBISHI": "มิตซูบิชิ",
    "MARATHON": "มาราธอน",
    "NOVO": "โนโว",
    "WERA": "เวร่า",
    "TOKU": "โทกุ",
    "TOYOX": "โตโยกซ์",
    "VITAL": "ไวทอล",
    "V-TECH": "วีเทค",
    "VALU": "วาลู",
    "HERO": "ฮีโร่",
    "HORSE": "ฮอร์ส",
    "BANDEX": "แบนเด็กซ์",
    "PROTAPE": "โปรเทป",
    "SANKO": "ซังโกะ",
}

SEO_KEYWORD_RULES: List[Dict] = [
    {
        "triggers": ["เครื่องเจียร์", "เครื่องเจียร", "หินเจียร์", "หินเจียร", "ลูกหมู", "เจียร์ 4", "เจียร 4", "เจียร์4", "เจียร4", "เจียร์ 5", "เจียร 5", "เจียร์ 7", "เจียร 7"],
        "exclude_if_any": ["ใบเจียร์", "ใบเจียร", "ใบตัด", "ใบขัด", "แกน", "สายอ่อน"],
        "keywords": ["ลูกหมู", "หินเจียร์"],
    },
    {
        "triggers": ["เครื่องฉีดน้ำ", "ปั๊มอัดฉีด"],
        "exclude_if_any": ["สายฉีด", "สายอัดฉีด", "ปืนฉีด", "หัวฉีด", "ข้อต่อ", "กระบอกโฟม"],
        "keywords": ["ปั๊มอัดฉีด", "แรงดันสูง", "ล้างรถ"],
    },
    {
        "triggers": ["เครื่องตัดหญ้า", "ตัดหญ้าสะพาย"],
        "exclude_if_any": ["กรรไกร", "ใบตัดหญ้า", "เอ็นตัดหญ้า", "สายสะพาย"],
        "keywords": ["เครื่องตัดหญ้า", "งานสวน"],
    },
    {
        "triggers": ["สว่านโรตารี่", "โรตารี่"],
        "exclude_if_any": ["ดอกสว่าน", "ดอกเจาะ", "ดอกโรตารี่", "ดอกสกัด"],
        "keywords": ["สว่านโรตารี่", "เจาะปูน"],
    },
    {
        "triggers": ["ดอกสว่านเจดีย์", "สว่านเจดีย์", "step drill"],
        "keywords": ["ดอกสว่านคว้านรู", "เจาะเหล็ก"],
    },
    {
        "triggers": ["ดอกสว่าน", "ดอกเจาะ", "ดอกโรตารี่"],
        "keywords": ["ดอกสว่าน", "งานช่าง"],
    },
    {
        "triggers": ["สว่านกระแทกชุด", "สว่านแบต", "สว่านไร้สาย", "dcjz"],
        "exclude_if_any": ["ดอกสว่าน", "หัวสว่าน", "แบตเตอรี่", "แท่นชาร์จ"],
        "keywords": ["สว่านไร้สาย", "สว่านแบต"],
    },
    {
        "triggers": ["สว่านไฟฟ้า", "สว่านไขควง", "สว่าน 3/8", "สว่าน 1/2", "สว่าน 10", "สว่าน 13", "สว่าน"],
        "exclude_if_any": ["ดอกสว่าน", "หัวสว่าน", "แท่นจับ", "โรตารี่", "ไร้สาย", "แบต"],
        "keywords": ["สว่านไฟฟ้า", "เจาะเหล็ก", "เจาะไม้"],
    },
    {
        "triggers": ["ปั๊มจุ่ม", "ปั๊มแช่", "ไดโว่"],
        "keywords": ["ปั๊มแช่", "ไดโว่", "สูบน้ำ"],
    },
    {
        "triggers": ["ปั๊มน้ำ", "ปั๊มอัตโนมัติ", "ปั๊มหอยโข่ง"],
        "exclude_if_any": ["ปั๊มอัดจารบี", "ปั๊มน้ำมันมือหมุน", "ปั๊มลม"],
        "keywords": ["ปั๊มสูบน้ำ", "ปั๊มน้ำบ้าน"],
    },
    {
        "triggers": ["พัดลมอุต", "ดูดเป่า", "พัดลมท่อ", "sht-"],
        "keywords": ["พัดลมท่อดูดเป่า", "พัดลมระบายอากาศ"],
    },
    {
        "triggers": ["เลื่อยวงเดือน"],
        "exclude_if_any": ["ใบเลื่อย"],
        "keywords": ["เลื่อยไฟฟ้า", "เลื่อยตัดไม้"],
    },
    {
        "triggers": ["แท่นตัด", "เครื่องตัด 14", "เครื่องตัด14", "ไฟเบอร์ตัด"],
        "exclude_if_any": ["ใบตัด"],
        "keywords": ["แท่นตัดไฟเบอร์", "เครื่องตัดเหล็ก"],
    },
    {
        "triggers": ["เทปพันสายไฟ", "temflex"],
        "keywords": ["เทปพันสายไฟ", "ฉนวนไฟฟ้า"],
    },
    {
        "triggers": ["คีมล็อค"],
        "keywords": ["คีมล็อค", "งานช่าง"],
    },
    {
        "triggers": ["คีมปาก", "คีมตัด", "คีมรวม"],
        "keywords": ["คีมช่าง", "เครื่องมือช่าง"],
    },
    {
        "triggers": ["ปั๊มลม", "ถังลม"],
        "exclude_if_any": ["สายลม", "ปืนเป่าลม", "เกจวัดลม"],
        "keywords": ["ปั๊มลมไฟฟ้า", "เติมลม"],
    },
    {
        "triggers": ["ตู้เชื่อม", "เครื่องเชื่อม", r"\bigbt\b", r"\barc\d", r"\bmig\d", r"\btig\d", r"\btig\b"],
        "exclude_if_any": ["คีมจับ", "สายเชื่อม", "ลวดเชื่อม", "หน้ากากเชื่อม", "ถุงมือเชื่อม"],
        "keywords": ["ตู้เชื่อม", "เครื่องเชื่อมอินเวอร์เตอร์"],
    },
    {
        "triggers": ["เครื่องจี้ปูน", "จี้ปูน"],
        "keywords": ["เครื่องสั่นคอนกรีต", "งานก่อสร้าง"],
    },
    {
        "triggers": ["เลเซอร์", "ระดับน้ำเลเซอร์", "วัดระดับ"],
        "keywords": ["ระดับน้ำเลเซอร์", "เครื่องวัดระดับ"],
    },
    {
        "triggers": ["เครื่องยนต์เบนซิน", "เครื่องยนต์อเนกประสงค์", "เครื่องยนต์เอนกประสงค์"],
        "keywords": ["เครื่องยนต์เอนกประสงค์", "การเกษตร"],
    },
    {
        "triggers": ["จารบี", "จาระบี"],
        "keywords": ["จาระบี", "หล่อลื่นลูกปืน"],
    },
    {
        "triggers": ["โบลเวอร์", "เครื่องเป่าลม"],
        "exclude_if_any": ["ปืนเป่าลม"],
        "keywords": ["โบลเวอร์", "เป่าฝุ่น"],
    },
    {
        "triggers": ["เครื่องดูดฝุ่น", "ดูดฝุ่น"],
        "exclude_if_any": ["ถุงเก็บฝุ่น", "ไส้กรอง"],
        "keywords": ["เครื่องดูดฝุ่น", "งานช่าง"],
    },
    {
        "triggers": ["กบไสไม้"],
        "exclude_if_any": ["ใบกบ"],
        "keywords": ["กบไฟฟ้า", "ไสไม้"],
    },
    {
        "triggers": ["จิ๊กซอ", "เลื่อยชัก"],
        "exclude_if_any": ["ใบเลื่อย", "ใบจิ๊กซอ"],
        "keywords": ["เลื่อยฉลุ", "ตัดไม้"],
    },
    {
        "triggers": ["เครื่องขัดกระดาษทราย", "ขัดกระดาษทราย", "ขัดสี"],
        "exclude_if_any": ["กระดาษทราย", "ใบขัด", "ฟองน้ำ"],
        "keywords": ["เครื่องขัด", "งานไม้"],
    },
    {
        "triggers": ["ประแจ", "ชุดบล็อก", "ลูกบล็อก", "ด้ามฟรี"],
        "keywords": ["เครื่องมือช่าง"],
    },
]

def _trigger_matches(trigger: str, text_lower: str) -> bool:
    """Matches regex-anchored triggers (\\b...) via re.search, and plain Thai/ASCII triggers safely."""
    if trigger.startswith(r"\b") or trigger.endswith(r"\b") or r"\d" in trigger:
        return bool(re.search(trigger, text_lower, flags=re.IGNORECASE))
    if re.fullmatch(r"[a-z0-9]+", trigger):
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(trigger)}(?![a-z0-9])", text_lower, flags=re.IGNORECASE))
    return trigger.lower() in text_lower

CONSUMABLE_OR_HANDTOOL_TRIGGERS = [
    "temflex", "เทป", "ดอกสว่าน", "ใบตัด", "ใบเจียร์", "ใบเลื่อย",
    "คีม", "ประแจ", "ไขควง", "ตลับเมตร", "ค้อน", "ลูกบล็อก", "ชุดบล็อก",
    "ถุงมือ", "แว่นตา", "สายยาง", "ลวดเชื่อม", "จารบี", "จาระบี", "สเปรย์", "น้ำยา"
]


def _extract_model_code_from_sku(sku: str, clean_name: str) -> str:
    """Extracts a real alphanumeric model code (e.g. PAG1001B, DSM21-100, PRH-268001) from KTW SKU if missing from name."""
    if not sku:
        return ""
    s = sku.strip().upper()
    if s.startswith("PARENT_"):
        s = s[7:]
    # Strip standard KTW prefixes like KT-J019-, P651-, DC-, M011-, P191-, T491-
    stripped = re.sub(r"^(?:KT-[A-Z]\d{2,4}-|[A-Z]{1,3}\d{2,4}-|DC-|MT-|MK-)", "", s)
    # Remove trailing _E / _TYPE variants when base already exists
    stripped = re.sub(r"_[A-Z0-9]{1,2}$", "", stripped).strip("-_ ")
    if not stripped or len(stripped) < 3:
        return ""
    # Require both letters AND digits so pure catalog numbers (0040, 2300, 0010, 3210) are NOT injected
    if not (re.search(r"[A-Z]", stripped) and re.search(r"\d", stripped)):
        return ""
    # Skip if already present in clean_name (ignoring dashes/spaces)
    norm_name = re.sub(r"[\s\-_/]+", "", (clean_name or "").upper())
    norm_model = re.sub(r"[\s\-_/]+", "", stripped)
    if norm_model in norm_name:
        return ""
    return stripped


def get_brand_thai_name(brand: str) -> str:
    b = re.sub(r"\s+", " ", (brand or "").upper().strip())
    if b in BRAND_THAI_NAMES:
        return BRAND_THAI_NAMES[b]
    b_compact = b.replace(" ", "").replace("-", "")
    for k, v in BRAND_THAI_NAMES.items():
        if k.replace(" ", "").replace("-", "") == b_compact:
            return v
    return ""


def _build_flexible_brand_pattern(brand: str) -> str:
    """Matches brand variants regardless of spaces/hyphens (e.g. DONGCHENG matches 'DONG CHENG' and 'DONG-CHENG')."""
    compact = re.sub(r"[\s\-]+", "", (brand or "").strip())
    if not compact:
        return ""
    if compact.upper() == "DONGCHENG":
        return r"DONG[\s\-]*CHENG"
    parts = [re.escape(p) for p in re.split(r"[\s\-]+", brand.strip()) if p]
    if len(parts) > 1:
        return r"[\s\-]*".join(parts)
    return re.escape(brand.strip())


def _extract_model_and_clean_lead(brand: str, raw_name: str, sku: str):
    """
    Separates (model_code, clean_product_body) so the title can ALWAYS follow the
    Shopee Mall + Top-Seller order:
      [BRAND] [Core Thai Product Type] [Size/Spec] รุ่น [MODEL] [Extra Specs & Synonyms] ([Thai Brand]) [Warranty]
    """
    clean = (raw_name or "").strip()
    if brand:
        b_pat = _build_flexible_brand_pattern(brand)
        if b_pat:
            clean = re.sub(rf"^\[?{b_pat}(?:\s+แท้\s*100%)?\]?\s*", "", clean, flags=re.IGNORECASE).strip()
            clean = re.sub(rf"\(\s*{b_pat}\s*\)", "", clean, flags=re.IGNORECASE).strip()

    clean = re.sub(r"\[.*?\]", "", clean).strip()
    clean = re.sub(r"\(\s*ใหม่\s*\)", "", clean).strip()
    clean = re.sub(r"สวิตซ์", "สวิตช์", clean)
    clean = re.sub(r"\bNO\s*ด้าม\b", "ไม่มีด้าม", clean, flags=re.IGNORECASE)
    clean = re.sub(r'เครื่องฉีดน้ำ\s*ฯ', 'เครื่องฉีดน้ำแรงดันสูง', clean)
    clean = re.sub(r'เครื่องฉีดน้ำฯ', 'เครื่องฉีดน้ำแรงดันสูง', clean)
    clean = re.sub(r'พัดลมอุต\s*ฯ\s*ดูดเป่า', 'พัดลมอุตสาหกรรมดูดเป่า ', clean)
    clean = re.sub(r'พัดลมอุต\s*ฯ', 'พัดลมอุตสาหกรรม', clean)
    # Fractional inches first (3/8" -> 3/8 นิ้ว), then whole/decimal inches (4", 4'')
    clean = re.sub(r'(\d+/\d+)\s*(?:"|\'\')', r' \1 นิ้ว ', clean)
    clean = re.sub(r'(?<![/\d])(\d+(?:\.\d+)?)\s*(?:"|\'\')', r' \1 นิ้ว ', clean)
    clean = re.sub(r'(\d+(?:\.\d+)?)\s*MM\b', r' \1 มม. ', clean, flags=re.IGNORECASE)
    clean = re.sub(r'(\d+(?:\.\d+)?)\s*KG\b', r' \1 กก. ', clean, flags=re.IGNORECASE)
    clean = re.sub(r'(?<=[A-Za-z0-9])-(?=[\u0E00-\u0E7F])|(?<=[\u0E00-\u0E7F])-(?=[\u0E00-\u0E7F])', ' ', clean)
    clean = re.sub(r'([A-Za-z0-9\+])([\u0E00-\u0E7F])', r'\1 \2', clean)
    clean = re.sub(r'([\u0E00-\u0E7F])([A-Za-z0-9])', r'\1 \2', clean)
    clean = re.sub(r'\s*,\s*', ' ', clean)
    clean = re.sub(r'\s*(?:ของแท้\s*100%|ของแท้มาตรฐานโรงงาน|มาตรฐานโรงงาน|ของแท้\s*ประกันศูนย์(?:\s*\d+\s*(?:ปี|เดือน|วัน))?|ประกันศูนย์(?:\s*\d+\s*(?:ปี|เดือน|วัน))?)\s*$', '', clean).strip()
    clean = re.sub(r"\s+", " ", clean)

    # Check if clean starts with a model code token (supports letters+digits, digits+letters like 9553NB, and '+' like ARC200D+)
    model_code = ""
    m_lead = re.match(
        r"^(?:รุ่น\s+)?([A-Z0-9][A-Z0-9\-/+]{1,22})\s+((?:MAX-\d+V\s+)?[\u0E00-\u0E7F].*)$",
        clean,
        flags=re.IGNORECASE,
    )
    if m_lead:
        cand = m_lead.group(1).strip()
        rest = m_lead.group(2).strip()
        # Require letters+digits and reject bare spec units like "12V", "800W", "3/8"
        if (
            len(cand) >= 3
            and re.search(r"[A-Za-z]", cand)
            and re.search(r"\d", cand)
            and not re.match(r"^\d+(?:\.\d+)?(?:V|W|A|MM|KG|HP|M|L|BAR|PSI|T|PCS)$", cand, flags=re.IGNORECASE)
        ):
            model_code = cand.upper() if cand.islower() else cand
            clean = rest
            # Move leading voltage tag like "MAX-12V สว่าน..." after core Thai type -> "สว่าน... 12V"
            m_volt = re.match(r"^(MAX-)?(\d+V)\s+([\u0E00-\u0E7F].*)$", clean, flags=re.IGNORECASE)
            if m_volt:
                clean = f"{m_volt.group(3).strip()} {m_volt.group(2).upper()}"

    # Also check for inline "รุ่น XXX" already in name (supports '+' like ARC200D+)
    if not model_code:
        m_inline = re.search(r"รุ่น\s+([A-Z0-9][A-Z0-9\-_/.+]{1,22})", clean, flags=re.IGNORECASE)
        if m_inline:
            model_code = m_inline.group(1).strip().rstrip(".,")
            clean = (clean[:m_inline.start()] + " " + clean[m_inline.end():]).strip()
            clean = re.sub(r"\s+", " ", clean)

    # Fallback: extract real alphanumeric model code from SKU (e.g. DC-DSM21-100 -> DSM21-100, P651-PRH-268001 -> PRH-268001)
    if not model_code:
        model_code = _extract_model_code_from_sku(sku, clean)

    # Clean leading shorthand Thai product names so Shopee Search indexes the full primary term first
    if re.match(r"^เจียร(?:์)?(?:\s|$)", clean):
        clean = "เครื่อง" + clean
    elif re.match(r"^โรตารี่(?:\s|$)", clean):
        clean = "สว่าน" + clean
    elif re.match(r"^เครื่องเชื่อม(?:\s|$)", clean):
        clean = "ตู้เชื่อม " + clean
    elif re.match(r"^เครื่องตัด\s+14\s*นิ้ว", clean):
        clean = "แท่นตัดไฟเบอร์ " + clean
    elif re.match(r"^จารบี/จาระบี", clean):
        clean = re.sub(r"^จารบี/จาระบี", "จาระบี จารบี", clean)

    # Clean "(เขียว)" / "สีเขียว" -> " แสงเขียว " for laser levels (never produce "สี แสงเขียว")
    if "เลเซอร์" in clean:
        clean = re.sub(r"\(\s*สี?เขียว\s*\)|(?<!แสง)สีเขียว|(?<!แสง)เขียว", " แสงเขียว ", clean)
        clean = re.sub(r"\(\s*สี?แดง\s*\)|(?<!แสง)สีแดง|(?<!แสง)แดง", " แสงแดง ", clean)

    # Remove awkward "(เครื่อง)" suffix & add clean spaces around "(3 ระบบ)"
    clean = re.sub(r"\(\s*เครื่อง\s*\)", " ", clean)
    clean = re.sub(r"\(\s*3\s*ระบบ\s*\)", " 3 ระบบ ", clean)
    clean = re.sub(r"(?<=ระบบ)-?(?=\d)", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()

    # Add dual metric size in parentheses for 4"/5"/7"/14" tools (proven in top Shopee grinder & saw listings!)
    if ("เจียร์" in clean or "เจียร" in clean) and "100 มม" not in clean and re.search(r"4\s*นิ้ว", clean):
        clean = re.sub(r"(4\s*นิ้ว)", r"\1 (100 มม.)", clean, count=1)
    elif ("เจียร์" in clean or "เจียร" in clean) and "125 มม" not in clean and re.search(r"5\s*นิ้ว", clean):
        clean = re.sub(r"(5\s*นิ้ว)", r"\1 (125 มม.)", clean, count=1)
    elif ("ตัด" in clean) and "355 มม" not in clean and re.search(r"14\s*นิ้ว", clean):
        clean = re.sub(r"(14\s*นิ้ว)", r"\1 (355 มม.)", clean, count=1)

    return model_code, clean


def _extract_specs_from_description(description: str, clean_lower: str) -> List[str]:
    """Pulls high-search-volume numeric specs from KTW description when missing from title (like Shopee Mall POLO & A-TOOLS)."""
    if not description:
        return []
    # Strip HTML tags (e.g. "10 - 160</br> แอมป์") to spaces so first headline spec matches cleanly
    desc = re.sub(r"<[^>]+>", " ", str(description))
    desc = re.sub(r"\s+", " ", desc).strip()
    specs: List[str] = []

    # 1. Welding current range (word-boundary guarded so POLO TIGER never matches 'tig'!)
    is_welder = (
        any(k in clean_lower for k in ("เชื่อม",))
        or bool(re.search(r"\b(?:arc\d|mig\d|tig\d|tig|mig|igbt)\b", clean_lower, flags=re.IGNORECASE))
    ) and not any(ex in clean_lower for ex in ("คีมจับ", "สายเชื่อม", "ลวดเชื่อม", "หน้ากาก", "ถุงมือ"))
    if is_welder:
        m_amp = re.search(r"(\d{2,3}\s*[-–]\s*\d{2,3})\s*(?:แอมป์|A\b)", desc, flags=re.IGNORECASE)
        if m_amp and m_amp.group(1).replace(" ", "") not in clean_lower.replace(" ", ""):
            rng = re.sub(r"\s*", "", m_amp.group(1))
            specs.append(f"{rng} แอมป์")
        if re.search(r"lift[\s\-]*tig", desc, flags=re.IGNORECASE) and "lift tig" not in clean_lower:
            specs.append("Lift TIG")

    # 2. Pressure washer specs (watts, bar, hose length)
    if any(k in clean_lower for k in ("ฉีดน้ำ", "อัดฉีด")) and not any(ex in clean_lower for ex in ("สายฉีด", "สายอัดฉีด", "ปืนฉีด", "หัวฉีด")):
        if not re.search(r"\d+\s*(?:w|วัตต์)", clean_lower):
            m_w = re.search(r"(\d{3,4})\s*(?:วัตต์|W\b)", desc, flags=re.IGNORECASE)
            if m_w:
                specs.append(f"{m_w.group(1)} วัตต์")
        if not re.search(r"\d+\s*(?:bar|บาร์)", clean_lower):
            m_b = re.search(r"(\d{2,3})\s*(?:บาร์|bar\b)", desc, flags=re.IGNORECASE)
            if m_b:
                specs.append(f"แรงดัน {m_b.group(1)} บาร์")
        m_hose = re.search(r"สาย(?:อัดฉีด|ฉีดน้ำ)?(?:ยาว)?\s*[:：]?\s*(\d{1,2})\s*(?:เมตร|ม\.)", desc)
        if m_hose and "สายยาว" not in clean_lower:
            specs.append(f"สายยาว {m_hose.group(1)} ม.")

    # 3. Rotary hammer SDS Plus (only when explicitly confirmed in KTW description!)
    if "โรตารี่" in clean_lower and "ดอก" not in clean_lower:
        if re.search(r"sds[\s\-]*plus", desc, flags=re.IGNORECASE) and "sds" not in clean_lower:
            specs.append("SDS Plus")

    # 4. Vacuum wet/dry (only when explicitly confirmed in KTW description!)
    if "ดูดฝุ่น" in clean_lower and any(k in desc.lower() for k in ("ดูดน้ำ", "เปียก", "wet")):
        if "ดูดน้ำ" not in clean_lower and "เปียก" not in clean_lower:
            specs.append("ดูดฝุ่นแห้ง-เปียก")

    # 5. Grease high-temp rating (e.g. "260°C" / "300°C")
    if any(k in clean_lower for k in ("จารบี", "จาระบี")):
        m_temp = re.search(r"(\d{3})\s*°?\s*C", desc)
        if m_temp and m_temp.group(1) not in clean_lower:
            specs.append(f"ทนร้อน {m_temp.group(1)}°C")

    return specs


_NO_WARRANTY_TOKENS = frozenset({
    "", "-", "–", "—", "ไม่มี", "ไม่มีรับประกัน", "ไม่มีประกัน",
    "ไม่มีการรับประกัน", "none", "null", "n/a", "na", "0", "0 ปี", "0 เดือน", "0 วัน",
})


def normalize_ktw_warranty(raw_val) -> str:
    """Normalizes a KTW warranty value; returns '' if absent or explicitly no-warranty ('-', 'ไม่มี', etc.)."""
    if raw_val is None:
        return ""
    s = re.sub(r"\s+", " ", str(raw_val)).strip()
    if s.lower() in _NO_WARRANTY_TOKENS:
        return ""
    return s


def extract_warranty_from_detail(detail: dict) -> str:
    """Extracts official warranty period STRICTLY from KTW product detail.
    Priority:
      1. Authoritative KTW top-level field `warrenty` / `warranty` (if explicitly '-' or 'ไม่มี' -> returns '' immediately!)
      2. KTW SAP `classifications` feature ('ประกัน' / 'warranty')
      3. Only if both (1) and (2) are completely absent (NOT explicitly '-'), explicit warranty text in KTW description.
    NEVER fabricates or guesses a warranty!"""
    if not isinstance(detail, dict):
        return ""

    # 1. Authoritative KTW top-level warranty field (KTW API spells it 'warrenty')
    for field_name in ("warrenty", "warranty"):
        if field_name in detail and detail[field_name] is not None:
            raw_field = re.sub(r"\s+", " ", str(detail[field_name])).strip()
            if raw_field:
                if raw_field.lower() in _NO_WARRANTY_TOKENS:
                    # KTW explicitly states NO WARRANTY (e.g. warrenty: "-") -> strictly return ""!
                    return ""
                return raw_field

    # 2. KTW classifications feature
    for cl in detail.get("classifications") or []:
        for feat in (cl.get("features") or []):
            fname = str(feat.get("name") or "")
            if "ประกัน" in fname or "warranty" in fname.lower():
                vals = feat.get("featureValues") or []
                if vals and vals[0].get("value") is not None:
                    raw_v = re.sub(r"\s+", " ", str(vals[0]["value"])).strip()
                    if raw_v:
                        if raw_v.lower() in _NO_WARRANTY_TOKENS:
                            return ""
                        return raw_v

    # 3. Last fallback ONLY when KTW top-level warranty field wasn't provided at all
    desc = str(detail.get("description") or "") + " " + str(detail.get("summary") or "")
    m_w = re.search(r"รับประกัน\s*(?:ศูนย์)?\s*(\d+\s*(?:ปี|เดือน))", desc)
    if m_w:
        return normalize_ktw_warranty(m_w.group(1))
    return ""


def build_recommended_seo_title_from_detail(
    sku: str,
    detail: dict = None,
    brand: str = "",
    raw_name: str = "",
    is_variation_group: bool = False,
) -> str:
    """Single Source of Truth helper: builds Shopee SEO v3 title using real KTW detail specs & warranty."""
    from app.ktw_service import clean_brand_name
    det = detail if isinstance(detail, dict) else {}
    resolved_brand = (brand or "").strip()
    if not resolved_brand or resolved_brand.upper() in ("KTW", "OTHER", "GENUINE"):
        resolved_brand = clean_brand_name(det.get("manufacturer"), sku)
    resolved_name = (raw_name or det.get("name") or sku or "").strip()
    desc = (det.get("description") or det.get("summary") or "") if det else ""
    war = extract_warranty_from_detail(det) if det else ""
    return build_shopee_seo_title(
        resolved_brand,
        resolved_name,
        sku,
        is_variation_group=is_variation_group,
        warranty=war,
        description=desc,
    )


def build_shopee_seo_title(brand: str, raw_name: str, sku: str = "", is_variation_group: bool = False, warranty: str = "", description: str = "") -> str:
    """
    Shopee Mall + Top-Seller Hybrid SEO Title Formula (v3):
      [BRAND] [Primary Thai Product Type + Size] รุ่น [MODEL] [Real Numeric Specs] [Search Synonyms] ([Thai Brand]) [ของแท้ ประกันศูนย์ X ปี]
    Modeled directly on top-selling Shopee Mall (POLO 978 sales) and 1k-7k+ hardware stores (JumboA, Eaksteel, INGCO, DONG CHENG).
    """
    brand = (brand or "").strip()
    if brand.upper() in ("KTW", "OTHER", "GENUINE"):
        brand = ""

    model_code, clean_name = _extract_model_and_clean_lead(brand, raw_name, sku)
    clean_lower = f"{clean_name} {model_code}".lower()

    # Extract real numeric specs from KTW description (Amps, Bar, Watts, Hose length, Temp)
    desc_specs = _extract_specs_from_description(description, clean_lower)

    # Collect high-volume SEO search keywords not yet in title (with word-boundary + accessory guards)
    is_special_drill = any(x in clean_lower for x in ("โรตารี่", "ไร้สาย", "12v", "20v", "dcjz", "sds"))
    added_kw: List[str] = []
    for rule in SEO_KEYWORD_RULES:
        if is_special_drill and rule["keywords"][0] == "สว่านไฟฟ้า":
            continue
        excludes = rule.get("exclude_if_any") or []
        if excludes and any(ex.lower() in clean_lower for ex in excludes):
            continue
        if any(_trigger_matches(tr, clean_lower) for tr in rule["triggers"]):
            for kw in rule["keywords"]:
                if kw.lower() not in clean_lower and kw.lower() not in [k.lower() for k in added_kw]:
                    added_kw.append(kw)

    # Combine real description specs first (highest search intent), then synonyms
    extra_pool: List[str] = []
    for s in desc_specs + added_kw:
        if s.lower() not in clean_lower and s.lower() not in [x.lower() for x in extra_pool]:
            extra_pool.append(s)

    thai_brand = get_brand_thai_name(brand)
    thai_brand_tag = f"({thai_brand})" if (thai_brand and thai_brand not in clean_name) else ""

    # STRICT KTW-ONLY WARRANTY RULE:
    # Only include warranty text when KTW explicitly specifies a real warranty period.
    # NEVER fabricate or guess warranty by brand when KTW has no warranty (or '-')!
    clean_war = normalize_ktw_warranty(warranty)
    if clean_war:
        if clean_war.startswith(("ประกัน", "รับประกัน")):
            trust_suffix = clean_war
        else:
            trust_suffix = f"ประกันศูนย์ {clean_war}"
    else:
        trust_suffix = "ของแท้ 100%"

    # Assemble Shopee Mall + Top-Seller structure:
    #   [BRAND] [Product Type & Primary Specs] [รุ่น MODEL] [Extra Specs & Synonyms] [(Thai Brand)] [Warranty]
    model_part = f"รุ่น {model_code}" if model_code else ""
    lead_parts = [p for p in [brand, clean_name, model_part] if p]
    tail_parts = [p for p in [thai_brand_tag, "รวมรุ่น" if is_variation_group else "", trust_suffix] if p]

    kw_pool = list(extra_pool)
    title = " ".join(lead_parts + kw_pool + tail_parts)
    while len(title) > 120 and kw_pool:
        kw_pool.pop()
        title = " ".join(lead_parts + kw_pool + tail_parts)

    if len(title) > 120 and thai_brand_tag:
        tail_no_th = [p for p in ["รวมรุ่น" if is_variation_group else "", trust_suffix] if p]
        title = " ".join(lead_parts + tail_no_th)

    if len(title) > 120:
        title = " ".join(lead_parts + [trust_suffix])
        if len(title) > 120:
            title = title[:117] + "..."

    return re.sub(r"\s+", " ", title).strip()

SHOPEE_CAT_RULES = [
    # 1. หมวดเครื่องมือไฟฟ้าหลัก (Power Tools)
    (["ฉีดน้ำ", "อัดฉีด"], 101802),                           # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/เครื่องฉีดน้ำ
    (["เจียร์", "เจียร", "ลูกหมู", "ขัดสี", "ขัดกระดาษทราย", "เครื่องขัด"], 101808),  # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/เครื่องขัด และอุปกรณ์
    (["เลื่อย", "วงเดือน", "แท่นตัด", "ตัด 14", "ไฟเบอร์ตัด", "จิ๊กซอ", "เลื่อยชัก", "ตัดกระเบื้อง"], 101801), # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/เครื่องตัด เลื่อย และอุปกรณ์
    (["สว่าน", "โรตารี่", "ไขควง", "สว่านแบต", "ดอกสว่าน", "สว่านแท่น"], 101800),     # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/สว่าน และอุปกรณ์
    (["ปั๊มลม", "ถังลม"], 101807),                              # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/เครื่องปั๊มลม และอุปกรณ์
    (["เชื่อม", "บัดกรี", "ลวดเชื่อม", "ตู้เชื่อม", "สายดิน"], 101809),       # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/เครื่องเชื่อม บัดกรี และอุปกรณ์
    (["เป่าลม", "โบลเวอร์", "เป่าฝุ่น"], 101810),                  # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/เครื่องเป่าลม
    (["เครื่องกำเนิด", "ปั่นไฟ", "เครื่องกำเนิดไฟฟ้า"], 101803),     # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/เครื่องกำเนิดไฟฟ้า

    # 2. หมวดสวนและเกษตร (Garden)
    (["ตัดหญ้า", "เครื่องตัดหญ้า", "กรรไกรตัดหญ้า", "กรรไกรตัดกิ่ง"], 101185), # เครื่องใช้ในบ้าน/สวน/เครื่องตัดหญ้า
    (["สายยาง", "รดน้ำ", "สปริงเกอร์", "ข้อต่อสายยาง"], 101182),     # เครื่องใช้ในบ้าน/สวน/ระบบน้ำ
    (["ปุ๋ย", "ดินปลูก", "ดินผสม", "เพาะปลูก"], 101179),            # เครื่องใช้ในบ้าน/สวน/ปุ๋ย
    (["กระถาง", "อุปกรณ์จัดสวน"], 101183),                       # เครื่องใช้ในบ้าน/สวน/อุปกรณ์จัดสวน

    # 3. หมวดระบบน้ำ ปั๊มน้ำ (Plumbing & Pumps)
    (["ปั๊มจุ่ม", "ปั๊มแช่", "ไดโว่", "ปั๊มน้ำ", "สูบน้ำ", "แช่ดูดโคลน", "ปั๊มอัตโนมัติ", "ปั๊มเปลือย", "ปั๊มเปลอย"], 101192), # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/ปั๊มน้ำ ถังน้ำ และอุปกรณ์เสริม

    # 4. หมวดเครื่องมือช่างพื้นฐาน (Hand Tools)
    (["ประแจ", "บล็อก", "ชุดบล็อก", "ด้ามฟรี", "ประแจปอนด์"], 101796), # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/ประแจ
    (["คีม", "คีมล็อค", "คีมตัด", "คีมปากจิ้งจก", "คีมปากแหลม"], 101798), # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/คีม
    (["ค้อน", "ค้อนหงอน", "ค้อนปอนด์", "ค้อนยาง"], 101797),     # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/ค้อน
    (["ตลับเมตร", "สายวัด", "ไม้บรรทัด"], 101795),                # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/ตลับเมตรและสายวัด
    (["ระดับน้ำ", "เลเซอร์วัด", "วัดระดับ", "เครื่องวัดระยะ", "เวอร์เนีย"], 101805), # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/เครื่องมือวัด และระดับวัด
    (["กล่องเครื่องมือ", "กระเป๋าเครื่องมือ", "แผงเครื่องมือ"], 101794), # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/กล่องเครื่องมือช่าง
    (["ตะปู", "สกรู", "พุก", "น็อต", "ตัวยึด", "รีเวท"], 101799),   # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/ตะปู สกรู และตัวยึด
    (["มิเตอร์", "มัลติมิเตอร์", "เช็คไฟ", "วัดไฟ"], 101804),      # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/เครื่องทดสอบไฟฟ้าและมัลติมิเตอร์

    # 5. หมวดงานช่างทั่วไป ปรับปรุงบ้าน และเซฟตี้ (Home Improvement & Safety)
    (["บันได", "บันไดช่าง", "บันไดอลูมิเนียม"], 101194),          # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/บันได
    (["รถเข็น", "ล้อรถเข็น"], 101195),                          # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/รถเข็น
    (["ถุงมือ", "หน้ากาก", "แว่นตานิรภัย", "รองเท้าเซฟตี้", "หมวกนิรภัย"], 101187), # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/ถุงมือและหน้ากาก
    (["เทป", "กาว", "ซิลิโคน", "กาวตะปู", "กาวช้าง"], 101186),      # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เทปและกาว
    (["สีทาบ้าน", "สีทาเหล็ก", "สีน้ำมัน", "สีสเปรย์", "สีรองพื้น", "สีกันสนิม", "แปรงทาสี", "ลูกกลิ้ง", "ทินเนอร์"], 101190), # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/สีและอุปกรณ์ทาสี
    (["แม่แรง", "ยกรถ", "ประแจถอดล้อ"], 102504),                 # อะไหล่และอุปกรณ์เสริมยานยนต์/เครื่องมือช่างยานยนต์/Lift/แม่แรง
    (["เครื่องดูดฝุ่น", "ดูดฝุ่น"], 100177),                      # เครื่องใช้ไฟฟ้าภายในบ้าน/เครื่องใช้ไฟฟ้าขนาดเล็กภายในบ้าน/เครื่องดูดฝุ่น และ อุปกรณ์ดูแลพื้น
]

def detect_shopee_category(raw_name: str, brand: str = "") -> int:
    name_l = (raw_name or "").lower()
    for triggers, cat_id in SHOPEE_CAT_RULES:
        if any(t in name_l for t in triggers):
            return cat_id
    if (brand or "").upper() == "3M":
        return 101186
    # STRICT LAST RESORT: Only when no specific category in the entire hardware taxonomy matches!
    return 101811

def auto_clean_option_name(raw_name: str, sku: str = "", brand: str = "") -> str:
    name = (raw_name or "").strip()
    if brand:
        b_pat = _build_flexible_brand_pattern(brand)
        if b_pat:
            name = re.sub(rf"^\[?{b_pat}\]?\s*", "", name, flags=re.IGNORECASE).strip()
    name = re.sub(r"\[.*?\]", "", name).strip()
    
    # Try finding model code
    model_match = re.match(r"^([A-Za-z0-9\-_/+]+(?:\s*[0-9]+[A-Za-z0-9\-+]*)?)", name)
    model = model_match.group(1).strip() if model_match else ""
    
    spec = ""
    bar_m = re.search(r"(\d+)\s*(?:bar|บาร์)", name, re.IGNORECASE)
    watt_m = re.search(r"(\d+)\s*(?:w|วัตต์)", name, re.IGNORECASE)
    inch_m = re.search(r"(\d+(?:\.\d+)?)\s*(?:นิ้ว|\"|'')", name)
    stroke_m = re.search(r"([24]\s*จังหวะ)", name)
    
    if bar_m:
        spec = f"{bar_m.group(1)}บาร์"
    elif watt_m:
        spec = f"{watt_m.group(1)}W"
    elif inch_m:
        spec = f"{inch_m.group(1)}นิ้ว"
    elif stroke_m:
        spec = stroke_m.group(1).replace(" ", "")
        
    candidate = ""
    if model and spec:
        candidate = f"{model} ({spec})"
        if len(candidate) > 20:
            candidate = f"{model}({spec})"
    elif model:
        candidate = model
    else:
        sku_model = _extract_model_code_from_sku(sku, "") or (sku.split("-")[-1] if "-" in sku else sku)
        candidate = f"รุ่น {sku_model}" if sku_model else name
        
    if len(candidate) > 20:
        candidate = candidate[:20]
    return candidate.strip()
