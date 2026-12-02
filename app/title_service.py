import os
import json
import io
import re
import time
from typing import Dict, Optional, List
from app.storage_service import save_json_store, get_store_lock, load_json_store

DATA_DIR = "app/data"
TITLES_FILE = os.path.join(DATA_DIR, "shopee_custom_titles.json")
LISTED_FILE = os.path.join(DATA_DIR, "listed_products.json")
CART_FILE = os.path.join(DATA_DIR, "cart.json")
CUST_FILE = os.path.join(DATA_DIR, "cover_customizations.json")

os.makedirs(DATA_DIR, exist_ok=True)


def _store_key_for_shop(sku: str, shop_id: str = "shop_1") -> str:
    clean_sku = (sku or "").strip()
    sid = (shop_id or "shop_1").strip() or "shop_1"
    # Backward compatible with existing shop_1 records stored directly by SKU on Neon
    if sid == "shop_1":
        return clean_sku
    return f"{sid}::{clean_sku}"


def _load_titles(raise_on_corrupt: bool = False) -> Dict[str, dict]:
    data = load_json_store("shopee_custom_titles.json", default=dict, raise_on_corrupt=raise_on_corrupt)
    return data if isinstance(data, dict) else {}


def _save_titles(data: Dict[str, dict]) -> bool:
    return save_json_store("shopee_custom_titles.json", data)


def get_custom_shopee_title(sku: str, raw_ktw_name: str = "", shop_id: str = "shop_1") -> Optional[str]:
    if not sku:
        return None
    db = _load_titles()
    clean_sku = sku.strip()
    raw_clean = (raw_ktw_name or "").strip()
    sid = (shop_id or "shop_1").strip() or "shop_1"
    target_key = _store_key_for_shop(clean_sku, sid)

    entry = db.get(target_key)
    if not isinstance(entry, dict):
        target_low = target_key.lower()
        for k, v in db.items():
            if k.lower() == target_low and isinstance(v, dict):
                entry = v
                break
    if isinstance(entry, dict):
        t = str(entry.get("title") or "").strip()
        if t and t != clean_sku and (not raw_clean or t != raw_clean):
            return t
    return None


def get_custom_shopee_entry(sku: str, shop_id: str = "shop_1") -> Optional[dict]:
    if not sku:
        return None
    db = _load_titles()
    target_key = _store_key_for_shop(sku.strip(), shop_id)
    entry = db.get(target_key)
    if isinstance(entry, dict):
        return entry
    target_low = target_key.lower()
    for k, v in db.items():
        if k.lower() == target_low and isinstance(v, dict):
            return v
    return None


def get_all_custom_shopee_titles(shop_id: Optional[str] = None) -> Dict[str, dict]:
    db = _load_titles()
    if not shop_id:
        return db
    sid = shop_id.strip() or "shop_1"
    if sid == "shop_1":
        return {k: v for k, v in db.items() if "::" not in k}
    prefix = f"{sid}::"
    return {k[len(prefix):]: v for k, v in db.items() if k.startswith(prefix)}


