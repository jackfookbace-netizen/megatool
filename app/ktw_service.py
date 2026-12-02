import os
import re
import time
import json
import threading
import urllib.parse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import requests
from requests.adapters import HTTPAdapter

AUTH_URL = "https://shop.ktw.co.th/authorizationserver/oauth/token"
Z053_0075_EXTRA_IMAGES = [
    "https://shop.ktw.co.th/medias/sys_master/SAP-L01/SAP-L01/ha6/h29/9848542298142/-3M-Z053-0075-1.jpg",
    "https://shop.ktw.co.th/medias/sys_master/SAP-L01/SAP-L01/hde/haa/9848511299614/-3M-Z053-0075-2.jpg",
    "https://shop.ktw.co.th/medias/sys_master/SAP-L01/SAP-L01/h88/h58/9848512610334/-3M-Z053-0075-3.jpg"
]

API_BASE = "https://shop.ktw.co.th/rest/v2/ktw"

HEADERS_AUTH = {
    "User-Agent": "Dart",
    "Content-Type": "application/x-www-form-urlencoded"
}

def _get_auth_data():
    return {
        "client_id": os.environ.get("KTW_CLIENT_ID", "asm").strip() or "asm",
        "client_secret": os.environ.get("KTW_CLIENT_SECRET", "secret").strip() or "secret",
        "grant_type": "password",
        "username": os.environ.get("KTW_USERNAME", "11253").strip() or "11253",
        "password": os.environ.get("KTW_PASSWORD", "12341234").strip() or "12341234",
    }

AUTH_DATA = _get_auth_data()

# Official wholesale dealer costs and suggested retail prices (Shop: พรเจริญ)
DEALER_MASTER_COSTS = {
    "Z053-0073": {"cost": 100.0, "suggested": 150.0, "base_ktw": 110.4},
    "M011-M9513B": {"cost": 1086.4, "suggested": 1601.0, "base_ktw": 1434.4},
    "P271-PL411C": {"cost": 1490.0, "suggested": 2214.0, "base_ktw": 2016.0},
    "M316-0020": {"cost": 85.0, "suggested": 139.0, "base_ktw": 124.0},
    "P231-0070AE": {"cost": 2500.0, "suggested": 3590.0, "base_ktw": 3216.0},
    "M011-M5801B": {"cost": 2240.7, "suggested": 3290.0, "base_ktw": 2965.6},
    "I081-T0102EL4": {"cost": 305.0, "suggested": 449.0, "base_ktw": 337.6},
    "KT-J019-ARC200D+": {"cost": 5650.0, "suggested": 8149.0, "base_ktw": 8224.8},
    "M316-0030": {"cost": 150.0, "suggested": 225.0, "base_ktw": 206.4},
    "N241-NOVO200": {"cost": 2490.0, "suggested": 3500.0, "base_ktw": 3652.4},
    "M011-M8701B": {"cost": 2725.7, "suggested": 3999.0, "base_ktw": 3599.2},
    "P041-2300": {"cost": 850.0, "suggested": 1263.0, "base_ktw": 1096.0},
    "M011-M0910B": {"cost": 843.9, "suggested": 1249.0, "base_ktw": 1016.0},
    "M011-M0900B": {"cost": 843.9, "suggested": 1249.0, "base_ktw": 1117.6},
    "P171-WARRIOR90": {"cost": 1350.0, "suggested": 2130.0, "base_ktw": 1704.0},
    "P171-WARRIOR101N": {"cost": 1775.0, "suggested": 2531.0, "base_ktw": 2240.0},
    "P171-RANGER120": {"cost": 2150.0, "suggested": 3061.0, "base_ktw": 2983.2},
    "P171-COMMANDO135N": {"cost": 2925.0, "suggested": 4149.0, "base_ktw": 4056.8}
}

_HTTP_SESSION = requests.Session()
_adapter = HTTPAdapter(pool_connections=25, pool_maxsize=25)
_HTTP_SESSION.mount("https://", _adapter)
_HTTP_SESSION.mount("http://", _adapter)

