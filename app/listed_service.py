import os
import json
import time
from typing import Dict, List, Optional
from datetime import datetime
from app.shop_service import get_shop, calculate_shop_price, generate_shop_title

DATA_DIR = "app/data"
DATA_FILE = os.path.join(DATA_DIR, "listed_products.json")

os.makedirs(DATA_DIR, exist_ok=True)

def _init_storage():
    if not os.path.exists(DATA_FILE):
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump({"shop_1": {}, "shop_2": {}}, f, ensure_ascii=False, indent=2)

_init_storage()

_LAST_STOCK_REFRESH = 0
_STOCK_REFRESH_INTERVAL = 30  # refresh live warehouse stock every 30s

def _read_all_raw(raise_on_corrupt: bool = False) -> Dict[str, Dict[str, dict]]:
    """
    Reads the persistent JSON and ensures it is structured as:
    {
      "shop_1": { "SKU": {...} },
      "shop_2": { "SKU": {...} }
    }
    Automatically migrates legacy single-shop format.
    """
    from app.storage_service import load_json_store, get_store_lock
    with get_store_lock("listed_products.json"):
        data = load_json_store(
            "listed_products.json",
            default=lambda: {"shop_1": {}, "shop_2": {}},
            raise_on_corrupt=raise_on_corrupt,
        )
        if data and isinstance(data, dict):
            first_key = next(iter(data.keys()))
            if not first_key.startswith("shop_"):
                migrated = {"shop_1": data, "shop_2": {}}
                _write_all_raw(migrated)
                return migrated
            if "shop_1" not in data:
                data["shop_1"] = {}
            if "shop_2" not in data:
                data["shop_2"] = {}
            return data
    return {"shop_1": {}, "shop_2": {}}

def _write_all_raw(data: Dict[str, Dict[str, dict]]):
    from app.storage_service import save_json_store
    save_json_store("listed_products.json", data)

import threading

_SYNC_IN_PROGRESS = False
_SYNC_LOCK = threading.Lock()

def _enrich_listed_item(item: dict) -> dict:
    """Computes live net profit, margin percentage, stock alerts, and margin alerts using the shop's configured fee_rate."""
    shop = get_shop(item.get("shop_id") or "shop_1")
    fee_rate = float(shop.get("fee_rate", 0.28))
    min_profit_cfg = float(shop.get("min_profit", 30.0))
    price = float(item.get("price") or 0.0)
    cost = float(item.get("cost_price") or 0.0)
    stock = int(item.get("stock") or 0)
    net_after_fee = round(price * max(0.0, 1.0 - fee_rate), 2)
    net_profit = round(net_after_fee - cost, 2) if cost > 0 else 0.0
    margin_pct = round((net_profit / cost) * 100.0, 1) if cost > 0 else 0.0

    item["net_profit"] = net_profit
    item["margin_pct"] = margin_pct
    if stock <= 0:
        item["stock_alert"] = "out_of_stock"
    elif stock <= 5:
        item["stock_alert"] = "low_stock"
    else:
        item["stock_alert"] = "ok"

    if cost > 0 and net_profit <= 0:
        item["margin_alert"] = "loss"
    elif cost > 0 and (net_profit < min_profit_cfg or margin_pct < 7.0):
        item["margin_alert"] = "low"
    else:
        item["margin_alert"] = "ok"
    return item