def _sync_title_across_stores(
    clean_sku: str,
    new_title: str,
    has_custom: bool,
    shop_id: str = "shop_1",
    clear_cover_title: bool = False,
):
    sku_low = clean_sku.lower()
    target_sid = (shop_id or "shop_1").strip() or "shop_1"

    # 1. Sync into listed_products.json
    try:
        with get_store_lock("listed_products.json"):
            listed = load_json_store("listed_products.json", default=dict, raise_on_corrupt=True)
            if isinstance(listed, dict):
                updated = False
                shop_items = listed.get(target_sid)
                if isinstance(shop_items, dict):
                    for k_sku, it in shop_items.items():
                        if k_sku.strip().lower() == sku_low and isinstance(it, dict):
                            old_n = (it.get("ktw_name") or it.get("name") or "").strip()
                            if old_n and not old_n.startswith("[") and not it.get("ktw_name"):
                                it["ktw_name"] = old_n
                            it["shopee_title"] = new_title
                            it["has_custom_seo_title"] = has_custom
                            updated = True
                if updated:
                    save_json_store("listed_products.json", listed)
    except Exception as e:
        print("Error syncing title to listed_products.json:", e)

    # 2. Sync into cart.json
    try:
        with get_store_lock("cart.json"):
            cart_data = load_json_store("cart.json", default=dict, raise_on_corrupt=True)
            if isinstance(cart_data, dict):
                c_updated = False
                shop_cart = cart_data.get(target_sid)
                if isinstance(shop_cart, list):
                    for it in shop_cart:
                        if isinstance(it, dict) and (it.get("sku") or "").strip().lower() == sku_low:
                            if it.get("shopee_title") != new_title or it.get("has_custom_seo_title") != has_custom:
                                it["shopee_title"] = new_title
                                it["has_custom_seo_title"] = has_custom
                                c_updated = True
                if c_updated:
                    save_json_store("cart.json", cart_data)
    except Exception as e:
        print("Error syncing title to cart.json:", e)

    # 3. Sync into cover_customizations.json
    try:
        with get_store_lock("cover_customizations.json"):
            cust_data = load_json_store("cover_customizations.json", default=dict, raise_on_corrupt=True)
            if isinstance(cust_data, dict):
                cust_key = clean_sku
                for existing_k in cust_data.keys():
                    if existing_k.strip().lower() == sku_low:
                        cust_key = existing_k
                        break
                if clear_cover_title:
                    if cust_key in cust_data and isinstance(cust_data[cust_key], dict):
                        if "shopee_title" in cust_data[cust_key]:
                            cust_data[cust_key].pop("shopee_title", None)
                            save_json_store("cover_customizations.json", cust_data)
                else:
                    if cust_key not in cust_data or not isinstance(cust_data.get(cust_key), dict):
                        cust_data[cust_key] = {}
                    if cust_data[cust_key].get("shopee_title") != new_title:
                        cust_data[cust_key]["shopee_title"] = new_title
                        cust_data[cust_key]["updated_at"] = int(time.time())
                        save_json_store("cover_customizations.json", cust_data)
    except Exception as e:
        print("Error syncing title to cover_customizations.json:", e)


def delete_custom_shopee_title(sku: str, shop_id: str = "shop_1") -> Optional[str]:
    """Removes custom override for SKU and restores the system's recommended SEO title everywhere."""
    if not sku:
        return None
    clean_sku = sku.strip()
    sid = (shop_id or "shop_1").strip() or "shop_1"
    target_key = _store_key_for_shop(clean_sku, sid)

    with get_store_lock("shopee_custom_titles.json"):
        db = _load_titles(raise_on_corrupt=True)
        keys_to_remove = [k for k in db.keys() if k.lower() == target_key.lower()]
        for k in keys_to_remove:
            del db[k]
        if keys_to_remove:
            _save_titles(db)

    from app.seo_service import build_recommended_seo_title_from_detail
    from app.ktw_service import get_cached_product_detail

    det = get_cached_product_detail(clean_sku)
    raw_n = ""
    brand = ""
    try:
        listed = load_json_store("listed_products.json", default=dict)
        shop_items = listed.get(sid, {}) if isinstance(listed, dict) else {}
        for k_sku, it in shop_items.items():
            if k_sku.strip().lower() == clean_sku.lower() and isinstance(it, dict):
                raw_n = it.get("ktw_name") or it.get("name") or ""
                brand = it.get("brand") or ""
                break
    except Exception as e:
        print("Error reading listed_products for recommended title:", e)

    if not raw_n:
        try:
            cart_data = load_json_store("cart.json", default=dict)
            for it in (cart_data.get(sid, []) if isinstance(cart_data, dict) else []):
                if isinstance(it, dict) and (it.get("sku") or "").strip().lower() == clean_sku.lower():
                    raw_n = it.get("ktw_name") or it.get("name") or ""
                    brand = brand or it.get("brand") or ""
                    break
        except Exception as e:
            print("Error reading cart for recommended title:", e)

    recommended_title = build_recommended_seo_title_from_detail(
        clean_sku, detail=det, brand=brand, raw_name=raw_n or clean_sku, is_variation_group=False
    )

    _sync_title_across_stores(
        clean_sku, recommended_title, has_custom=False, shop_id=sid, clear_cover_title=True
    )
    return recommended_title