_cached_token = None
_TOKEN_LOCK = threading.Lock()

def refresh_token():
    global _cached_token
    with _TOKEN_LOCK:
        auth_payload = _get_auth_data()
        # Try configured client_id first, then common SAP Commerce storefront client_ids if unauthorized
        client_candidates = [auth_payload["client_id"]]
        for alt_cid in ("mobile_android", "ktw", "asm"):
            if alt_cid not in client_candidates:
                client_candidates.append(alt_cid)
        for cid in client_candidates:
            try:
                payload = dict(auth_payload, client_id=cid)
                r = _HTTP_SESSION.post(AUTH_URL, data=payload, headers=HEADERS_AUTH, timeout=10)
                if r.status_code == 200:
                    token_json = r.json()
                    tok = token_json.get("access_token")
                    if tok:
                        _cached_token = tok
                        return _cached_token
            except Exception as e:
                print(f"KTW auth token refresh error (client_id={cid}):", e)
        return _cached_token

def get_token():
    global _cached_token
    if not _cached_token:
        refresh_token()
    return _cached_token

def get_headers():
    return {
        "User-Agent": "Dart",
        "Authorization": f"Bearer {get_token()}"
    }

IMMUNE_PATTERNS = [
    r'เครื่อง', r'สว่าน', r'ตู้', r'ปั๊ม', r'ชุด', r'คีม', r'ประแจ', r'ไขควง', r'กรรไกร',
    r'ระดับน้ำ', r'ตลับเมตร', r'ดอก', r'ใบเลื่อย', r'ใบตัด', r'ใบเจียร', r'ใบขัด', r'เทป',
    r'น้ำยา', r'สเปรย์', r'กาว', r'จาระบี', r'ถุงมือ', r'หน้ากาก', r'แว่นตา', r'พัดลม',
    r'บันได', r'รอก', r'แม่แรง', r'กาพ่นสี', r'สายยาง', r'สายลม'
]

SPARE_PREFIXES = (
    'MA', 'MF', 'MP', 'DP-', 'DA-', 'I122-', 'KT-M022-', 'K032-', 'K192-', 
    'K272-', 'P172-', 'P132-', 'P282-', 'P182-', 'P192-', 'P272-', 'P042-', 'P222-', 
    'P232-', 'P342-', 'P352-', 'P114-', 'P122-', 'V102-', 'V103P-', 'V104P-', 'V107P-', 'V108P-',
    'V110P-', 'P283-', 'S372-', 'P652-', 'H212-', 'H214-', 'J072-', 'M222-', 'C062-', 'E062-', 'K062-'
)

def is_spare_part(item):
    name = (item.get('name') or '').strip()
    sku = (item.get('code') or '').strip()

    # 1. Explicit spare keywords in Name or Category (100% spare parts)
    if any(k in name for k in ['อะไหล่', 'SPARE PART', 'SPAREPART', 'ทุ่นไฟฟ้า', 'ฟิลคอยล์', 'ฟิลด์คอยล์', 'แปรงถ่าน']):
        return True
    for cat in item.get('categories', []):
        cname = cat.get('name', '') if isinstance(cat, dict) else str(cat)
        if 'อะไหล่' in cname or 'SPARE' in cname.upper():
            return True

    # 2. Whitelist: Finished Tools & Commercial Accessories are IMMUNE (Never filtered out)
    for pat in IMMUNE_PATTERNS:
        if re.search(pat, name):
            return False

    # 3. Check spare SKU prefixes only for non-whitelisted items
    if sku.startswith(SPARE_PREFIXES):
        return True
    if len(sku) >= 4 and sku.startswith('P') and sku[3] == '2':
        return True

    return False

_BESTSELLER_CACHE = OrderedDict()
_BESTSELLER_CACHE_EXPIRY = {}
_BESTSELLER_CACHE_LOCK = threading.Lock()
_BESTSELLER_MAX_ENTRIES = 20

