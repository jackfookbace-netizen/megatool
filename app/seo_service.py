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
        "triggers": ["เครื่องเจียร์", "เครื่องเจียร", "หินเจียร์", "หินเจียร", "ลูกหมู", "เจียร์ 4", "เจียร 4", "เจียร์4", "เจียร4", "เจียร์ 5", "เจียร์ 7"],
        "keywords": ["ลูกหมู", "หินเจียร์", "เครื่องเจียร์ไฟฟ้า"],
    },
    {
        "triggers": ["เครื่องฉีดน้ำ", "ปั๊มอัดฉีด", "เครื่องฉีด"],
        "keywords": ["ปั๊มอัดฉีด", "แรงดันสูง", "ล้างรถ"],
    },
    {
        "triggers": ["ตัดหญ้า"],
        "keywords": ["เครื่องตัดหญ้า", "สะพายบ่า", "งานสวน"],
    },
    {
        "triggers": ["สว่านโรตารี่", "โรตารี่", "sds"],
        "keywords": ["สว่านโรตารี่", "สว่านกระแทก", "เจาะปูน", "สกัดคอนกรีต", "SDS Plus"],
    },
    {
        "triggers": ["ดอกสว่านเจดีย์", "สว่านเจดีย์", "step drill"],
        "keywords": ["ดอกสว่านคว้านรู", "เจาะเหล็ก", "สแตนเลส"],
    },
    {
        "triggers": ["ดอกสว่าน", "ดอกเจาะ", "ดอกโรตารี่"],
        "keywords": ["ดอกเจาะปูน", "ดอกเจาะเหล็ก"],
    },
    {
        "triggers": ["สว่านกระแทกชุด", "สว่านแบต", "สว่านไร้สาย", "12v", "20v", "dcjz"],
        "keywords": ["สว่านไร้สาย", "สว่านแบต", "ไขควงไร้สาย"],
    },
    {
        "triggers": ["สว่านไฟฟ้า", "สว่านไขควง", "สว่าน 3/8", "สว่าน 1/2", "สว่าน 10", "สว่าน 13", "สว่าน"],
        "keywords": ["สว่านไฟฟ้า", "เจาะเหล็ก", "เจาะไม้", "ขันสกรู"],
    },
    {
        "triggers": ["ปั๊มจุ่ม", "ปั๊มแช่", "ไดโว่"],
        "keywords": ["ปั๊มแช่", "ไดโว่", "สูบน้ำ", "ดูดน้ำ"],
    },
    {
        "triggers": ["ปั๊มน้ำ", "ปั๊มอัตโนมัติ", "ปั๊มหอยโข่ง"],
        "keywords": ["ปั๊มสูบน้ำ", "ปั๊มน้ำบ้าน", "การเกษตร"],
    },
    {
        "triggers": ["พัดลมอุต", "ดูดเป่า", "พัดลมท่อ", "sht-"],
        "keywords": ["พัดลมท่อดูดเป่า", "พัดลมระบายอากาศ"],
    },
    {
        "triggers": ["เลื่อยวงเดือน"],
        "keywords": ["เลื่อยไฟฟ้า", "เลื่อยตัดไม้"],
    },
    {
        "triggers": ["แท่นตัด", "เครื่องตัด 14", "เครื่องตัด14", "ไฟเบอร์ตัด"],
        "keywords": ["แท่นตัดไฟเบอร์", "เครื่องตัดเหล็ก", "14 นิ้ว"],
    },
    {
        "triggers": ["เทปพันสายไฟ", "temflex"],
        "keywords": ["เทปพันสายไฟ", "ฉนวนไฟฟ้า"],
    },
    {
        "triggers": ["คีมล็อค"],
        "keywords": ["คีมล็อค", "VISE-GRIP", "จับท่อ"],
    },
    {
        "triggers": ["คีมปาก", "คีมตัด", "คีมรวม"],
        "keywords": ["คีมช่าง", "ด้ามหุ้มฉนวน", "CR-V"],
    },
    {
        "triggers": ["ปั๊มลม", "ถังลม"],
        "keywords": ["ปั๊มลมไฟฟ้า", "ถังลม", "เติมลม"],
    },
    {
        "triggers": ["ตู้เชื่อม", "เครื่องเชื่อม", "igbt", "arc2", "arc1", "mig", "tig"],
        "keywords": ["ตู้เชื่อม", "เครื่องเชื่อม", "อินเวอร์เตอร์", "MMA", "IGBT"],
    },
    {
        "triggers": ["เครื่องจี้ปูน", "จี้ปูน"],
        "keywords": ["เครื่องสั่นคอนกรีต", "สายจี้ปูน", "งานก่อสร้าง"],
    },
    {
        "triggers": ["เลเซอร์", "ระดับน้ำเลเซอร์", "วัดระดับ"],
        "keywords": ["ระดับน้ำเลเซอร์", "เครื่องวัดระดับ", "งานช่าง"],
    },
    {
        "triggers": ["เครื่องยนต์เบนซิน", "เครื่องยนต์อเนกประสงค์", "เครื่องยนต์เอนกประสงค์"],
        "keywords": ["เครื่องยนต์เอนกประสงค์", "4 จังหวะ", "การเกษตร"],
    },
    {
        "triggers": ["จารบี", "จาระบี"],
        "keywords": ["จาระบีทนความร้อน", "จารบีงานหนัก", "หล่อลื่นลูกปืน"],
    },
    {
        "triggers": ["โบลเวอร์", "เครื่องเป่าลม"],
        "keywords": ["โบลเวอร์", "เป่าฝุ่น", "ดูดฝุ่น"],
    },
    {
        "triggers": ["เครื่องดูดฝุ่น", "ดูดฝุ่น"],
        "keywords": ["ดูดฝุ่นแห้ง-เปียก", "ดูดน้ำ"],
    },
    {
        "triggers": ["กบไสไม้"],
        "keywords": ["กบไฟฟ้า", "ไสไม้"],
    },
    {
        "triggers": ["จิ๊กซอ", "เลื่อยชัก"],
        "keywords": ["เลื่อยฉลุ", "ตัดไม้"],
    },
    {
        "triggers": ["เครื่องขัดกระดาษทราย", "ขัดกระดาษทราย", "ขัดสี"],
        "keywords": ["เครื่องขัดไม้", "ขัดสีรถ"],
    },
    {
        "triggers": ["ประแจ", "ชุดบล็อก", "ลูกบล็อก", "ด้ามฟรี"],
        "keywords": ["เหล็ก CR-V", "เครื่องมือช่าง"],
    },
]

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