def _sync_live_ktw_stock_and_cost(force_refresh: bool = False):
    global _LAST_STOCK_REFRESH, _SYNC_IN_PROGRESS
    with _SYNC_LOCK:
        if _SYNC_IN_PROGRESS:
            return
        _SYNC_IN_PROGRESS = True
        _LAST_STOCK_REFRESH = time.time()

    try:
        from app.ktw_service import get_product_detail, clean_brand_name, extract_product_images
        from app.storage_service import get_store_lock
        from concurrent.futures import ThreadPoolExecutor

        raw_data = _read_all_raw()
        all_skus = set()
        for s_id, s_items in raw_data.items():
            if isinstance(s_items, dict):
                all_skus.update(s_items.keys())
        if not all_skus:
            return

        def _fetch_live(sku):
            try:
                return sku, get_product_detail(sku, force_refresh=force_refresh)
            except Exception:
                return sku, None

        with ThreadPoolExecutor(max_workers=min(max(len(all_skus), 1), 8)) as executor:
            results = list(executor.map(_fetch_live, list(all_skus)))

        live_results = {s: d for s, d in results if d}
        if not live_results:
            return

        # Re-read latest raw_data under lock before writing to avoid overwriting concurrent edits
        with get_store_lock("listed_products.json"):
            raw_data = _read_all_raw(raise_on_corrupt=True)
            needs_save = False
            for s_id, s_items in raw_data.items():
                if not isinstance(s_items, dict):
                    continue
                for sku, item in s_items.items():
                    detail = live_results.get(sku)
                    if not detail or not isinstance(item, dict):
                        continue
                    if not item.get("image_url") or item.get("brand") == "OTHER" or item.get("name") == sku:
                        item["name"] = detail.get("name") or item.get("name") or sku
                        item["brand"] = clean_brand_name(detail.get("manufacturer"), sku) or item.get("brand") or "OTHER"
                        imgs = extract_product_images(detail)
                        item["image_url"] = imgs[0] if imgs else item.get("image_url", "")
                        needs_save = True
                    stock_obj = detail.get("stock") if isinstance(detail.get("stock"), dict) else {}
                    live_stock = stock_obj.get("stockLevel")
                    if live_stock is not None and item.get("stock") != live_stock:
                        item["stock"] = live_stock
                        needs_save = True
                    price_obj = detail.get("price") if isinstance(detail.get("price"), dict) else {}
                    live_cost = price_obj.get("value")
                    if live_cost and float(live_cost) > 0:
                        target_cost = 100.0 if sku.upper() == "Z053-0073" else float(live_cost)
                        current_cost = float(item.get("cost_price", 0.0) or 0.0)
                        if abs(target_cost - current_cost) > 0.01 or current_cost <= 0:
                            item["cost_price"] = target_cost
                            needs_save = True

            if needs_save:
                _write_all_raw(raw_data)
    except Exception as e:
        print("Background KTW stock/cost sync error:", e)
    finally:
        with _SYNC_LOCK:
            _SYNC_IN_PROGRESS = False

def get_all_listed(shop_id: str = "shop_1", refresh_stock: bool = True, force_sync_blocking: bool = False) -> Dict[str, dict]:
    global _LAST_STOCK_REFRESH
    try:
        now = time.time()
        if force_sync_blocking:
            _sync_live_ktw_stock_and_cost(force_refresh=True)
        elif refresh_stock and (now - _LAST_STOCK_REFRESH > _STOCK_REFRESH_INTERVAL):
            threading.Thread(target=_sync_live_ktw_stock_and_cost, args=(False,), daemon=True).start()

        raw_data = _read_all_raw()
        items = raw_data.get(shop_id, {})
        from app.title_service import get_all_custom_shopee_titles
        from app.seo_service import build_recommended_seo_title_from_detail
        from app.ktw_service import get_cached_product_detail

        custom_titles_db = get_all_custom_shopee_titles(shop_id=shop_id)
        custom_titles_low = {k.strip().lower(): v for k, v in custom_titles_db.items() if isinstance(v, dict)}

        for sku, item in items.items():
            if not isinstance(item, dict):
                continue
            item["shop_id"] = item.get("shop_id") or shop_id
            if not item.get("ktw_url"):
                item["ktw_url"] = f"https://shop.ktw.co.th/p/{sku}"
            raw_ktw = (item.get("ktw_name") or item.get("name") or sku).strip()
            item["ktw_name"] = raw_ktw
            det_cached = get_cached_product_detail(sku)
            rec_seo = build_recommended_seo_title_from_detail(
                sku,
                detail=det_cached,
                brand=item.get("brand") or "",
                raw_name=raw_ktw,
                is_variation_group=False,
            )
            # If we don't have KTW detail cached in RAM yet, preserve a richer previously-computed SEO v3 recommended title
            # (NEVER preserve legacy v1/v2 bracketed "[BRAND ...]" titles — always upgrade those to SEO v3!)
            cached_rec = str(item.get("recommended_seo_title") or "").strip()
            if not det_cached and cached_rec and not cached_rec.startswith("[") and len(cached_rec) > len(rec_seo):
                rec_seo = cached_rec
            item["recommended_seo_title"] = rec_seo
            saved_entry = custom_titles_db.get(sku) or custom_titles_low.get(sku.strip().lower())
            saved_t = (saved_entry or {}).get("title") if isinstance(saved_entry, dict) else None
            if saved_t and saved_t.strip() != raw_ktw and saved_t.strip() != rec_seo:
                item["shopee_title"] = saved_t.strip()
                item["has_custom_seo_title"] = True
            else:
                item["shopee_title"] = rec_seo
                item["has_custom_seo_title"] = False
            _enrich_listed_item(item)
        return items
    except Exception as e:
        print(f"Error reading listed products for {shop_id}:", e)
        return {}