def _get_bestsellers_all(final_query, exclude_spare_parts, in_stock_only):
    cache_key = f"{final_query}_{exclude_spare_parts}_{in_stock_only}"
    now = time.time()
    with _BESTSELLER_CACHE_LOCK:
        if cache_key in _BESTSELLER_CACHE and now < _BESTSELLER_CACHE_EXPIRY.get(cache_key, 0):
            _BESTSELLER_CACHE.move_to_end(cache_key)
            return _BESTSELLER_CACHE[cache_key]

    get_token()

    def _fetch_page(p_idx):
        url = f"{API_BASE}/products/search?query={urllib.parse.quote(final_query)}&pageSize=100&currentPage={p_idx}"
        for attempt in range(2):
            try:
                r = _HTTP_SESSION.get(url, headers=get_headers(), timeout=15)
                if r.status_code == 401:
                    refresh_token()
                    r = _HTTP_SESSION.get(url, headers=get_headers(), timeout=15)
                if r.status_code == 200:
                    return p_idx, r.json().get('products', [])
            except Exception as e:
                print(f"Error fetching bestsellers batch {p_idx} (attempt {attempt+1}):", e)
                time.sleep(0.3)
        return p_idx, []

    raw_items = []
    with ThreadPoolExecutor(max_workers=5) as ex:
        page_results = sorted(ex.map(_fetch_page, range(5)), key=lambda x: x[0])
    for _, batch in page_results:
        if not batch:
            break
        raw_items.extend(batch)
        if len(batch) < 100:
            break

    products = []
    for item in raw_items:
        if exclude_spare_parts and is_spare_part(item):
            continue
        stock_obj = item.get('stock') if isinstance(item.get('stock'), dict) else {}
        stock_qty = stock_obj.get('stockLevel', 0) or 0
        stock_status = stock_obj.get('stockLevelStatus', '') or ''
        if in_stock_only:
            if stock_qty <= 0 or stock_status == 'outOfStock':
                continue

        p_code = item.get('code')
        p_name = item.get('name', p_code)
        price_obj = item.get('price') if isinstance(item.get('price'), dict) else {}
        p_price = price_obj.get('value', 0) or 0
        p_was_price = price_obj.get('wasPrice', p_price) or p_price
        
        # Dealer wholesale override
        if p_code and p_code.upper() in DEALER_MASTER_COSTS:
            p_price = DEALER_MASTER_COSTS[p_code.upper()]["cost"]
            p_was_price = DEALER_MASTER_COSTS[p_code.upper()]["suggested"]
        elif p_code == "Z053-0073":
            p_price = 100.0
            p_was_price = 100.0
        
        raw_img = ""
        all_imgs = extract_product_images(item)
        if p_code == "Z053-0073":
            for extra_u in Z053_0075_EXTRA_IMAGES:
                if extra_u not in all_imgs:
                    all_imgs.append(extra_u)

        if all_imgs:
            raw_img = all_imgs[0]
                
        store_obj = stock_obj.get('storestock') if isinstance(stock_obj.get('storestock'), dict) else {}
        products.append({
            "sku": p_code,
            "name": p_name,
            "cost_price": p_price,
            "was_price": p_was_price,
            "image": raw_img,
            "all_images": all_imgs,
            "brand": clean_brand_name(item.get('manufacturer'), p_code),
            "is_spare_part": is_spare_part(item),
            "stock": stock_qty,
            "stock_status": stock_status or 'outOfStock',
            "store_name": store_obj.get('storeName', 'คลังหลัก'),
            "ktw_url": f"https://shop.ktw.co.th/p/{p_code}"
        })

    if products:
        with _BESTSELLER_CACHE_LOCK:
            _BESTSELLER_CACHE[cache_key] = products
            _BESTSELLER_CACHE_EXPIRY[cache_key] = now + 900
            _BESTSELLER_CACHE.move_to_end(cache_key)
            while len(_BESTSELLER_CACHE) > _BESTSELLER_MAX_ENTRIES:
                old_k, _ = _BESTSELLER_CACHE.popitem(last=False)
                _BESTSELLER_CACHE_EXPIRY.pop(old_k, None)
    return products