def build_shopee_seo_title(brand: str, raw_name: str, sku: str = "", is_variation_group: bool = False, warranty: str = "") -> str:
    """
    Top-Seller Shopee SEO Title Formula (modeled on 1k-7k+ sales hardware stores):
    [BRAND] [Clean Product Name + Model Code] [High-Volume Search Synonyms] [Thai Brand Name] [ของแท้ ประกันศูนย์ X ปี]
    - Keeps Brand + Core Product Type + Model Code inside the crucial first 30-40 characters (no wasted '[... แท้ 100%]' prefix).
    - Injects real alphanumeric model code from SKU when KTW's raw catalog name omits it.
    - Adds Thai pronunciation of brand (e.g. DONG CHENG -> ดองเช็ง, JASIC -> เจสิค, MAKITA -> มากีต้า) for Thai search queries.
    - Appends exact numeric warranty period when available.
    """
    brand = (brand or "").strip()
    if brand.upper() in ("KTW", "OTHER"):
        brand = ""
    raw_name = (raw_name or "").strip()

    # Clean redundant brand from beginning or parentheses of product name
    if brand:
        clean_name = re.sub(rf"^\[?{re.escape(brand)}(?:\s+แท้\s*100%)?\]?\s*", "", raw_name, flags=re.IGNORECASE).strip()
        clean_name = re.sub(rf"\(\s*{re.escape(brand)}\s*\)", "", clean_name, flags=re.IGNORECASE).strip()
    else:
        clean_name = raw_name

    # Remove existing square brackets e.g. [xxx] and KTW "(ใหม่)" noise
    clean_name = re.sub(r"\[.*?\]", "", clean_name).strip()
    clean_name = re.sub(r"\(\s*ใหม่\s*\)", "", clean_name).strip()
    # Expand KTW shorthand abbreviations & normalize dimensions for natural Thai search
    clean_name = re.sub(r'เครื่องฉีดน้ำ\s*ฯ', 'เครื่องฉีดน้ำแรงดันสูง', clean_name)
    clean_name = re.sub(r'เครื่องฉีดน้ำฯ', 'เครื่องฉีดน้ำแรงดันสูง', clean_name)
    clean_name = re.sub(r'พัดลมอุต\s*ฯ\s*ดูดเป่า', 'พัดลมอุตสาหกรรมดูดเป่า ', clean_name)
    clean_name = re.sub(r'พัดลมอุต\s*ฯ', 'พัดลมอุตสาหกรรม', clean_name)
    # Handle fractional inches first (e.g. 3/8" -> 3/8 นิ้ว), then whole/decimal inches (4", 4'')
    clean_name = re.sub(r'(\d+/\d+)\s*(?:"|\'\')', r' \1 นิ้ว ', clean_name)
    clean_name = re.sub(r'(?<![/\d])(\d+(?:\.\d+)?)\s*(?:"|\'\')', r' \1 นิ้ว ', clean_name)
    clean_name = re.sub(r'(\d+(?:\.\d+)?)\s*MM\b', r' \1 มม. ', clean_name, flags=re.IGNORECASE)
    clean_name = re.sub(r'(\d+(?:\.\d+)?)\s*KG\b', r' \1 กก. ', clean_name, flags=re.IGNORECASE)
    # Turn KTW hyphen-glued Thai descriptors (e.g. "900W-สวิตช์ข้าง-ด้ามข้าง") into clean spaces
    clean_name = re.sub(r'(?<=[A-Za-z0-9])-(?=[\u0E00-\u0E7F])|(?<=[\u0E00-\u0E7F])-(?=[\u0E00-\u0E7F])', ' ', clean_name)
    # Separate glued English/number tokens from Thai words (e.g. WG-16Lเครื่องวัด -> WG-16L เครื่องวัด, 850Wสวิตช์ -> 850W สวิตช์)
    clean_name = re.sub(r'([A-Za-z0-9])([\u0E00-\u0E7F])', r'\1 \2', clean_name)
    clean_name = re.sub(r'([\u0E00-\u0E7F])([A-Za-z0-9])', r'\1 \2', clean_name)
    # Clean commas glued to words (e.g. 16 เส้น,เขียว -> 16 เส้น แสงเขียว)
    clean_name = re.sub(r'\s*,\s*', ' ', clean_name)
    # Strip trailing suffixes if already present
    clean_name = re.sub(r'\s*(?:ของแท้\s*100%|ของแท้มาตรฐานโรงงาน|มาตรฐานโรงงาน|ของแท้\s*ประกันศูนย์(?:\s*\d+\s*(?:ปี|เดือน|วัน))?|ประกันศูนย์(?:\s*\d+\s*(?:ปี|เดือน|วัน))?)\s*$', '', clean_name).strip()
    clean_name = re.sub(r"\s+", " ", clean_name)

    # Inject model code from SKU right after brand if KTW raw_name omitted it (e.g. DSM21-100, PRH-268001)
    sku_model = _extract_model_code_from_sku(sku, clean_name)
    if sku_model:
        clean_name = f"{sku_model} {clean_name}".strip()

    clean_lower = clean_name.lower()

    # Collect high-volume SEO search keywords not yet in title (skip generic "สว่านไฟฟ้า" when already rotary/cordless)
    is_special_drill = any(x in clean_lower for x in ("โรตารี่", "ไร้สาย", "12v", "20v", "dcjz", "sds"))
    added_kw: List[str] = []
    for rule in SEO_KEYWORD_RULES:
        if is_special_drill and rule["keywords"][0] == "สว่านไฟฟ้า":
            continue
        if any(tr.lower() in clean_lower for tr in rule["triggers"]):
            for kw in rule["keywords"]:
                if kw.lower() not in clean_lower and kw.lower() not in [k.lower() for k in added_kw]:
                    added_kw.append(kw)

    # Add Lift TIG if ARC210D / ARC200D
    if any(m in clean_lower for m in ("arc210", "arc200")) and "lift tig" not in clean_lower:
        if "Lift TIG" not in added_kw:
            added_kw.append("Lift TIG")

    thai_brand = get_brand_thai_name(brand)
    if thai_brand and thai_brand in clean_name:
        thai_brand = ""

    is_handtool_or_consumable = (
        any(t in clean_lower for t in CONSUMABLE_OR_HANDTOOL_TRIGGERS)
        or (brand.upper() in ["3M", "IRWIN", "MARATHON", "NACHI", "FORCE", "TRANE", "WD40", "WD-40"])
    )

    clean_war = (warranty or "").strip()
    if clean_war in ("-", "ไม่มี", "none", "None"):
        clean_war = ""

    if is_handtool_or_consumable and not clean_war:
        trust_suffix = "ของแท้ 100%"
    elif clean_war:
        trust_suffix = f"ของแท้ ประกันศูนย์ {clean_war}"
    else:
        # Use standard official brand warranty when known
        b_up = brand.upper()
        if "JASIC" in b_up:
            trust_suffix = "ของแท้ ประกันศูนย์ 2 ปี"
        elif any(x in b_up for x in ("MAKITA", "MAKTEC", "POLO", "DONG", "DEWALT", "KARCHER", "EBARA", "INGCO", "STANLEY")):
            trust_suffix = "ของแท้ ประกันศูนย์ 1 ปี"
        else:
            trust_suffix = "ของแท้ ประกันศูนย์"

    # Assemble clean Top-Seller title (Brand first, no bracket clutter)
    lead_parts = [p for p in [brand, clean_name] if p]
    tail_parts = [p for p in [thai_brand, "รวมรุ่น" if is_variation_group else "", trust_suffix] if p]

    kw_pool = list(added_kw)
    title = " ".join(lead_parts + kw_pool + tail_parts)
    while len(title) > 120 and kw_pool:
        kw_pool.pop()
        title = " ".join(lead_parts + kw_pool + tail_parts)

    if len(title) > 120 and thai_brand:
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
    (["เจียร์", "ลูกหมู", "ขัดสี", "ขัดกระดาษทราย", "เครื่องขัด"], 101808),  # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/เครื่องขัด และอุปกรณ์
    (["เลื่อย", "วงเดือน", "แท่นตัด", "ตัด 14", "ไฟเบอร์ตัด", "จิ๊กซอ", "เลื่อยชัก", "ตัดกระเบื้อง"], 101801), # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/เครื่องตัด เลื่อย และอุปกรณ์
    (["สว่าน", "โรตารี่", "ไขควง", "สว่านแบต", "ดอกสว่าน", "สว่านแท่น"], 101800),     # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/สว่าน และอุปกรณ์
    (["ปั๊มลม", "ถังลม"], 101807),                              # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/เครื่องปั๊มลม และอุปกรณ์
    (["เชื่อม", "บัดกรี", "ลวดเชื่อม", "ตู้เชื่อม"], 101809),       # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/เครื่องเชื่อม บัดกรี และอุปกรณ์
    (["เป่าลม", "โบลเวอร์", "เป่าฝุ่น"], 101810),                  # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/เครื่องเป่าลม
    (["เครื่องกำเนิด", "ปั่นไฟ", "เครื่องกำเนิดไฟฟ้า"], 101803),     # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/เครื่องมือช่าง/เครื่องกำเนิดไฟฟ้า

    # 2. หมวดสวนและเกษตร (Garden)
    (["ตัดหญ้า", "เครื่องตัดหญ้า", "กรรไกรตัดหญ้า", "กรรไกรตัดกิ่ง"], 101185), # เครื่องใช้ในบ้าน/สวน/เครื่องตัดหญ้า
    (["สายยาง", "รดน้ำ", "สปริงเกอร์", "ข้อต่อสายยาง"], 101182),     # เครื่องใช้ในบ้าน/สวน/ระบบน้ำ
    (["ปุ๋ย", "ดิน", "เพาะปลูก"], 101179),                      # เครื่องใช้ในบ้าน/สวน/ปุ๋ย
    (["กระถาง", "อุปกรณ์จัดสวน"], 101183),                       # เครื่องใช้ในบ้าน/สวน/อุปกรณ์จัดสวน

    # 3. หมวดระบบน้ำ ปั๊มน้ำ (Plumbing & Pumps)
    (["ปั๊มจุ่ม", "ปั๊มแช่", "ไดโว่", "ปั๊มน้ำ", "สูบน้ำ", "แช่ดูดโคลน", "ปั๊มอัตโนมัติ", "ปั๊มเปลอย"], 101192), # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/ปั๊มน้ำ ถังน้ำ และอุปกรณ์เสริม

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
    (["สี", "แปรงทาสี", "ลูกกลิ้ง", "ทินเนอร์"], 101190),          # เครื่องใช้ในบ้าน/เครื่องมือและอุปกรณ์ปรับปรุงบ้าน/สีและอุปกรณ์ทาสี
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
        name = re.sub(rf"^\[?{re.escape(brand)}\]?\s*", "", name, flags=re.IGNORECASE).strip()
    name = re.sub(r"\[.*?\]", "", name).strip()
    
    # Try finding model code
    model_match = re.match(r"^([A-Za-z0-9\-_/]+(?:\s*[0-9]+[A-Za-z0-9\-]*)?)", name)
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
        clean_sku = sku.split("-")[-1] if "-" in sku else sku
        candidate = f"รุ่น {clean_sku}" if clean_sku else name
        
    if len(candidate) > 20:
        candidate = candidate[:20]
    return candidate.strip()