def get_listed_product(sku: str, shop_id: str = "shop_1") -> Optional[dict]:
    all_items = get_all_listed(shop_id=shop_id, refresh_stock=False)
    return all_items.get(sku)

def update_listed_product_price(sku: str, price: float, shop_id: str = "shop_1") -> Optional[dict]:
    from app.storage_service import get_store_lock, load_json_store, save_json_store
    clean_sku = sku.strip()
    new_price = round(float(price), 2)
    updated_item = None
    with get_store_lock("listed_products.json"):
        raw_data = _read_all_raw(raise_on_corrupt=True)
        items = raw_data.get(shop_id, {})
        if clean_sku in items:
            items[clean_sku]["price"] = new_price
            items[clean_sku]["updated_at"] = datetime.now().isoformat()
            _write_all_raw(raw_data)
            updated_item = _enrich_listed_item(dict(items[clean_sku]))

    # Single Source of Truth: also sync updated price into cart.json for this shop & SKU
    if updated_item is not None:
        try:
            with get_store_lock("cart.json"):
                cart_data = load_json_store("cart.json", default=dict, raise_on_corrupt=True)
                shop_cart = cart_data.get(shop_id) if isinstance(cart_data, dict) else None
                if isinstance(shop_cart, list):
                    c_changed = False
                    for it in shop_cart:
                        if isinstance(it, dict) and (it.get("sku") or "").strip().lower() == clean_sku.lower():
                            if float(it.get("price") or 0) != new_price:
                                it["price"] = new_price
                                c_changed = True
                    if c_changed:
                        save_json_store("cart.json", cart_data)
        except Exception as e_cart:
            print("Error syncing listed price to cart.json:", e_cart)
    return updated_item