_PRICE_CACHE = OrderedDict()
_PRICE_CACHE_EXPIRY = {}
_PRICE_CACHE_LOCK = threading.Lock()
_PRICE_TTL_SECONDS = 3600  # 1 hour cache for verified KTW dealer prices
_PRICE_MAX_ENTRIES = 400


def _set_price_cache(sku_up: str, val: float, was: float):
    with _PRICE_CACHE_LOCK:
        _PRICE_CACHE[sku_up] = (val, was)
        _PRICE_CACHE_EXPIRY[sku_up] = time.time() + _PRICE_TTL_SECONDS
        _PRICE_CACHE.move_to_end(sku_up)
        while len(_PRICE_CACHE) > _PRICE_MAX_ENTRIES:
            old_k, _ = _PRICE_CACHE.popitem(last=False)
            _PRICE_CACHE_EXPIRY.pop(old_k, None)


def _get_price_cache(sku_up: str):
    now = time.time()
    with _PRICE_CACHE_LOCK:
        if sku_up in _PRICE_CACHE and now < _PRICE_CACHE_EXPIRY.get(sku_up, 0):
            _PRICE_CACHE.move_to_end(sku_up)
            return _PRICE_CACHE[sku_up]
        if sku_up in _PRICE_CACHE:
            _PRICE_CACHE.pop(sku_up, None)
            _PRICE_CACHE_EXPIRY.pop(sku_up, None)
    return None


def _backfill_missing_prices(products):
    """When KTW /products/search omits price, backfill real dealer prices gently from /products/{sku}?fields=FULL with 1h price cache."""
    need_fetch = []
    for p in (products or []):
        sku = (p.get("sku") or "").strip()
        if not sku:
            continue
        if p.get("cost_price") and float(p.get("cost_price") or 0) > 0:
            continue
        up = sku.upper()
        cached_pr = _get_price_cache(up)
        if cached_pr is not None:
            c_val, w_val = cached_pr
            p["cost_price"] = c_val
            p["was_price"] = w_val
            continue
        need_fetch.append(p)

    if not need_fetch:
        return products

    get_token()
    # Probe 1 item first: if KTW's SAP ERP pricing server is currently returning price=None, skip remaining probes to keep catalog fast
    first_d = get_product_detail(need_fetch[0]["sku"])
    first_pr = (first_d or {}).get("price")
    if not (isinstance(first_pr, dict) and first_pr.get("value") and float(first_pr.get("value") or 0) > 0):
        return products

    val0 = float(first_pr["value"])
    was0 = float(first_pr.get("wasPrice") or val0)
    need_fetch[0]["cost_price"] = val0
    need_fetch[0]["was_price"] = was0
    _set_price_cache(need_fetch[0]["sku"].upper(), val0, was0)

    rest = need_fetch[1:]
    if not rest:
        return products

    def _fetch_one(prod_item):
        sku = prod_item["sku"]
        d = get_product_detail(sku)
        pr = (d or {}).get("price")
        if isinstance(pr, dict) and pr.get("value"):
            val = float(pr.get("value") or 0)
            if val > 0:
                was = float(pr.get("wasPrice") or val)
                prod_item["cost_price"] = val
                prod_item["was_price"] = was
                _set_price_cache(sku.upper(), val, was)

    with ThreadPoolExecutor(max_workers=2) as ex:
        list(ex.map(_fetch_one, rest))
    return products