def get_brand_warranty_info(brand: str) -> dict:
    b = (brand or "").upper().strip()
    if "MAKITA" in b or "MAKTEC" in b or "MT" in b:
        return {
            "period": "1 ปี",
            "text": "• การรับประกัน: ประกันศูนย์แท้ 1 ปีเต็ม (มีใบรับประกันในกล่อง พร้อมลงทะเบียนออนไลน์ได้)"
        }
    elif "POLO" in b:
        return {
            "period": "1 ปี",
            "text": "• การรับประกัน: ประกันศูนย์แท้ 1 ปีเต็ม (มีใบรับประกันศูนย์แนบในกล่อง)"
        }
    elif "JASIC" in b:
        return {
            "period": "1 ปี - 2 ปี",
            "text": "• การรับประกัน: ประกันศูนย์แท้ 1 - 2 ปีเต็ม (มีใบรับประกันศูนย์แนบในกล่อง)"
        }
    elif "3M" in b:
        return {
            "period": "รับประกันของแท้",
            "text": "• การรับประกัน: สินค้าของแท้ 3M Thailand 100% ส่งตรงจากตัวแทนจำหน่ายมาตรฐาน"
        }
    else:
        return {
            "period": "1 ปี",
            "text": "• การรับประกัน: ประกันศูนย์แท้ 1 ปีเต็ม (มีใบรับประกันในกล่อง)"
        }