def save_custom_shopee_title(
    sku: str,
    title: str,
    source: str = "manual",
    shop_id: str = "shop_1",
) -> bool:
    if not sku or not title or not title.strip():
        return False
    clean_sku = sku.strip()
    clean_title = title.strip()[:120]
    sid = (shop_id or "shop_1").strip() or "shop_1"
    target_key = _store_key_for_shop(clean_sku, sid)

    # Check if clean_title is merely the raw KTW catalog name or identical to system recommended title
    raw_ktw_name = ""
    brand_val = ""
    try:
        listed_check = load_json_store("listed_products.json", default=dict)
        if isinstance(listed_check, dict):
            shop_items = listed_check.get(sid, {})
            if isinstance(shop_items, dict):
                for k_sku, it_c in shop_items.items():
                    if k_sku.strip().lower() == clean_sku.lower() and isinstance(it_c, dict):
                        raw_ktw_name = (it_c.get("ktw_name") or it_c.get("name") or "").strip()
                        brand_val = (it_c.get("brand") or "").strip()
                        break
    except Exception as e:
        print("Error reading listed_products in save_custom_shopee_title:", e)

    # Never overwrite custom SEO title with the raw KTW catalog short name
    if raw_ktw_name and clean_title == raw_ktw_name and source != "manual_lock":
        return False

    from app.seo_service import build_recommended_seo_title_from_detail
    from app.ktw_service import get_cached_product_detail

    det = get_cached_product_detail(clean_sku)
    rec_title = (
        build_recommended_seo_title_from_detail(
            clean_sku, detail=det, brand=brand_val, raw_name=raw_ktw_name, is_variation_group=False
        )
        if raw_ktw_name
        else ""
    )

    is_custom = True
    with get_store_lock("shopee_custom_titles.json"):
        db = _load_titles(raise_on_corrupt=True)
        if rec_title and clean_title == rec_title and source != "manual_lock":
            is_custom = False
            keys_to_remove = [k for k in db.keys() if k.lower() == target_key.lower()]
            for k in keys_to_remove:
                del db[k]
            if keys_to_remove:
                _save_titles(db)
        else:
            db[target_key] = {
                "title": clean_title,
                "source": source,
                "shop_id": sid,
                "updated_at": int(time.time()),
            }
            _save_titles(db)

    _sync_title_across_stores(
        clean_sku, clean_title, has_custom=is_custom, shop_id=sid, clear_cover_title=not is_custom
    )
    return True


_SHOPEE_META_ROW_PATTERNS = (
    "จำเป็นต้องกรอก", "ตัวเลือกเสริม", "โปรดป้อน", "et_title_", "ps_", "basic",
    "mandatory", "optional", "product_name", "parent_sku",
    "บังคับ", "ไม่บังคับ", "template_hash", "คำอธิบาย",
)