def search_products(query="*", brand=None, in_stock_only=False, exclude_spare_parts=True, bestseller_only=False, page=0, page_size=20, exclude_listed_skus=None):
    headers = get_headers()
    
    clean_q = query.strip() if query and query.strip() != "*" else ""
    if brand:
        if clean_q:
            base_q = f"{brand} {clean_q}"
        else:
            base_q = f"{brand}"
    else:
        if clean_q:
            base_q = f"{clean_q}"
        else:
            base_q = ""

    if bestseller_only:
        final_query = f"{base_q if base_q else '*'}:bestseller"
        if in_stock_only:
            final_query += ":inStockFlag_boolean:true"
        all_bestsellers = _get_bestsellers_all(final_query, exclude_spare_parts, in_stock_only)
        if exclude_listed_skus:
            all_bestsellers = [p for p in all_bestsellers if p.get('sku') not in exclude_listed_skus]
        total_count = len(all_bestsellers)
        start_idx = page * page_size
        end_idx = start_idx + page_size
        page_items = [dict(p) for p in all_bestsellers[start_idx:end_idx]]
        _backfill_missing_prices(page_items)
        return {
            "total": total_count,
            "page": page,
            "page_size": page_size,
            "products": page_items
        }
    elif base_q:
        final_query = f"{base_q}:name-asc"
        if in_stock_only:
            final_query += ":inStockFlag_boolean:true"
    else:
        final_query = "*"

    multiplier = 1
    if exclude_spare_parts:
        multiplier += 2
    if in_stock_only:
        multiplier += 3

    fetch_size = min(page_size * multiplier, 100)
    url = f"{API_BASE}/products/search?query={urllib.parse.quote(final_query)}&pageSize={fetch_size}&currentPage={page}"
    try:
        r = _HTTP_SESSION.get(url, headers=headers, timeout=15)
        if r.status_code == 401:
            refresh_token()
            headers = get_headers()
            r = _HTTP_SESSION.get(url, headers=headers, timeout=15)

        if r.status_code == 200:
            data = r.json()
            products = []
            for item in data.get('products', []):
                p_code = item.get('code')
                if exclude_listed_skus and p_code in exclude_listed_skus:
                    continue

                # 1. Spare parts filter
                if exclude_spare_parts and is_spare_part(item):
                    continue

                # 2. Strict In-stock filter
                stock_obj = item.get('stock') if isinstance(item.get('stock'), dict) else {}
                stock_qty = stock_obj.get('stockLevel', 0) or 0
                stock_status = stock_obj.get('stockLevelStatus', '') or ''
                if in_stock_only:
                    if stock_qty <= 0 or stock_status == 'outOfStock':
                        continue

                p_code = item.get('code')
                p_name = item.get('name', p_code)
                price_obj = item.get('price') if isinstance(item.get('price'), dict) else {}
                p_price = price_obj.get('value', 0) or 0
                p_was_price = price_obj.get('wasPrice', p_price) or p_price

                # Dealer wholesale override
                if p_code and p_code.upper() in DEALER_MASTER_COSTS:
                    p_price = DEALER_MASTER_COSTS[p_code.upper()]["cost"]
                    p_was_price = DEALER_MASTER_COSTS[p_code.upper()]["suggested"]
                elif p_code == "Z053-0073":
                    p_price = 100.0
                    p_was_price = 100.0
                
                # Image (deduplicated by filename so 4 format sizes of the same angle never duplicate)
                raw_img = ""
                all_imgs = extract_product_images(item)
                if p_code == "Z053-0073":
                    for extra_u in Z053_0075_EXTRA_IMAGES:
                        if extra_u not in all_imgs:
                            all_imgs.append(extra_u)

                if all_imgs:
                    raw_img = all_imgs[0]
                        
                store_obj = stock_obj.get('storestock') if isinstance(stock_obj.get('storestock'), dict) else {}
                products.append({
                    "sku": p_code,
                    "name": p_name,
                    "cost_price": p_price,
                    "was_price": p_was_price,
                    "image": raw_img,
                    "all_images": all_imgs,
                    "brand": clean_brand_name(item.get('manufacturer'), p_code),
                    "is_spare_part": is_spare_part(item),
                    "stock": stock_qty,
                    "stock_status": stock_status or 'outOfStock',
                    "store_name": store_obj.get('storeName', 'คลังหลัก'),
                    "ktw_url": f"https://shop.ktw.co.th/p/{p_code}"
                })
                if len(products) >= page_size:
                    break
                
            total_count = data.get('pagination', {}).get('totalResults', 0)
            if (in_stock_only or exclude_spare_parts) and page == 0 and len(products) == 0:
                total_count = 0
                
            _backfill_missing_prices(products)
            return {
                "total": total_count,
                "page": page,
                "page_size": page_size,
                "products": products
            }
    except Exception as e:
        print("Search error:", e)
        
    return {"total": 0, "page": page, "page_size": page_size, "products": []}