def save_listed_product(
    sku: str, 
    shopee_url: str, 
    name: str = "", 
    brand: str = "", 
    price: float = 0.0, 
    image_url: str = "", 
    variation_name: Optional[str] = None,
    cost_price: Optional[float] = None,
    shop_id: str = "shop_1",
    group_id: Optional[str] = None,
    group_parent_title: Optional[str] = None,
) -> dict:
    from app.ktw_service import get_product_detail, clean_brand_name, extract_product_images, DEALER_MASTER_COSTS
    from app.storage_service import get_store_lock, load_json_store, save_json_store
    from app.seo_service import build_recommended_seo_title_from_detail
    
    clean_sku = sku.strip()
    clean_url = (shopee_url or "").strip()
    if clean_url and not clean_url.startswith("http://") and not clean_url.startswith("https://"):
        clean_url = "https://" + clean_url

    detail = None
    try:
        detail = get_product_detail(clean_sku)
    except Exception as e:
        print(f"Error fetching KTW detail for {clean_sku}:", e)

    with get_store_lock("listed_products.json"):
        raw_data = _read_all_raw(raise_on_corrupt=True)
        if shop_id not in raw_data:
            raw_data[shop_id] = {}
        items = raw_data[shop_id]
        existing = items.get(clean_sku, {})

        if detail:
            real_name = detail.get("name") or clean_sku
            real_brand = clean_brand_name(detail.get("manufacturer"), clean_sku)
            imgs = extract_product_images(detail)
            real_img = imgs[0] if imgs else ""
            price_obj = detail.get("price") if isinstance(detail.get("price"), dict) else {}
            stock_obj = detail.get("stock") if isinstance(detail.get("stock"), dict) else {}
            ktw_price = float(price_obj.get("value") or 0.0)
            stock_val = int(stock_obj.get("stockLevel") or 0)
            
            raw_ktw_name = real_name
            brand = brand or existing.get("brand") or real_brand
            is_unreliable_img = (
                not image_url
                or str(image_url).startswith("data:")
                or "shopee" in str(image_url).lower()
                or "susercontent" in str(image_url).lower()
            )
            if is_unreliable_img:
                image_url = real_img or existing.get("image_url") or image_url
            else:
                image_url = image_url or existing.get("image_url") or real_img
        else:
            raw_ktw_name = existing.get("ktw_name") or existing.get("name") or clean_sku
            ktw_price = 0.0
            stock_val = existing.get("stock", 0)

        # Determine accurate wholesale dealer cost (Single Source of Truth: DEALER_MASTER_COSTS + KTW live)
        master_entry = DEALER_MASTER_COSTS.get(clean_sku.upper())
        if cost_price is not None and float(cost_price) > 0:
            cost_val = float(cost_price)
        elif ktw_price > 0:
            cost_val = 100.0 if clean_sku.upper() == "Z053-0073" else ktw_price
        elif master_entry:
            cost_val = float(master_entry["cost"])
        elif existing.get("cost_price") and float(existing.get("cost_price", 0)) > 0:
            cost_val = float(existing.get("cost_price"))
        elif clean_sku.upper() == "Z053-0073":
            cost_val = 100.0
        else:
            cost_val = 0.0

        # Selling price logic: respect explicit price or existing price, never force auto recalculation
        final_price = float(price or 0.0)
        if final_price <= 0:
            final_price = float(existing.get("price", 0.0))
        if final_price <= 0:
            final_price = calculate_shop_price(cost_val, shop_id)
            
        now_str = datetime.now().isoformat()
        rec_seo_title = build_recommended_seo_title_from_detail(
            clean_sku, detail=detail, brand=brand or "", raw_name=raw_ktw_name, is_variation_group=False
        )
        submitted_title = (name or "").strip()

        # If user submitted a customized SEO title (different from raw KTW name and different from recommended default)
        is_custom_seo = bool(
            submitted_title and
            submitted_title != clean_sku and
            submitted_title != raw_ktw_name.strip() and
            submitted_title != rec_seo_title
        )
        active_shopee_title = submitted_title[:120] if is_custom_seo else rec_seo_title

        # Allow explicitly clearing variation_name when empty string "" is passed (None preserves existing)
        if variation_name is None:
            resolved_var = (existing.get("variation_name") or "").strip()
        else:
            resolved_var = variation_name.strip()

        resolved_group_id = (existing.get("group_id") or "") if group_id is None else str(group_id).strip()
        resolved_group_parent_title = (existing.get("group_parent_title") or "") if group_parent_title is None else str(group_parent_title).strip()
        
        item_data = {
            "sku": clean_sku,
            "shopee_url": clean_url or existing.get("shopee_url", ""),
            "variation_name": resolved_var,
            "group_id": resolved_group_id,
            "group_parent_title": resolved_group_parent_title,
            "name": raw_ktw_name or clean_sku,
            "ktw_name": raw_ktw_name or clean_sku,
            "shopee_title": active_shopee_title,
            "recommended_seo_title": rec_seo_title,
            "has_custom_seo_title": is_custom_seo,
            "brand": brand or "OTHER",
            "price": final_price,
            "image_url": image_url,
            "cost_price": cost_val,
            "stock": stock_val,
            "ktw_url": f"https://shop.ktw.co.th/p/{clean_sku}",
            "shop_id": shop_id,
            "created_at": existing.get("created_at", now_str),
            "updated_at": now_str
        }
        
        items[clean_sku] = item_data
        _write_all_raw(raw_data)

    # Sync updated price into cart.json for this shop
    if final_price > 0:
        try:
            with get_store_lock("cart.json"):
                cart_data = load_json_store("cart.json", default=dict, raise_on_corrupt=True)
                shop_cart = cart_data.get(shop_id) if isinstance(cart_data, dict) else None
                if isinstance(shop_cart, list):
                    c_changed = False
                    for it in shop_cart:
                        if isinstance(it, dict) and (it.get("sku") or "").strip().lower() == clean_sku.lower():
                            if float(it.get("price") or 0) != final_price:
                                it["price"] = final_price
                                c_changed = True
                    if c_changed:
                        save_json_store("cart.json", cart_data)
        except Exception as e_cp:
            print("Error syncing save_listed_product price to cart.json:", e_cp)

    # Permanently remember custom title in shopee_custom_titles.json ONLY if user customized it
    if is_custom_seo:
        try:
            from app.title_service import save_custom_shopee_title
            save_custom_shopee_title(clean_sku, submitted_title, source="listed_save", shop_id=shop_id)
        except Exception as e_t:
            print("Error saving custom title from listed_service:", e_t)
    elif submitted_title == rec_seo_title:
        try:
            from app.title_service import delete_custom_shopee_title
            delete_custom_shopee_title(clean_sku, shop_id=shop_id)
        except Exception as e_d:
            print("Error resetting custom title from listed_service:", e_d)
    
    return _enrich_listed_item(item_data)