def import_shopee_titles_from_excel(file_bytes: bytes, filename: str = "", shop_id: str = "shop_1") -> dict:
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True, read_only=True)
    try:
        target_sheet = None
        header_row = None
        sku_col = None
        name_col = None

        # Scan all sheets (Shopee templates often have instructions on Sheet 1 and data on Sheet 2 "รูปแบบ")
        for sname in wb.sheetnames:
            ws = wb[sname]
            found_sku = None
            found_name = None
            found_row = None
            for r_idx, row in enumerate(ws.iter_rows(min_row=1, max_row=10, max_col=35, values_only=True), start=1):
                for c_idx, cell_val in enumerate(row, start=1):
                    v = str(cell_val or "").strip()
                    v_low = v.lower()
                    if any(k in v_low for k in ["ชื่อสินค้า", "product name", "item name"]):
                        found_name = c_idx
                    if any(k in v_low for k in ["parent sku", "sku หลัก", "เลขที่อ้างอิง sku", "รหัสสินค้า", "sku"]):
                        if not found_sku or "parent" in v_low or "หลัก" in v_low or "อ้างอิง" in v_low:
                            found_sku = c_idx
                if found_sku and found_name:
                    found_row = r_idx
                    break
            if found_sku and found_name:
                target_sheet = ws
                header_row = found_row
                sku_col = found_sku
                name_col = found_name
                break

        if not target_sheet or not sku_col or not name_col:
            return {
                "success": False,
                "error": "ไม่พบคอลัมน์ 'SKU' หรือ 'ชื่อสินค้า' ในไฟล์ Excel ของ Shopee ครับ กรุณาตรวจสอบไฟล์อีกครั้ง",
            }

        imported_items: List[dict] = []
        max_col_needed = max(sku_col, name_col)
        for row in target_sheet.iter_rows(min_row=header_row + 1, max_col=max_col_needed, values_only=True):
            raw_sku = row[sku_col - 1] if len(row) >= sku_col else None
            raw_name = row[name_col - 1] if len(row) >= name_col else None
            if not raw_sku or not raw_name:
                continue
            s_sku = str(raw_sku).strip()
            s_name = str(raw_name).strip()
            if s_sku.upper().startswith("PARENT_"):
                s_sku = s_sku[7:].strip()
            s_sku_low = s_sku.lower()
            s_name_low = s_name.lower()
            # Skip Shopee rows 4-6 metadata/instructions (จำเป็นต้องกรอก / ตัวเลือกเสริม / template hash)
            if (
                any(p in s_sku_low or p in s_name_low for p in _SHOPEE_META_ROW_PATTERNS)
                or re.fullmatch(r"[a-f0-9]{20,}", s_sku_low)
                or len(s_sku) < 2
                or len(s_name) < 3
                or " " in s_sku
            ):
                continue
            imported_items.append({"sku": s_sku, "title": s_name[:120]})
    finally:
        wb.close()

    if not imported_items:
        return {"success": True, "updated_count": 0, "items": []}

    # Batch-update all 4 stores ONCE instead of 4*N Neon TLS round-trips!
    sid = (shop_id or "shop_1").strip() or "shop_1"
    now_ts = int(time.time())
    sku_to_title = {it["sku"]: it["title"] for it in imported_items}
    low_to_title = {k.lower(): v for k, v in sku_to_title.items()}

    with get_store_lock("shopee_custom_titles.json"):
        db = _load_titles(raise_on_corrupt=True)
        for s_sku, s_name in sku_to_title.items():
            db[_store_key_for_shop(s_sku, sid)] = {
                "title": s_name,
                "source": "shopee_excel_import",
                "shop_id": sid,
                "updated_at": now_ts,
            }
        _save_titles(db)

    try:
        with get_store_lock("listed_products.json"):
            listed = load_json_store("listed_products.json", default=dict, raise_on_corrupt=True)
            shop_items = listed.get(sid) if isinstance(listed, dict) else None
            if isinstance(shop_items, dict):
                l_changed = False
                for k_sku, it in shop_items.items():
                    t_new = low_to_title.get(k_sku.strip().lower())
                    if t_new and isinstance(it, dict):
                        it["shopee_title"] = t_new
                        it["has_custom_seo_title"] = True
                        l_changed = True
                if l_changed:
                    save_json_store("listed_products.json", listed)
    except Exception as e:
        print("Error batch-syncing imported titles to listed_products.json:", e)

    try:
        with get_store_lock("cart.json"):
            cart_data = load_json_store("cart.json", default=dict, raise_on_corrupt=True)
            shop_cart = cart_data.get(sid) if isinstance(cart_data, dict) else None
            if isinstance(shop_cart, list):
                c_changed = False
                for it in shop_cart:
                    if isinstance(it, dict):
                        t_new = low_to_title.get((it.get("sku") or "").strip().lower())
                        if t_new:
                            it["shopee_title"] = t_new
                            it["has_custom_seo_title"] = True
                            c_changed = True
                if c_changed:
                    save_json_store("cart.json", cart_data)
    except Exception as e:
        print("Error batch-syncing imported titles to cart.json:", e)

    try:
        with get_store_lock("cover_customizations.json"):
            cust_data = load_json_store("cover_customizations.json", default=dict, raise_on_corrupt=True)
            if isinstance(cust_data, dict):
                cc_changed = False
                for s_sku, s_name in sku_to_title.items():
                    if s_sku in cust_data and isinstance(cust_data[s_sku], dict):
                        cust_data[s_sku]["shopee_title"] = s_name
                        cust_data[s_sku]["updated_at"] = now_ts
                        cc_changed = True
                if cc_changed:
                    save_json_store("cover_customizations.json", cust_data)
    except Exception as e:
        print("Error batch-syncing imported titles to cover_customizations.json:", e)

    return {
        "success": True,
        "updated_count": len(imported_items),
        "items": imported_items[:50],
    }