def extract_product_images(detail):
    """
    Extracts all high-res distinct angle images and promo/spec sheets from KTW product detail.
    Deduplicates by filename, prioritizes superZoom > zoom > dataSheets > product,
    and sorts naturally (primary / -1.jpg first, numbered angles in order, then promo/spec sheets).
    """
    if not detail:
        return []
        
    candidates = {}

    # 1. From detail['images'] (GALLERY & PRIMARY images across formats)
    for im in detail.get('images', []):
        u = im.get('url', '').replace('/ktwcommercewebservices/v2', '')
        if not u or not u.lower().endswith(('.jpg', '.jpeg', '.png', '.webp')) or 'vdo' in u.lower():
            continue
        fmt = im.get('format', '').lower()
        score = 10
        if fmt == 'superzoom': score = 100
        elif fmt == 'zoom': score = 80
        elif fmt == 'product': score = 50
        elif fmt == 'thumbnail': score = 20

        is_primary = (im.get('imageType') == 'PRIMARY')
        fn = u.split('/')[-1].lower()

        if fn not in candidates or score > candidates[fn]['score']:
            candidates[fn] = {
                'score': score,
                'url': f"https://shop.ktw.co.th{u}",
                'is_primary': is_primary or candidates.get(fn, {}).get('is_primary', False),
                'fn': fn
            }

    # 2. From detail['dataSheets'] (high-res specification sheets and alternate angles)
    for ds in detail.get('dataSheets', []):
        u = ds.get('url', '').replace('/ktwcommercewebservices/v2', '')
        if not u or not u.lower().endswith(('.jpg', '.jpeg', '.png', '.webp')) or 'vdo' in u.lower():
            continue
        fn = u.split('/')[-1].lower()
        score = 70  # dataSheets are usually 1200x1200
        if fn not in candidates or score > candidates[fn]['score']:
            candidates[fn] = {
                'score': score,
                'url': f"https://shop.ktw.co.th{u}",
                'is_primary': candidates.get(fn, {}).get('is_primary', False),
                'fn': fn,
                'size': 0
            }

    # 3. From detail['media'] (SAP-L01, SAP-ZL1 - full gallery angles and brochure/Nprice sheets)
    for m in detail.get('media', []):
        u = m.get('url', '').replace('/ktwcommercewebservices/v2', '')
        mime = m.get('mime') or ''
        code = m.get('code') or ''
        if not (mime.startswith('image/') or u.lower().endswith(('.jpg', '.jpeg', '.png', '.webp'))):
            continue
        if 'vdo' in u.lower() or 'vdo' in code.lower():
            continue
        size = int(m.get('size') or 0)
        fn = u.split('/')[-1].lower()
        # Higher file size = higher resolution angle photo
        score = min(95, 30 + int(size / 5000))
        if fn not in candidates or size > candidates[fn].get('size', 0) or score > candidates[fn]['score']:
            candidates[fn] = {
                'score': score,
                'url': f"https://shop.ktw.co.th{u}",
                'is_primary': candidates.get(fn, {}).get('is_primary', False),
                'fn': fn,
                'size': size
            }

    # Fallback if no images collected
    if not candidates:
        fallback = []
        for im in detail.get('images', []):
            u = im.get('url', '').replace('/ktwcommercewebservices/v2', '')
            if u:
                full_u = f"https://shop.ktw.co.th{u}"
                if full_u not in fallback:
                    fallback.append(full_u)
        return fallback

    # Natural sorting:
    # Primary / Cover (-1.jpg or un-suffixed) first -> numbered angles (-2, -3, ...) -> promo/specs (-Nprice, -last, etc.)
    def sort_key(item):
        fn = item['fn']
        is_pri = item['is_primary']
        m = re.search(r'[-_](\d+)\.(jpg|jpeg|png|webp)$', fn, re.IGNORECASE)
        num = int(m.group(1)) if m else None

        # Primary image (usually #1 or marked PRIMARY)
        if is_pri and (num == 1 or num is None):
            return (0, 0, fn)
        # Numbered angle images
        if num is not None:
            return (1, num, fn)
        # Base SKU photo without suffixes (e.g. -MAKITA-M011-M6501B.jpg)
        if not any(k in fn for k in ['nprice', 'last', 'spec', 'dim', 'promo']):
            return (1, 0, fn)
        # Promo / Nprice / last sheets
        return (2, 999, fn)

    sorted_items = sorted(candidates.values(), key=sort_key)
    return [x['url'] for x in sorted_items]