def delete_listed_product(sku: str, shop_id: str = "shop_1") -> bool:
    from app.storage_service import get_store_lock
    with get_store_lock("listed_products.json"):
        raw_data = _read_all_raw(raise_on_corrupt=True)
        items = raw_data.get(shop_id, {})
        if sku in items:
            del items[sku]
            _write_all_raw(raw_data)
            return True
    return False

def clear_listed_products(shop_id: str = "shop_1") -> int:
    from app.storage_service import get_store_lock
    with get_store_lock("listed_products.json"):
        raw_data = _read_all_raw(raise_on_corrupt=True)
        prev_count = len(raw_data.get(shop_id, {}))
        raw_data[shop_id] = {}
        _write_all_raw(raw_data)
        return prev_count

def clone_product_to_shop(
    sku: str, 
    from_shop_id: str = "shop_1", 
    to_shop_id: str = "shop_2",
    price_mode: str = "auto",
    custom_price: Optional[float] = None,
    custom_name: Optional[str] = None,
    custom_image: Optional[str] = None,
    clone_mode: str = "anti_duplicate",
    source_items_cache: Optional[dict] = None,
    preserve_group_id: Optional[str] = None,
    preserve_group_parent_title: Optional[str] = None,
) -> dict:
    """
    Clones a product from one shop to another without ever modifying from_shop_id:
    - clone_mode == "exact_template_only":
        Mirrors source shop's exact price (if price_mode=='match_source'), exact SEO title,
        exact primary KTW angle photo (clean raw image so destination shop applies its own
        template frame/logo!), and preserves variation group membership (group_id/variation_name).
    - clone_mode == "anti_duplicate" (legacy default):
        Auto recalculates price based on destination shop formula, tunes title prefix/suffix,
        and picks alternative angle/collage image.
    """
    clean_sku = sku.strip()
    source_items = source_items_cache if isinstance(source_items_cache, dict) else get_all_listed(shop_id=from_shop_id, refresh_stock=False)
    src = source_items.get(clean_sku)
    is_exact = (clone_mode == "exact_template_only")
    
    from app.ktw_service import get_product_detail, clean_brand_name, extract_product_images
    detail = None
    try:
        detail = get_product_detail(clean_sku)
    except Exception as e:
        print("KTW detail lookup for clone:", e)

    brand = (src.get("brand") if src else None) or (clean_brand_name(detail.get("manufacturer"), clean_sku) if detail else "OTHER")
    raw_name = (src.get("ktw_name") or src.get("name")) if src else (detail.get("name") if detail else clean_sku)
    det_price = detail.get("price") if (detail and isinstance(detail.get("price"), dict)) else {}
    cost = float((src.get("cost_price") if src else None) or det_price.get("value") or 0.0)

    # 1. Determine Price for Destination Shop
    if custom_price and float(custom_price) > 0:
        target_price = float(custom_price)
    elif price_mode == "match_source" and src and float(src.get("price") or 0) > 0:
        target_price = float(src["price"])
    else:
        target_price = calculate_shop_price(cost, to_shop_id)

    # 2. Title Generation (Exact Mirror vs Anti-Duplicate)
    if custom_name and custom_name.strip():
        final_name = custom_name.strip()
    elif is_exact:
        from app.title_service import get_custom_shopee_title
        src_custom = get_custom_shopee_title(clean_sku, shop_id=from_shop_id)
        final_name = (
            (src_custom or "").strip()
            or ((src.get("shopee_title") or "").strip() if src else "")
            or ((src.get("recommended_seo_title") or "").strip() if src else "")
            or raw_name
        )
    else:
        from app.seo_service import extract_warranty_from_detail
        final_name = generate_shop_title(
            clean_sku,
            raw_name,
            brand,
            to_shop_id,
            warranty=extract_warranty_from_detail(detail) if detail else "",
            description=(detail.get("description") or detail.get("summary") or "") if detail else "",
        )

    # 3. Cover Base Image Selection
    def _is_shop_edited_img(u: str) -> bool:
        s = str(u or "").lower()
        return ("/static/covers/" in s) or ("iili.io/" in s) or ("uguu.se/" in s)

    final_img = custom_image
    ktw_imgs = extract_product_images(detail) if detail else []
    if not final_img:
        if is_exact:
            # Exact mirror: ALWAYS use the clean primary raw KTW angle #1 (or non-edited source image)
            # so destination shop renders its own shop template (e.g. BigPower Tools navy) cleanly!
            src_img = (src.get("image_url") or "") if src else ""
            if ktw_imgs:
                final_img = ktw_imgs[0]
            elif src_img and not _is_shop_edited_img(src_img):
                final_img = src_img
            else:
                final_img = src_img
        else:
            # Anti-duplicate: check custom collages first, then pick 2nd KTW angle
            try:
                collages_file = os.path.join(DATA_DIR, "product_collages.json")
                if os.path.exists(collages_file):
                    with open(collages_file, "r", encoding="utf-8") as f:
                        cdata = json.load(f)
                        c_list = cdata.get(clean_sku, [])
                        if c_list and len(c_list) > 0:
                            first_c = c_list[0]
                            final_img = (first_c.get("cdn_url") or first_c.get("url")) if isinstance(first_c, dict) else str(first_c)
            except Exception as e:
                print("Error loading custom collages:", e)
            if not final_img and ktw_imgs:
                final_img = ktw_imgs[1] if len(ktw_imgs) > 1 else ktw_imgs[0]
            if not final_img and src:
                final_img = src.get("image_url", "")

    eff_group_id = preserve_group_id if preserve_group_id is not None else ((src.get("group_id") or "") if (is_exact and src) else "")
    eff_group_parent_title = preserve_group_parent_title if preserve_group_parent_title is not None else ((src.get("group_parent_title") or "") if (is_exact and src) else "")

    # Save strictly to destination shop (NEVER touches from_shop_id!)
    return save_listed_product(
        sku=clean_sku,
        shopee_url="",  # Destination shop doesn't have live Shopee URL until uploaded
        name=final_name,
        brand=brand,
        price=target_price,
        image_url=final_img or "",
        variation_name=src.get("variation_name", "") if src else "",
        cost_price=cost if cost > 0 else None,
        shop_id=to_shop_id,
        group_id=eff_group_id,
        group_parent_title=eff_group_parent_title,
    )

def get_dashboard_summary(shop_id: str = "shop_1") -> dict:
    raw_data = _read_all_raw()
    items = raw_data.get(shop_id, {})
    total_listed = len(items)
    
    brand_counts = {}
    total_value = 0.0
    
    for item in items.values():
        b = (item.get("brand") or "OTHER").upper()
        brand_counts[b] = brand_counts.get(b, 0) + 1
        total_value += float(item.get("price") or 0.0)
        
    recent_items = sorted(list(items.values()), key=lambda x: x.get("updated_at", ""), reverse=True)[:10]
    
    # Store summaries for all shops
    shops_summary = {}
    for s_id, s_items in raw_data.items():
        s_val = sum(float(it.get("price") or 0.0) for it in s_items.values())
        shops_summary[s_id] = {
            "count": len(s_items),
            "estimated_value": round(s_val, 2)
        }
        
    return {
        "active_shop_id": shop_id,
        "total_listed": total_listed,
        "total_catalog": 96437,
        "in_stock_catalog": 52792,
        "estimated_store_value": round(total_value, 2),
        "brand_counts": brand_counts,
        "recent_listed": recent_items,
        "shops_summary": shops_summary
    }