_DETAIL_CACHE = OrderedDict()
_DETAIL_CACHE_EXPIRY = {}
_DETAIL_CACHE_LOCK = threading.Lock()
_DETAIL_TTL_SECONDS = 600  # 10 minutes fast cache
_DETAIL_MAX_ENTRIES = 150


def get_cached_product_detail(sku):
    """Returns cached KTW product detail without making any network call."""
    if not sku:
        return None
    cache_key = f"{str(sku).strip().upper()}_False"
    now = time.time()
    with _DETAIL_CACHE_LOCK:
        if cache_key in _DETAIL_CACHE and now < _DETAIL_CACHE_EXPIRY.get(cache_key, 0):
            _DETAIL_CACHE.move_to_end(cache_key)
            return _DETAIL_CACHE[cache_key]
    return None


def get_product_detail(sku, is_subfetch=False, force_refresh=False):
    if not sku:
        return None
    cache_key = f"{str(sku).strip().upper()}_{bool(is_subfetch)}"
    now = time.time()
    if not force_refresh:
        with _DETAIL_CACHE_LOCK:
            if cache_key in _DETAIL_CACHE and now < _DETAIL_CACHE_EXPIRY.get(cache_key, 0):
                _DETAIL_CACHE.move_to_end(cache_key)
                return _DETAIL_CACHE[cache_key]

    headers = get_headers()
    url = f"{API_BASE}/products/{urllib.parse.quote(str(sku).strip())}?fields=FULL"
    try:
        r = _HTTP_SESSION.get(url, headers=headers, timeout=15)
        if r.status_code == 401:
            refresh_token()
            headers = get_headers()
            r = _HTTP_SESSION.get(url, headers=headers, timeout=15)
        if r.status_code == 200:
            data = r.json()
            data["ktw_url"] = f"https://shop.ktw.co.th/p/{sku}"

            # Dealer wholesale override (ร้าน พรเจริญ) with dynamic live price increase tracking
            raw_p = data.get("price")
            raw_val = float(raw_p.get("value", 0.0)) if (raw_p and isinstance(raw_p, dict) and raw_p.get("value")) else 0.0

            clean_up = sku.upper()
            if clean_up in DEALER_MASTER_COSTS:
                m_info = DEALER_MASTER_COSTS[clean_up]
                cost = m_info["cost"]
                sugg = m_info["suggested"]
                base_ktw = m_info.get("base_ktw", 0.0)

                # If KTW raised their website price above baseline, scale dealer cost up automatically
                if raw_val > 0 and base_ktw > 0 and raw_val > base_ktw:
                    scale = raw_val / base_ktw
                    cost = round(m_info["cost"] * scale, 2)
                    sugg = round(m_info["suggested"] * scale, 2)

                data["price"] = {"currencyIso": "THB", "value": cost, "wasPrice": sugg}

            # Special condition for Z053-0073:
            # 1. 10 rolls @ 10 THB/roll -> cost is 100 THB/pack (10x10)
            # 2. Merge images with Z053-0075
            if sku.upper() == "Z053-0073":
                if not isinstance(data.get("price"), dict):
                    data["price"] = {"currencyIso": "THB", "value": 100.0, "wasPrice": 100.0}
                else:
                    data["price"]["value"] = 100.0
                    data["price"]["wasPrice"] = 100.0
                if not is_subfetch:
                    try:
                        d75 = get_product_detail("Z053-0075", is_subfetch=True, force_refresh=force_refresh)
                        if d75:
                            existing_urls = {im.get('url') for im in data.get('images', [])}
                            for im in d75.get('images', []):
                                if im.get('url') not in existing_urls:
                                    data.setdefault('images', []).append(im)
                                    existing_urls.add(im.get('url'))
                            existing_ds = {ds.get('url') for ds in data.get('dataSheets', [])}
                            for ds in d75.get('dataSheets', []):
                                if ds.get('url') not in existing_ds:
                                    data.setdefault('dataSheets', []).append(ds)
                                    existing_ds.add(ds.get('url'))
                    except Exception as e_merge:
                        print("Error merging Z053-0075 images into Z053-0073:", e_merge)

            has_valid_price = isinstance(data.get("price"), dict) and float(data["price"].get("value") or 0) > 0
            if has_valid_price:
                pv = float(data["price"]["value"])
                pw = float(data["price"].get("wasPrice") or pv)
                _set_price_cache(sku.upper(), pv, pw)
            with _DETAIL_CACHE_LOCK:
                _DETAIL_CACHE[cache_key] = data
                # Short TTL (15s) if KTW temporarily omitted price so next load retries cleanly
                _DETAIL_CACHE_EXPIRY[cache_key] = time.time() + (_DETAIL_TTL_SECONDS if has_valid_price else 15)
                _DETAIL_CACHE.move_to_end(cache_key)
                while len(_DETAIL_CACHE) > _DETAIL_MAX_ENTRIES:
                    old_k, _ = _DETAIL_CACHE.popitem(last=False)
                    _DETAIL_CACHE_EXPIRY.pop(old_k, None)
            return data
    except Exception as e:
        print(f"Error fetching detail {sku}:", e)
    return None

def prefetch_product_details(skus, force_refresh=False):
    """Fetches product details for a list of SKUs concurrently using ThreadPoolExecutor."""
    unique_skus = [s for s in dict.fromkeys(skus) if s]
    if not unique_skus:
        return {}
    get_token()
    results = {}
    with ThreadPoolExecutor(max_workers=min(len(unique_skus), 8)) as ex:
        fut_map = {ex.submit(get_product_detail, s, False, force_refresh): s for s in unique_skus}
        for fut, s in fut_map.items():
            try:
                results[s] = fut.result()
            except Exception:
                results[s] = None
    return results

def clean_brand_name(manufacturer_str, sku=""):
    """
    Extracts authentic brand name directly from KTW manufacturer field.
    e.g. 'POLO (WASHERS)/โปโล(เครื่องฉีดน้ำ)' -> 'POLO'
         '3M/3 เอ็ม' -> '3M'
         'MAKITA/มากีต้า' -> 'MAKITA'
    """
    if manufacturer_str:
        eng_part = str(manufacturer_str).split('/')[0].strip()
        clean = re.sub(r'\(.*?\)', '', eng_part).strip().upper()
        if clean:
            return clean

    # Heuristic fallback if manufacturer is not provided in response
    sku_u = (sku or "").strip().upper()
    if sku_u.startswith("PARENT_"):
        sku_u = sku_u[7:]
    if sku_u.startswith(('KT-J', 'J0')):
        return 'JASIC'
    if sku_u.startswith(('DC-', 'D0')):
        return 'DONG CHENG'
    if sku_u.startswith('Z'):
        return '3M'
    elif sku_u.startswith('P'):
        return 'POLO'
    elif sku_u.startswith(('M011-', 'M316-', 'MT-', 'MK-', 'M')):
        return 'MAKITA'
    elif sku_u.startswith('K'):
        return 'KARCHER'
    elif sku_u.startswith('I'):
        return 'INGCO'
    elif sku_u.startswith('D'):
        return 'DONG CHENG'
    elif sku_u.startswith('F'):
        return 'FORCE'
    elif sku_u.startswith('N'):
        return 'NACHI'
    elif sku_u.startswith('V'):
        return 'VALU'
    return ''

def detect_brand_from_sku(sku):
    return clean_brand_name(None, sku)

