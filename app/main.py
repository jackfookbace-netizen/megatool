import os
import sys
import json
import re
import gc
import zlib
import threading
import uuid
import time
import urllib.parse
from fastapi import FastAPI, Query, HTTPException, Request, Response, Depends, Header, UploadFile, File
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel
from typing import List, Optional, Dict, Any

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from app.storage_service import (
    save_json_store, sync_all_from_db_to_disk, get_db_status,
    load_json_store, get_store_lock
)

# Hydrate persistent stores from Neon PostgreSQL FIRST before importing image_service caches
os.makedirs("app/static/covers", exist_ok=True)
sync_all_from_db_to_disk()

from app.ktw_service import search_products, get_product_detail, extract_product_images, detect_brand_from_sku, clean_brand_name
from app.image_service import (
    generate_cover, generate_collage, generate_comparison_card, upload_to_cdn,
    save_custom_product_image, get_custom_product_images, delete_custom_product_image,
    reload_cdn_cache_from_db, invalidate_cdn_cache, flush_cdn_cache_to_db,
    get_cached_cdn_url, clear_image_caches, PIL_RENDER_SEMAPHORE
)
from app.shopee_service import export_shopee_batch, prepare_single_export_item
from app.auth_service import verify_user, create_token, verify_token
from app.shop_service import get_all_shops, get_shop, save_shop
from app.listed_service import (
    get_all_listed, save_listed_product,
    delete_listed_product, get_dashboard_summary, update_listed_product_price,
    clone_product_to_shop
)
from app.title_service import (
    save_custom_shopee_title, get_custom_shopee_title,
    get_all_custom_shopee_titles, import_shopee_titles_from_excel,
    delete_custom_shopee_title
)

# Authoritatively reload CDN cache from Neon-hydrated disk copy
reload_cdn_cache_from_db()

from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="KTW to Shopee Automation Center")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

SAVED_COVERS_FILE = "app/data/saved_covers.json"
COVERS_DIR_REAL = os.path.realpath("app/static/covers")


def _safe_sku_for_filename(sku: str) -> str:
    return re.sub(r'[^A-Za-z0-9._+-]', '_', str(sku or 'ITEM').strip())[:60] or 'ITEM'


def _safe_cover_path(filename: str) -> Optional[str]:
    safe_fn = os.path.basename(str(filename or "").split("?")[0].replace("\\", "/"))
    if not safe_fn or safe_fn != str(filename or "").split("?")[0] or ".." in safe_fn:
        return None
    candidate = os.path.realpath(os.path.join(COVERS_DIR_REAL, safe_fn))
    if not candidate.startswith(COVERS_DIR_REAL + os.sep):
        return None
    return candidate


def _deduplicate_sku_covers(entries: list) -> list:
    if not isinstance(entries, list):
        return []
    result = []
    seen_urls = set()
    # Preserve newest-first order and deduplicate ONLY by exact cover URL so re-generating adds new covers cleanly at #1
    for item in entries:
        if not isinstance(item, dict):
            u = str(item).split("?")[0]
            if u and u not in seen_urls:
                seen_urls.add(u)
                result.append(item)
            continue
        clean_u = (item.get("url") or "").split("?")[0]
        cdn_u = (item.get("cdn_url") or "").split("?")[0]
        if clean_u and clean_u in seen_urls:
            continue
        if cdn_u and cdn_u in seen_urls:
            continue
        if clean_u:
            seen_urls.add(clean_u)
        if cdn_u:
            seen_urls.add(cdn_u)
        result.append(item)
    return result

def _saved_cover_key(sku: str, shop_id: Optional[str] = "shop_1") -> str:
    clean_sku = (sku or "").strip()
    sid = (shop_id or "shop_1").strip() or "shop_1"
    # Backward compatible: shop_1 stays at bare SKU key so 100% of existing Neon covers remain untouched!
    if sid == "shop_1":
        return clean_sku
    return f"{sid}::{clean_sku}"

def _infer_shop_id_from_name(shop_name: Optional[str], explicit_shop_id: Optional[str] = None) -> str:
    if explicit_shop_id and str(explicit_shop_id).strip():
        return str(explicit_shop_id).strip()
    sn = (shop_name or "").strip().lower()
    if "bigpower" in sn or "big power" in sn or "shop_2" in sn or "shop2" in sn:
        return "shop_2"
    return "shop_1"

def _filter_saved_covers_for_shop(db: dict, shop_id: Optional[str] = "shop_1") -> dict:
    sid = (shop_id or "shop_1").strip() or "shop_1"
    if not isinstance(db, dict):
        return {}
    if sid == "shop_1":
        return {k: v for k, v in db.items() if "::" not in str(k)}
    prefix = f"{sid}::"
    return {str(k)[len(prefix):]: v for k, v in db.items() if str(k).startswith(prefix)}

def _load_saved_covers_db(raise_on_corrupt: bool = False) -> dict:
    raw_db = load_json_store("saved_covers.json", default=dict, raise_on_corrupt=raise_on_corrupt)
    if isinstance(raw_db, dict):
        return {k: _deduplicate_sku_covers(v) for k, v in raw_db.items()}
    return {}

def _save_saved_covers_db(db: dict):
    os.makedirs(os.path.dirname(SAVED_COVERS_FILE), exist_ok=True)
    with get_store_lock("saved_covers.json"):
        clean_db = {k: _deduplicate_sku_covers(v) for k, v in (db or {}).items()}
        save_json_store("saved_covers.json", clean_db)

# Fixed 64-lock striped pool (bounded memory — prevents DoS/leak from arbitrary filename requests!)
_COVER_STRIPE_LOCKS = [threading.Lock() for _ in range(64)]

def _get_cover_file_lock(fname: str) -> threading.Lock:
    idx = zlib.crc32((fname or "").encode("utf-8")) % len(_COVER_STRIPE_LOCKS)
    return _COVER_STRIPE_LOCKS[idx]

def _extract_sku_from_cover_filename(filename: str) -> str:
    # Handles SKUs containing underscores (e.g. DC-DCJZ1202I_E_megatool_auto_spec_xxxx_preview.jpg)
    m = re.split(r'_(?:megatool|bigpower|bigpowertools|auto_spec|standard)_', filename, maxsplit=1, flags=re.IGNORECASE)
    if len(m) >= 2 and m[0]:
        return m[0]
    return filename.split("_")[0]

@app.get("/static/covers/{filename}")
def serve_cover_image(filename: str):
    file_path = _safe_cover_path(filename)
    if not file_path:
        raise HTTPException(status_code=400, detail="Invalid cover filename")
    safe_fn = os.path.basename(file_path)
    cache_headers = {"Cache-Control": "public, max-age=86400"}
    if os.path.exists(file_path) and os.path.getsize(file_path) > 5000:
        return FileResponse(file_path, media_type="image/jpeg", headers=cache_headers)

    file_lock = _get_cover_file_lock(safe_fn)
    with file_lock:
        if os.path.exists(file_path) and os.path.getsize(file_path) > 5000:
            return FileResponse(file_path, media_type="image/jpeg", headers=cache_headers)
        elif os.path.exists(file_path):
            try:
                os.remove(file_path)
            except OSError as e_rm:
                print(f"Warning removing corrupt partial cover {safe_fn}: {e_rm}")

        # Fast-path #1: Check Neon-hydrated cdn_cache.json for any filename (covers + gallery angles + collages)
        try:
            cached_cdn_fast = get_cached_cdn_url(safe_fn)
            if cached_cdn_fast and cached_cdn_fast.startswith("https://iili.io/"):
                return RedirectResponse(cached_cdn_fast, status_code=302)
        except Exception as e_cdn:
            print(f"CDN fast lookup warning for {safe_fn}: {e_cdn}")

        # Fast-path #1b: Collage / Comparison files check product_collages.json (NEVER fall back to Cover #1!)
        is_collage_or_comp = safe_fn.startswith(("collage_", "comparison_"))
        if is_collage_or_comp:
            try:
                coll_db = load_json_store("product_collages.json", default=dict)
                if isinstance(coll_db, dict):
                    for _c_sku, c_items in coll_db.items():
                        for ci in (c_items or []):
                            if isinstance(ci, dict) and safe_fn in str(ci.get("url", "")):
                                cu = str(ci.get("cdn_url") or "")
                                if cu.startswith("http") and "onrender.com" not in cu:
                                    return RedirectResponse(cu, status_code=302)
            except Exception as e_col:
                print(f"Collage redirect lookup warning for {safe_fn}: {e_col}")
            raise HTTPException(status_code=404, detail="Collage or comparison image not found")

        # Fast-path #2: Check gallery_angle_map.json so gallery angles (#2-#9) self-heal to the EXACT angle (never Cover #1!)
        try:
            gmap = load_json_store("gallery_angle_map.json", default=dict)
            g_info = gmap.get(safe_fn) if isinstance(gmap, dict) else None
            if isinstance(g_info, dict) and g_info.get("raw_url"):
                os.makedirs(os.path.dirname(file_path), exist_ok=True)
                if not g_info.get("use_template", True):
                    with PIL_RENDER_SEMAPHORE:
                        from app.image_service import fetch_image_safe
                        im_raw = fetch_image_safe(g_info["raw_url"])
                        try:
                            im_raw.convert("RGB").save(file_path, "JPEG", quality=92)
                        finally:
                            im_raw.close()
                else:
                    generate_cover(
                        g_info["raw_url"],
                        file_path,
                        brand=g_info.get("brand"),
                        sku=g_info.get("sku", ""),
                        badge_text=g_info.get("badge_text"),
                        shop_name=g_info.get("shop_name", "MEGATOOL"),
                        overwrite=True,
                        template_type="standard",
                        hd_scale=2
                    )
                if os.path.exists(file_path) and os.path.getsize(file_path) > 5000:
                    return FileResponse(file_path, media_type="image/jpeg", headers=cache_headers)
        except Exception as g_err:
            print(f"Gallery angle self-heal error for {safe_fn}:", g_err)

        # If this is a gallery angle filename (raw_* or SKU_{10hex}.jpg) that wasn't in gallery_angle_map,
        # DO NOT falsely serve Cover #1!
        is_cover_fn = ("_preview." in safe_fn) or safe_fn.startswith("custom_cover_")
        if not is_cover_fn:
            raise HTTPException(status_code=404, detail="Gallery angle image not found")

        # Self-Healing for Cover #1: Re-generate on demand if missing after container deploy/reboot
        db = _load_saved_covers_db()
        clean_target = f"/static/covers/{safe_fn}"
        matched_entry = None
        for sku_k, items in db.items():
            for item in items:
                u = (item.get("url") if isinstance(item, dict) else str(item)).split("?")[0]
                if u == clean_target or safe_fn == os.path.basename(u):
                    matched_entry = item
                    break
            if matched_entry:
                break

        if isinstance(matched_entry, dict):
            cdn_fast = matched_entry.get("cdn_url")
            if cdn_fast and str(cdn_fast).startswith("https://iili.io/") and safe_fn not in str(cdn_fast):
                return RedirectResponse(cdn_fast, status_code=302)

        if not matched_entry:
            possible_sku = _extract_sku_from_cover_filename(safe_fn)
            inferred_sid = "shop_2" if "bigpower" in safe_fn.lower() else "shop_1"
            pref_key = _saved_cover_key(possible_sku, inferred_sid)
            if pref_key in db and db[pref_key]:
                matched_entry = db[pref_key][0]
            elif possible_sku in db and db[possible_sku] and inferred_sid == "shop_1":
                matched_entry = db[possible_sku][0]
            elif "_" in safe_fn:
                cust_all = load_json_store("cover_customizations.json", default=dict)
                cust_specs = cust_all.get(possible_sku) or {} if isinstance(cust_all, dict) else {}
                matched_entry = {
                    "sku": possible_sku,
                    "template_type": "standard" if "_standard_" in safe_fn else "auto_spec",
                    "shop_name": "BIGPOWER TOOLS" if "bigpower" in safe_fn.lower() else "MEGATOOL",
                    "specs": cust_specs
                }

        if matched_entry and isinstance(matched_entry, dict):
            raw_url = matched_entry.get("image_url")
            try:
                specs = matched_entry.get("specs", {})
                sku = matched_entry.get("sku") or _extract_sku_from_cover_filename(safe_fn)
                if not raw_url:
                    ktw_det = get_product_detail(sku) or {}
                    imgs = extract_product_images(ktw_det)
                    raw_url = imgs[0] if imgs else None

                if raw_url:
                    os.makedirs(os.path.dirname(file_path), exist_ok=True)
                    brand = matched_entry.get("brand") or clean_brand_name(None, sku)
                    generate_cover(
                        raw_url,
                        file_path,
                        brand=brand,
                        sku=sku,
                        badge_text=matched_entry.get("badge_text", "มีสต็อกพร้อมส่งทันที"),
                        shop_name=matched_entry.get("shop_name", "MEGATOOL"),
                        overwrite=True,
                        template_type=matched_entry.get("template_type", "auto_spec"),
                        custom_model=specs.get("custom_model"),
                        custom_category=specs.get("custom_category"),
                        custom_hero_pills=specs.get("custom_hero_pills"),
                        custom_spec_cards=specs.get("custom_spec_cards"),
                        custom_trust_s1=specs.get("custom_trust_s1"),
                        custom_trust_s2=specs.get("custom_trust_s2")
                    )
                    clear_image_caches()
                    gc.collect()
                    if os.path.exists(file_path) and os.path.getsize(file_path) > 5000:
                        if not matched_entry.get("cdn_url"):
                            try:
                                eff_sid = matched_entry.get("shop_id") or _infer_shop_id_from_name(matched_entry.get("shop_name"))
                                _enqueue_batch_cdn_uploads([(file_path, sku, clean_target)], eff_sid)
                            except Exception as e_q:
                                print(f"Queue CDN backfill warning for {safe_fn}: {e_q}")
                        return FileResponse(file_path, media_type="image/jpeg", headers=cache_headers)
            except Exception as e:
                print(f"Auto-heal cover {safe_fn} failed:", e)

            cdn_u = matched_entry.get("cdn_url")
            if cdn_u and str(cdn_u).startswith("http") and "onrender.com" not in str(cdn_u) and safe_fn not in str(cdn_u):
                return RedirectResponse(cdn_u, status_code=302)

            raw_fallback = matched_entry.get("image_url") or raw_url
            if raw_fallback and str(raw_fallback).startswith("http") and "onrender.com" not in str(raw_fallback):
                return RedirectResponse(raw_fallback, status_code=302)

    raise HTTPException(status_code=404, detail="Cover not found")

app.mount("/static", StaticFiles(directory="app/static"), name="static")
if os.path.exists("assets"):
    app.mount("/assets", StaticFiles(directory="assets"), name="assets")

def get_current_user(request: Request, authorization: Optional[str] = Header(None)) -> Optional[dict]:
    token = None
    # Check Authorization header (Bearer <token>)
    if authorization and authorization.startswith("Bearer "):
        token = authorization.split(" ")[1].strip()
    # Or check cookie
    if not token:
        token = request.cookies.get("megatool_token")
    if token:
        return verify_token(token)
    return None

def require_auth(request: Request, authorization: Optional[str] = Header(None)) -> dict:
    user = get_current_user(request, authorization)
    if not user:
        raise HTTPException(status_code=401, detail="จำเป็นต้องเข้าสู่ระบบก่อนใช้งาน")
    return user

@app.get("/")
def get_index():
    response = FileResponse("app/static/index.html")
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

class LoginRequest(BaseModel):
    email: str
    password: str
    remember_me: Optional[bool] = True

@app.post("/api/login")
def api_login(req: LoginRequest, request: Request, response: Response):
    user = verify_user(req.email, req.password)
    if not user:
        raise HTTPException(status_code=401, detail="อีเมลหรือรหัสผ่านไม่ถูกต้อง")
    
    token = create_token(user, remember_me=bool(req.remember_me))
    max_age = (30 * 24 * 3600) if req.remember_me else (24 * 3600)
    is_https = (
        request.headers.get("x-forwarded-proto", "").lower() == "https"
        or request.url.scheme == "https"
    )
    response.set_cookie(
        key="megatool_token",
        value=token,
        max_age=max_age,
        httponly=True,
        samesite="lax",
        secure=is_https
    )
    return {
        "success": True,
        "token": token,
        "user": user
    }

@app.get("/api/me")
def api_me(user: dict = Depends(require_auth)):
    return user

@app.post("/api/logout")
def api_logout(response: Response):
    response.delete_cookie("megatool_token")
    return {"success": True, "message": "ออกจากระบบเรียบร้อยแล้ว"}

class AttachShopeeRequest(BaseModel):
    sku: str
    shopee_url: str
    name: Optional[str] = ""
    brand: Optional[str] = ""
    price: Optional[float] = 0.0
    cost_price: Optional[float] = None
    image_url: Optional[str] = ""
    variation_name: Optional[str] = ""
    shop_id: Optional[str] = "shop_1"

@app.get("/api/shops")
def api_get_shops():
    return {"shops": get_all_shops()}

@app.post("/api/shops")
def api_save_shop(shop_data: dict, request: Request, authorization: Optional[str] = Header(None)):
    user = require_auth(request, authorization)
    updated = save_shop(shop_data)
    return {"success": True, "shop": updated}

def _attach_saved_asset_metadata(product_dict: dict, sku: str, shop_covers: dict, cust_db: dict) -> dict:
    """Attach read-only saved cover & customization indicators without altering raw image_url."""
    entries = shop_covers.get(sku) if (sku and isinstance(shop_covers, dict)) else None
    best_cov_url = None
    cov_count = 0
    if isinstance(entries, list) and entries:
        cov_count = len(entries)
        top = entries[0]
        if isinstance(top, dict):
            best_cov_url = top.get("cdn_url") or top.get("url") or None
        elif isinstance(top, str) and top.strip():
            best_cov_url = top.strip()
    cust = cust_db.get(sku) if (sku and isinstance(cust_db, dict) and isinstance(cust_db.get(sku), dict)) else None
    has_cust = bool(cust and any(
        cust.get(k) for k in ("custom_spec_cards", "custom_category", "custom_model", "custom_hero_pills", "excluded_indices", "unframed_images")
    ))
    product_dict["saved_cover_url"] = best_cov_url
    product_dict["saved_covers_count"] = cov_count
    product_dict["has_saved_cover"] = bool(best_cov_url)
    product_dict["has_cover_customization"] = has_cust
    return product_dict

@app.get("/api/listed")
def api_get_listed(shop_id: Optional[str] = Query("shop_1"), user: dict = Depends(require_auth)):
    sid = shop_id or "shop_1"
    items = get_all_listed(shop_id=sid)
    shop_covers = _filter_saved_covers_for_shop(_load_saved_covers_db(), sid)
    cust_db = load_json_store("cover_customizations.json", default=dict) or {}
    for item in items.values():
        if not item.get("ktw_url"):
            item["ktw_url"] = f"https://shop.ktw.co.th/p/{item.get('sku')}"
        _attach_saved_asset_metadata(item, (item.get("sku") or "").strip(), shop_covers, cust_db)
    return {"items": list(items.values()), "total": len(items), "shop_id": sid}

@app.post("/api/listed/sync-now")
def api_sync_listed_now(shop_id: Optional[str] = Query("shop_1"), user: dict = Depends(require_auth)):
    items = get_all_listed(shop_id=shop_id or "shop_1", refresh_stock=True, force_sync_blocking=True)
    items_list = list(items.values())
    out_of_stock = sum(1 for x in items_list if x.get("stock_alert") == "out_of_stock")
    low_stock = sum(1 for x in items_list if x.get("stock_alert") == "low_stock")
    low_margin = sum(1 for x in items_list if x.get("margin_alert") in ("loss", "low"))
    return {
        "success": True,
        "items": items_list,
        "total": len(items_list),
        "shop_id": shop_id,
        "out_of_stock_count": out_of_stock,
        "low_stock_count": low_stock,
        "low_margin_count": low_margin
    }

@app.post("/api/listed")
def api_save_listed(req: AttachShopeeRequest, request: Request, authorization: Optional[str] = Header(None)):
    user = require_auth(request, authorization)
    if not req.sku or not req.shopee_url:
        raise HTTPException(status_code=400, detail="กรุณาระบุรหัส SKU และลิงก์ Shopee")
    item = save_listed_product(
        sku=req.sku,
        shopee_url=req.shopee_url,
        name=req.name,
        brand=req.brand,
        price=req.price or 0.0,
        image_url=req.image_url or "",
        variation_name=req.variation_name or "",
        cost_price=req.cost_price,
        shop_id=req.shop_id or "shop_1"
    )
    return {"success": True, "item": item}

class BulkAttachShopeeRequest(BaseModel):
    shop_id: Optional[str] = "shop_1"
    replace_all: Optional[bool] = False
    items: List[AttachShopeeRequest] = []

@app.delete("/api/listed-all")
def api_clear_listed_all(request: Request, authorization: Optional[str] = Header(None), shop_id: Optional[str] = Query("shop_1")):
    user = require_auth(request, authorization)
    from app.listed_service import clear_listed_products
    removed = clear_listed_products(shop_id=shop_id or "shop_1")
    return {"success": True, "shop_id": shop_id or "shop_1", "removed_count": removed}

@app.post("/api/listed/bulk-attach")
def api_bulk_save_listed(req: BulkAttachShopeeRequest, request: Request, authorization: Optional[str] = Header(None)):
    user = require_auth(request, authorization)
    target_shop = req.shop_id or "shop_1"
    cleared_count = 0
    if req.replace_all:
        from app.listed_service import clear_listed_products
        cleared_count = clear_listed_products(shop_id=target_shop)
    saved = []
    skipped = []
    for it in (req.items or []):
        sku_clean = (it.sku or "").strip()
        url_clean = (it.shopee_url or "").strip()
        if not sku_clean or not url_clean:
            skipped.append({"sku": sku_clean, "name": it.name, "reason": "missing_sku_or_url"})
            continue
        try:
            res = save_listed_product(
                sku=sku_clean,
                shopee_url=url_clean,
                name=it.name or sku_clean,
                brand=it.brand or "",
                price=it.price or 0.0,
                image_url=it.image_url or "",
                variation_name=it.variation_name or "",
                cost_price=it.cost_price,
                shop_id=target_shop
            )
            saved.append(res)
        except Exception as e:
            skipped.append({"sku": sku_clean, "name": it.name, "reason": str(e)})
    return {
        "success": True,
        "shop_id": target_shop,
        "cleared_count": cleared_count,
        "total_received": len(req.items or []),
        "saved_count": len(saved),
        "skipped_count": len(skipped),
        "skipped": skipped[:20]
    }

class UpdatePriceRequest(BaseModel):
    sku: str
    price: float
    shop_id: Optional[str] = "shop_1"

@app.post("/api/listed/price")
def api_update_listed_price(req: UpdatePriceRequest, request: Request, authorization: Optional[str] = Header(None)):
    user = require_auth(request, authorization)
    if not req.sku or req.price <= 0:
        raise HTTPException(status_code=400, detail="กรุณาระบุ SKU และราคาที่ถูกต้อง")
    item = update_listed_product_price(req.sku, req.price, shop_id=req.shop_id or "shop_1")
    if not item:
        raise HTTPException(status_code=404, detail="ไม่พบสินค้าในรายการที่ลงขาย")
    return {"success": True, "item": item}

@app.delete("/api/listed/{sku}")
def api_delete_listed(sku: str, request: Request, authorization: Optional[str] = Header(None), shop_id: Optional[str] = Query("shop_1")):
    user = require_auth(request, authorization)
    deleted = delete_listed_product(sku, shop_id=shop_id or "shop_1")
    return {"success": deleted}

class CloneProductRequest(BaseModel):
    skus: List[str]
    from_shop_id: Optional[str] = "shop_1"
    to_shop_id: Optional[str] = "shop_2"
    price_mode: Optional[str] = "auto"
    clone_mode: Optional[str] = "anti_duplicate"  # "exact_template_only" | "anti_duplicate"
    add_to_cart: Optional[bool] = False
    custom_price: Optional[float] = None
    custom_name: Optional[str] = None
    custom_image: Optional[str] = None

@app.post("/api/shops/clone")
def api_clone_products(req: CloneProductRequest, request: Request, authorization: Optional[str] = Header(None)):
    import hashlib
    from app.ktw_service import prefetch_product_details
    from app.seo_service import auto_clean_option_name
    require_auth(request, authorization)
    if not req.skus:
        raise HTTPException(status_code=400, detail="กรุณาระบุอย่างน้อย 1 SKU เพื่อ Clone")
    from_sid = (req.from_shop_id or "shop_1").strip() or "shop_1"
    to_sid = (req.to_shop_id or "shop_2").strip() or "shop_2"
    if from_sid == to_sid:
        raise HTTPException(status_code=400, detail="ร้านต้นทางและร้านปลายทางต้องเป็นคนละร้านกัน")

    eff_clone_mode = (req.clone_mode or "anti_duplicate").strip()
    eff_price_mode = req.price_mode or ("match_source" if eff_clone_mode == "exact_template_only" else "auto")
    clean_skus = list(dict.fromkeys(str(s).strip() for s in req.skus if str(s).strip()))
    source_items = get_all_listed(shop_id=from_sid, refresh_stock=False)

    # Prefetch KTW details once for fast bulk cloning
    try:
        prefetch_product_details(clean_skus)
    except Exception as e_pf:
        print("[clone] prefetch warning:", e_pf)

    # Detect sibling variation groups from source shop (by shared shopee_url or group_id)
    url_members = {}
    gid_members = {}
    for s in clean_skus:
        src = source_items.get(s) or {}
        u_norm = str(src.get("shopee_url") or "").strip().lower().rstrip("/")
        g_existing = str(src.get("group_id") or "").strip()
        if g_existing:
            gid_members.setdefault(g_existing, []).append(s)
        elif u_norm and u_norm not in ("https://shopee.co.th", "http://shopee.co.th"):
            url_members.setdefault(u_norm, []).append(s)

    sku_group_id_map = {}
    sku_group_parent_title_map = {}
    if eff_clone_mode == "exact_template_only":
        for g_existing, members in gid_members.items():
            if len(members) > 1:
                first_src = source_items.get(members[0]) or {}
                p_title = (first_src.get("group_parent_title") or first_src.get("shopee_title") or "").strip()
                for m_sku in members:
                    sku_group_id_map[m_sku] = g_existing
                    if p_title:
                        sku_group_parent_title_map[m_sku] = p_title
        for u_norm, members in url_members.items():
            if len(members) > 1:
                gen_gid = f"clone_grp_{hashlib.md5(u_norm.encode('utf-8')).hexdigest()[:8]}"
                first_src = source_items.get(members[0]) or {}
                p_title = (first_src.get("group_parent_title") or first_src.get("shopee_title") or "").strip()
                for m_sku in members:
                    sku_group_id_map[m_sku] = gen_gid
                    if p_title:
                        sku_group_parent_title_map[m_sku] = p_title

    cloned_items = []
    for sku in clean_skus:
        item = clone_product_to_shop(
            sku=sku,
            from_shop_id=from_sid,
            to_shop_id=to_sid,
            price_mode=eff_price_mode,
            custom_price=req.custom_price,
            custom_name=req.custom_name,
            custom_image=req.custom_image,
            clone_mode=eff_clone_mode,
            source_items_cache=source_items,
            preserve_group_id=sku_group_id_map.get(sku),
            preserve_group_parent_title=sku_group_parent_title_map.get(sku),
        )
        cloned_items.append(item)

    cart_added = 0
    if req.add_to_cart and cloned_items:
        # Load user's saved image order & cover customizations (shared by SKU) so BigPower Tools gets exact same order/specs!
        orders_db = load_json_store("image_orders.json", default=dict) or {}
        cust_db = load_json_store("cover_customizations.json", default=dict) or {}
        with get_store_lock("cart.json"):
            cdata = load_json_store("cart.json", default=dict, raise_on_corrupt=True)
            if not isinstance(cdata, dict):
                cdata = {}
            dest_cart = list(cdata.get(to_sid, []) if isinstance(cdata.get(to_sid), list) else [])
            dest_idx = {str(it.get("sku") or "").strip(): idx for idx, it in enumerate(dest_cart) if isinstance(it, dict)}

            for c_item in cloned_items:
                c_sku = c_item.get("sku")
                if not c_sku:
                    continue
                det = get_product_detail(c_sku) or {}
                raw_ktw_imgs = extract_product_images(det)
                # Respect custom_image_order if saved, filtering out shop-1 edited covers
                saved_ord = orders_db.get(c_sku) if isinstance(orders_db, dict) else None
                if isinstance(saved_ord, list) and saved_ord:
                    clean_ord = [
                        u for u in saved_ord
                        if u and "/static/covers/" not in str(u) and "iili.io/" not in str(u) and "uguu.se/" not in str(u)
                    ]
                    if clean_ord:
                        for ri in raw_ktw_imgs:
                            if ri not in clean_ord:
                                clean_ord.append(ri)
                        raw_ktw_imgs = clean_ord
                if not raw_ktw_imgs and c_item.get("image_url"):
                    raw_ktw_imgs = [c_item["image_url"]]

                cust_sku = cust_db.get(c_sku) if isinstance(cust_db, dict) and isinstance(cust_db.get(c_sku), dict) else {}
                excluded_idx = list(cust_sku.get("excluded_indices") or []) if isinstance(cust_sku.get("excluded_indices"), list) else []
                unframed_imgs = list(cust_sku.get("unframed_images") or []) if isinstance(cust_sku.get("unframed_images"), list) else []
                sel_imgs = [u for i, u in enumerate(raw_ktw_imgs) if i not in excluded_idx][:9] or raw_ktw_imgs[:9]
                primary_img = sel_imgs[0] if sel_imgs else (c_item.get("image_url") or "")

                cart_entry = {
                    "sku": c_sku,
                    "name": c_item.get("ktw_name") or c_item.get("name") or c_sku,
                    "ktw_name": c_item.get("ktw_name") or c_item.get("name") or c_sku,
                    "shopee_title": c_item.get("shopee_title") or c_item.get("recommended_seo_title") or c_sku,
                    "recommended_seo_title": c_item.get("recommended_seo_title") or "",
                    "has_custom_seo_title": bool(c_item.get("has_custom_seo_title")),
                    "price": float(c_item.get("price") or 0),
                    "cost_price": float(c_item.get("cost_price") or 0),
                    "brand": c_item.get("brand") or "",
                    "stock": int(c_item.get("stock") or 0),
                    "image": primary_img,
                    "selected_image": primary_img,
                    "cdn_url": None,
                    "all_images": raw_ktw_imgs,
                    "selected_images": sel_imgs,
                    "excluded_indices": excluded_idx,
                    "unframed_images": unframed_imgs,
                    "use_template": True,
                    "template_type": "auto_spec",
                    "variation_name": c_item.get("variation_name") or auto_clean_option_name(c_item.get("ktw_name") or c_item.get("name") or "", c_sku, c_item.get("brand") or ""),
                    "shopee_url": "",
                    "group_id": c_item.get("group_id") or "",
                    "group_parent_title": c_item.get("group_parent_title") or "",
                }
                if cust_sku.get("custom_model"): cart_entry["custom_model"] = cust_sku["custom_model"]
                if cust_sku.get("custom_category"): cart_entry["custom_category"] = cust_sku["custom_category"]
                if cust_sku.get("custom_hero_pills"): cart_entry["custom_hero_pills"] = cust_sku["custom_hero_pills"]
                if cust_sku.get("custom_spec_cards"): cart_entry["custom_spec_cards"] = cust_sku["custom_spec_cards"]
                if cust_sku.get("custom_trust_s1"): cart_entry["custom_trust_s1"] = cust_sku["custom_trust_s1"]
                if cust_sku.get("custom_trust_s2"): cart_entry["custom_trust_s2"] = cust_sku["custom_trust_s2"]

                if c_sku in dest_idx:
                    dest_cart[dest_idx[c_sku]] = cart_entry
                else:
                    dest_idx[c_sku] = len(dest_cart)
                    dest_cart.append(cart_entry)
                cart_added += 1

            cdata[to_sid] = dest_cart
            save_json_store("cart.json", cdata)

    return {"success": True, "cloned_count": len(cloned_items), "cart_added": cart_added, "items": cloned_items}

class SaveCartRequest(BaseModel):
    shop_id: Optional[str] = "shop_1"
    items: List[dict]

@app.get("/api/cart")
def api_get_cart(shop_id: Optional[str] = Query("shop_1"), user: dict = Depends(require_auth)):
    sid = shop_id or "shop_1"
    try:
        from app.ktw_service import DEALER_MASTER_COSTS, get_cached_product_detail, prefetch_product_details
        from app.seo_service import build_recommended_seo_title_from_detail
        custom_titles_db = get_all_custom_shopee_titles(shop_id=sid)
        custom_titles_low = {k.strip().lower(): v for k, v in custom_titles_db.items() if isinstance(v, dict)}
        cdata = load_json_store("cart.json", default=dict)
        if not isinstance(cdata, dict):
            return {"success": True, "items": []}
        items = cdata.get(sid, [])
        if not isinstance(items, list):
            items = []
        listed_map = get_all_listed(shop_id=sid, refresh_stock=False)

        def _img_basename(u: str) -> str:
            return str(u or "").split("?")[0].rstrip("/").split("/")[-1].lower()

        def _has_broken_or_dup_imgs(img_list) -> bool:
            if not img_list or not isinstance(img_list, list):
                return True
            fns = [_img_basename(u) for u in img_list if u]
            if not fns:
                return True
            if len(set(fns)) < len(fns):
                return True
            if len(set(fns)) <= 1 and all("shop.ktw.co.th" in str(u) for u in img_list if u):
                return True
            return False

        need_detail_skus = [
            (it.get("sku") or "").strip()
            for it in items
            if isinstance(it, dict) and (it.get("sku") or "").strip() and (
                float(it.get("cost_price") or 0) <= 0
                or _has_broken_or_dup_imgs(it.get("all_images"))
                or (_has_broken_or_dup_imgs(it.get("selected_images")) and not it.get("excluded_indices"))
            )
        ]
        if need_detail_skus:
            prefetch_product_details(need_detail_skus)

        image_orders_db = load_json_store("image_orders.json", default=dict)
        if not isinstance(image_orders_db, dict):
            image_orders_db = {}
        cust_db = load_json_store("cover_customizations.json", default=dict)
        if not isinstance(cust_db, dict):
            cust_db = {}
        sc_for_cart = _load_saved_covers_db()

        def _is_edited_cov(u: str) -> bool:
            s = str(u or "").lower()
            return bool(s and ("iili.io/" in s or "pomf2.lain.la/f/" in s or "pixhost.to/images/" in s or "uguu.se" in s or "/static/covers/" in s or "_preview" in s))

        need_detail_set = set(need_detail_skus)
        cost_changed = False
        for it in items:
            if not isinstance(it, dict):
                continue
            sku = (it.get("sku") or "").strip()
            cust_sku = cust_db.get(sku) if (sku and isinstance(cust_db.get(sku), dict)) else {}

            if it.get("use_template") is None:
                if cust_sku.get("cover_mode") == "original" or cust_sku.get("use_template") is False:
                    it["use_template"] = False
                else:
                    it["use_template"] = True
            if "unframed_images" not in it or not it.get("unframed_images"):
                if isinstance(cust_sku.get("unframed_images"), list) and cust_sku["unframed_images"]:
                    it["unframed_images"] = list(cust_sku["unframed_images"])
                elif "unframed_images" not in it or it.get("unframed_images") is None:
                    it["unframed_images"] = []
            if not it.get("excluded_indices") and isinstance(cust_sku.get("excluded_indices"), list) and cust_sku["excluded_indices"]:
                it["excluded_indices"] = list(cust_sku["excluded_indices"])
            if not it.get("excluded_image_urls") and isinstance(cust_sku.get("excluded_image_urls"), list) and cust_sku["excluded_image_urls"]:
                it["excluded_image_urls"] = list(cust_sku["excluded_image_urls"])
            if not it.get("template_type"):
                it["template_type"] = cust_sku.get("template_type") or "auto_spec"

            # Hydrate saved cover spec customizations onto cart item when missing (never overwrites explicit cart edits)
            for c_field in ("custom_model", "custom_category", "custom_hero_pills", "custom_spec_cards", "custom_trust_s1", "custom_trust_s2"):
                if not it.get(c_field) and cust_sku.get(c_field):
                    it[c_field] = cust_sku[c_field]

            detail = (get_product_detail(sku) or {}) if sku in need_detail_set else (get_cached_product_detail(sku) or {})
            raw_imgs = extract_product_images(detail) if (detail and sku in need_detail_set) else list(it.get("all_images") or [])
            saved_order = it.get("custom_image_order") or image_orders_db.get(sku) or cust_sku.get("custom_image_order")
            if saved_order and isinstance(saved_order, list):
                clean_ord = [u for u in saved_order if u and not _is_edited_cov(u)]
                if clean_ord:
                    it["custom_image_order"] = clean_ord
                    if raw_imgs:
                        raw_imgs.sort(key=lambda u: clean_ord.index(u) if u in clean_ord else 999)

            if raw_imgs:
                had_dup_all = _has_broken_or_dup_imgs(it.get("all_images"))
                had_dup_sel = _has_broken_or_dup_imgs(it.get("selected_images"))
                # Re-map URL-based exclusions to exact indices on raw_imgs when present
                excl_urls = it.get("excluded_image_urls") or cust_sku.get("excluded_image_urls")
                if isinstance(excl_urls, list) and excl_urls:
                    excl_url_set = {str(u).split("?")[0].strip() for u in excl_urls if u}
                    mapped_excl = [idx_r for idx_r, u_r in enumerate(raw_imgs) if str(u_r).split("?")[0].strip() in excl_url_set]
                    if mapped_excl:
                        it["excluded_indices"] = mapped_excl
                has_exclusions = bool(it.get("excluded_indices"))
                it["all_images"] = raw_imgs
                it["images"] = raw_imgs
                cand_cover = it.get("cdn_url") or it.get("selected_image") or ""
                is_custom_cover = _is_edited_cov(cand_cover)
                curr_sel = it.get("selected_images") or []
                # Respect explicit excluded_indices — never resurrect images the user intentionally excluded!
                is_manual_orig_pre = bool(it.get("manual_original_cover") or cust_sku.get("manual_original_cover"))
                chosen_orig_pre = (
                    it.get("original_cover_url")
                    or cust_sku.get("original_cover_url")
                    or (cand_cover if (is_manual_orig_pre and cand_cover and not is_custom_cover) else "")
                )
                if not has_exclusions and (had_dup_all or had_dup_sel or not curr_sel or (len(curr_sel) <= 2 and len(raw_imgs) > 1)):
                    if is_custom_cover and not is_manual_orig_pre:
                        it["selected_image"] = cand_cover
                        it["image"] = cand_cover
                        it["selected_images"] = [cand_cover] + [u for u in raw_imgs if u != cand_cover]
                    elif is_manual_orig_pre and chosen_orig_pre:
                        it["selected_image"] = chosen_orig_pre
                        it["image"] = chosen_orig_pre
                        it["selected_images"] = [chosen_orig_pre] + [u for u in raw_imgs if u != chosen_orig_pre]
                    else:
                        it["selected_image"] = raw_imgs[0]
                        it["image"] = raw_imgs[0]
                        it["selected_images"] = list(raw_imgs)
                    cost_changed = True

            # Default Cover Precedence Rule:
            # 1) Explicit user pick (manual_original_cover=True) -> ALWAYS respect the user's chosen cover angle!
            # 2) Otherwise, if an edited cover exists for this product in this shop -> ALWAYS default to that edited cover as Cover #1.
            # 3) Otherwise (no edited cover) -> ALWAYS default to Image #1 (all_images[0]).
            is_manual_orig = bool(it.get("manual_original_cover") or cust_sku.get("manual_original_cover"))
            if is_manual_orig:
                it["manual_original_cover"] = True
                chosen_orig = it.get("original_cover_url") or cust_sku.get("original_cover_url")
                if not chosen_orig and it.get("selected_image") and not _is_edited_cov(it.get("selected_image")):
                    chosen_orig = it.get("selected_image")
                if not chosen_orig and it.get("all_images"):
                    chosen_orig = it["all_images"][0]
                if chosen_orig:
                    it["original_cover_url"] = chosen_orig
                    if _is_edited_cov(it.get("selected_image") or "") or not it.get("selected_image"):
                        it["selected_image"] = chosen_orig
                        it["image"] = chosen_orig
                        it["cdn_url"] = None
                        excl_set = set(it.get("excluded_indices") or [])
                        raw_pool = [u for i_u, u in enumerate(it.get("all_images") or []) if u and not _is_edited_cov(u) and i_u not in excl_set]
                        it["selected_images"] = [chosen_orig] + [u for u in raw_pool if u != chosen_orig][:8]
                        cost_changed = True
            elif sku and it.get("use_template") is not False:
                cur_cov = it.get("cdn_url") or it.get("selected_image") or it.get("image") or ""
                shop_cov_entries = sc_for_cart.get(_saved_cover_key(sku, sid)) or []
                if not _is_edited_cov(cur_cov) and isinstance(shop_cov_entries, list) and shop_cov_entries:
                    top_cov = shop_cov_entries[0]
                    best_url = (top_cov.get("cdn_url") or top_cov.get("url")) if isinstance(top_cov, dict) else str(top_cov or "")
                    if best_url:
                        it["selected_image"] = best_url
                        it["image"] = best_url
                        if isinstance(top_cov, dict) and top_cov.get("cdn_url"):
                            it["cdn_url"] = top_cov["cdn_url"]
                        excl_set = set(it.get("excluded_indices") or [])
                        raw_pool = [u for i_u, u in enumerate(it.get("all_images") or []) if u and not _is_edited_cov(u) and i_u not in excl_set]
                        if not raw_pool:
                            raw_pool = [u for u in (it.get("selected_images") or []) if u and not _is_edited_cov(u)]
                        it["selected_images"] = [best_url] + [u for u in raw_pool if u != best_url][:8]
                        cost_changed = True
                elif not cur_cov and it.get("all_images"):
                    first_raw = it["all_images"][0]
                    if first_raw:
                        it["selected_image"] = first_raw
                        it["image"] = first_raw
                        if not it.get("selected_images"):
                            it["selected_images"] = list(it["all_images"])[:9]
                        cost_changed = True

            raw_ktw = (it.get("ktw_name") or it.get("name") or sku).strip()
            it["ktw_name"] = raw_ktw
            rec_seo = build_recommended_seo_title_from_detail(
                sku, detail=detail or None, brand=it.get("brand") or "", raw_name=raw_ktw, is_variation_group=False
            )
            if not detail and it.get("recommended_seo_title") and len(it["recommended_seo_title"]) > len(rec_seo):
                rec_seo = it["recommended_seo_title"]
            it["recommended_seo_title"] = rec_seo
            saved_entry = custom_titles_db.get(sku) or custom_titles_low.get(sku.lower())
            saved_t = (saved_entry or {}).get("title") if isinstance(saved_entry, dict) else None
            if saved_t and saved_t.strip() != raw_ktw and saved_t.strip() != rec_seo:
                it["shopee_title"] = saved_t.strip()
                it["has_custom_seo_title"] = True
            else:
                it["shopee_title"] = rec_seo
                it["has_custom_seo_title"] = False

            if not it.get("cost_price") or float(it.get("cost_price") or 0) <= 0:
                pr = detail.get("price") if isinstance(detail, dict) else None
                ktw_cost = float(pr.get("value") or 0) if isinstance(pr, dict) else 0.0
                if ktw_cost > 0:
                    it["cost_price"] = round(ktw_cost, 2)
                    cost_changed = True
                elif sku.upper() in DEALER_MASTER_COSTS:
                    it["cost_price"] = DEALER_MASTER_COSTS[sku.upper()]["cost"]
                    cost_changed = True
                elif sku in listed_map and listed_map[sku].get("cost_price"):
                    it["cost_price"] = listed_map[sku]["cost_price"]
                    cost_changed = True

        for it in items:
            if not isinstance(it, dict):
                continue
            s_k = (it.get("sku") or "").strip()
            sel_k = str(it.get("selected_image") or "").split("?")[0]
            if s_k and not it.get("cdn_url") and "/static/covers/" in sel_k:
                for sc_e in (sc_for_cart.get(_saved_cover_key(s_k, sid)) or []):
                    if isinstance(sc_e, dict) and str(sc_e.get("url") or "").split("?")[0] == sel_k and sc_e.get("cdn_url"):
                        it["cdn_url"] = sc_e["cdn_url"]
                        cost_changed = True
                        break

        if cost_changed:
            with get_store_lock("cart.json"):
                fresh_cdata = load_json_store("cart.json", default=dict, raise_on_corrupt=True)
                if not isinstance(fresh_cdata, dict):
                    fresh_cdata = {}
                fresh_cdata[sid] = items
                save_json_store("cart.json", fresh_cdata)

        return {"success": True, "items": items}
    except Exception as e:
        print("Error reading cart.json:", e)
        raise HTTPException(status_code=500, detail=f"Error reading cart: {e}")

@app.post("/api/cart")
def api_save_cart(req: SaveCartRequest, user: dict = Depends(require_auth)):
    sid = req.shop_id or "shop_1"
    try:
        from app.seo_service import build_recommended_seo_title_from_detail
        from app.ktw_service import get_cached_product_detail

        sc_db = _load_saved_covers_db()
        for it in (req.items or []):
            if not isinstance(it, dict):
                continue
            sku_i = (it.get("sku") or "").strip()
            sel_i = str(it.get("selected_image") or "").split("?")[0]
            if sku_i and not it.get("cdn_url") and "/static/covers/" in sel_i:
                for sc_e in (sc_db.get(_saved_cover_key(sku_i, sid)) or []):
                    if isinstance(sc_e, dict) and str(sc_e.get("url") or "").split("?")[0] == sel_i and sc_e.get("cdn_url"):
                        it["cdn_url"] = sc_e["cdn_url"]
                        break

        with get_store_lock("cart.json"):
            cdata = load_json_store("cart.json", default=dict, raise_on_corrupt=True)
            if not isinstance(cdata, dict):
                cdata = {}
            cdata[sid] = req.items
            save_json_store("cart.json", cdata)

        # Online Image Orders Sync
        with get_store_lock("image_orders.json"):
            orders_db = load_json_store("image_orders.json", default=dict, raise_on_corrupt=True)
            if not isinstance(orders_db, dict):
                orders_db = {}
            orders_changed = False
            for it in (req.items or []):
                if isinstance(it, dict):
                    sku = (it.get("sku") or "").strip()
                    if sku and it.get("custom_image_order") and isinstance(it["custom_image_order"], list):
                        if orders_db.get(sku) != it["custom_image_order"]:
                            orders_db[sku] = it["custom_image_order"]
                            orders_changed = True
            if orders_changed:
                save_json_store("image_orders.json", orders_db)

        for it in (req.items or []):
            if isinstance(it, dict):
                sku = (it.get("sku") or "").strip()
                s_title = (it.get("shopee_title") or "").strip()
                raw_n = (it.get("ktw_name") or it.get("name") or "").strip()
                if not sku or not s_title or s_title == raw_n:
                    continue
                det_c = get_cached_product_detail(sku)
                rec_seo = it.get("recommended_seo_title") or build_recommended_seo_title_from_detail(
                    sku, detail=det_c, brand=it.get("brand") or "", raw_name=raw_n or sku, is_variation_group=False
                )
                # Persist any custom SEO title permanently per (shop_id, sku).
                # NEVER silently delete an existing custom title inside cart sync — only explicit reset endpoints delete it!
                if s_title != rec_seo:
                    save_custom_shopee_title(sku, s_title, source="cart_sync", shop_id=sid)
        return {"success": True, "saved_count": len(req.items)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

class ClearCartCoversRequest(BaseModel):
    shop_id: Optional[str] = "shop_1"
    skus: Optional[List[str]] = None

@app.post("/api/cart/clear-edited-covers")
def api_clear_cart_edited_covers(req: ClearCartCoversRequest, user: dict = Depends(require_auth)):
    """Deletes ONLY edited cover images (saved_covers + cover disk files + CDN cache entries) for items in the cart.
    Preserves ALL cart items, SEO titles, prices, costs, raw KTW angle photos, and per-image settings."""
    sid = req.shop_id or "shop_1"
    with get_store_lock("cart.json"):
        cdata = load_json_store("cart.json", default=dict, raise_on_corrupt=True)
        items = cdata.get(sid, []) if isinstance(cdata, dict) else []

        target_skus = []
        if req.skus:
            target_skus = list(dict.fromkeys(str(s).strip() for s in req.skus if str(s).strip()))
        else:
            target_skus = list(dict.fromkeys(str(it.get("sku") or "").strip() for it in items if isinstance(it, dict) and it.get("sku")))

        if not target_skus:
            return {"success": True, "cleared_skus": [], "cleared_covers": 0, "reset_map": {}}

        # 1. Remove edited covers ONLY for cart SKUs of THIS shop (sid) — NEVER touches the other shop's covers!
        db = _load_saved_covers_db(raise_on_corrupt=True)
        cleared_covers = 0
        cleared_skus = []
        fnames_to_invalidate = []
        urls_to_invalidate = []
        for sku in target_skus:
            sc_key = _saved_cover_key(sku, sid)
            entries = db.get(sc_key)
            if entries:
                cleared_covers += len(entries)
                for entry in entries:
                    u = (entry.get("url") if isinstance(entry, dict) else str(entry)) or ""
                    cu = (entry.get("cdn_url") if isinstance(entry, dict) else "") or ""
                    if cu:
                        urls_to_invalidate.append(cu)
                    if "/static/covers/" in u:
                        fname = os.path.basename(u.split("/static/covers/")[-1].split("?")[0])
                        if fname:
                            fnames_to_invalidate.append(fname)
                            fpath = _safe_cover_path(fname)
                            if fpath and os.path.exists(fpath):
                                try:
                                    os.remove(fpath)
                                except OSError as e_rm:
                                    print(f"Warning removing cover {fname}: {e_rm}")
                del db[sc_key]
                cleared_skus.append(sku)
        if cleared_skus:
            _save_saved_covers_db(db)

        if fnames_to_invalidate or urls_to_invalidate:
            invalidate_cdn_cache(filenames=fnames_to_invalidate, url_matches=urls_to_invalidate, flush_db=True)

        # 2. Reset ONLY selected_image / image / cdn_url / edited cover URLs inside cart.json items
        def _is_edited_cover_url(u):
            s = str(u or "")
            return ("/static/covers/" in s) or ("iili.io/" in s) or ("uguu.se/" in s)

        reset_map = {}
        target_set = set(target_skus)
        cart_changed = False
        for it in items:
            if not isinstance(it, dict):
                continue
            sku = str(it.get("sku") or "").strip()
            if sku not in target_set:
                continue
            raw_pool = [u for u in (it.get("all_images") or []) if u and not _is_edited_cover_url(u)]
            if not raw_pool:
                raw_pool = [u for u in (it.get("selected_images") or []) if u and not _is_edited_cover_url(u)]
            raw_first = raw_pool[0] if raw_pool else (it.get("image") if not _is_edited_cover_url(it.get("image")) else "")
            if isinstance(it.get("selected_images"), list):
                cleaned_sel = [u for u in it["selected_images"] if u and not _is_edited_cover_url(u)]
                if not cleaned_sel and raw_pool:
                    cleaned_sel = raw_pool[:9]
                it["selected_images"] = cleaned_sel
            if raw_first:
                it["selected_image"] = raw_first
                it["image"] = raw_first
            else:
                it.pop("selected_image", None)
                if _is_edited_cover_url(it.get("image")):
                    it["image"] = ""
            it.pop("cdn_url", None)
            reset_map[sku] = raw_first
            cart_changed = True

        if cart_changed:
            cdata[sid] = items
            save_json_store("cart.json", cdata)

    return {
        "success": True,
        "cleared_skus": target_skus,
        "cleared_covers": cleared_covers,
        "reset_map": reset_map
    }

class RefreshCartSeoRequest(BaseModel):
    shop_id: Optional[str] = "shop_1"
    force: Optional[bool] = False

@app.post("/api/cart/refresh-seo-titles")
def api_refresh_cart_seo_titles(req: RefreshCartSeoRequest, user: dict = Depends(require_auth)):
    """Regenerates Top-Seller Shopee SEO titles for cart items (1-Click).
    Preserves user manually-edited custom titles unless force=True."""
    from app.seo_service import build_recommended_seo_title_from_detail
    from app.ktw_service import prefetch_product_details
    from app.title_service import get_custom_shopee_entry

    sid = req.shop_id or "shop_1"
    with get_store_lock("cart.json"):
        cdata = load_json_store("cart.json", default=dict, raise_on_corrupt=True)
        items = cdata.get(sid, []) if isinstance(cdata, dict) else []
        if not items:
            return {"success": True, "updated": 0, "skipped_manual": 0, "titles": {}}

        skus = [str(it.get("sku") or "").strip() for it in items if isinstance(it, dict) and it.get("sku")]
        try:
            prefetch_product_details(skus)
        except Exception as e_pf:
            print("[cart-seo-refresh] prefetch warning:", e_pf)

        _MANUAL_SOURCES = {"manual", "manual_lock", "listed_save", "cover_modal", "cart_edit", "cart_sync", "shopee_excel_import"}
        titles_map = {}
        updated = 0
        skipped_manual = 0
        for it in items:
            if not isinstance(it, dict):
                continue
            sku = str(it.get("sku") or "").strip()
            if not sku:
                continue
            det = get_product_detail(sku) or {}
            raw_name = (det.get("name") or it.get("ktw_name") or it.get("name") or sku).strip()
            new_seo = build_recommended_seo_title_from_detail(
                sku, detail=det, brand=it.get("brand") or "", raw_name=raw_name, is_variation_group=False
            )
            it["recommended_seo_title"] = new_seo
            if raw_name and not it.get("ktw_name"):
                it["ktw_name"] = raw_name

            existing_entry = get_custom_shopee_entry(sku, shop_id=sid)
            is_user_manual = bool(
                existing_entry
                and (existing_entry.get("source") in _MANUAL_SOURCES)
                and str(existing_entry.get("title") or "").strip()
            )
            if is_user_manual and not req.force:
                # Iron Rule #1: Do NOT overwrite user-edited SEO title!
                it["shopee_title"] = str(existing_entry["title"]).strip()
                it["has_custom_seo_title"] = True
                titles_map[sku] = it["shopee_title"]
                skipped_manual += 1
                continue

            it["shopee_title"] = new_seo
            it["has_custom_seo_title"] = False
            titles_map[sku] = new_seo
            updated += 1
            if existing_entry:
                delete_custom_shopee_title(sku, shop_id=sid)

        cdata[sid] = items
        save_json_store("cart.json", cdata)

    return {"success": True, "updated": updated, "skipped_manual": skipped_manual, "preserved_custom": skipped_manual, "titles": titles_map}

class SyncCartCostsRequest(BaseModel):
    shop_id: Optional[str] = "shop_1"
    skus: Optional[List[str]] = None
    force: Optional[bool] = False

@app.post("/api/cart/sync-ktw-costs")
def api_sync_cart_ktw_costs(req: SyncCartCostsRequest, user: dict = Depends(require_auth)):
    from concurrent.futures import ThreadPoolExecutor, as_completed
    sid = req.shop_id or "shop_1"
    cdata = load_json_store("cart.json", default=dict, raise_on_corrupt=True)
    items = cdata.get(sid, []) if isinstance(cdata, dict) else []

    target_skus = []
    if req.skus:
        target_skus = list({str(s).strip() for s in req.skus if str(s).strip()})
    else:
        for it in items:
            if not isinstance(it, dict):
                continue
            sku = (it.get("sku") or "").strip()
            if not sku:
                continue
            if req.force or float(it.get("cost_price") or 0) <= 0:
                target_skus.append(sku)
        target_skus = list(dict.fromkeys(target_skus))

    results = {}

    def _fetch_one(s: str):
        try:
            d = get_product_detail(s, force_refresh=bool(req.force))
            if not d:
                return s, None
            pr = d.get("price")
            cost_val = float(pr.get("value") or 0) if isinstance(pr, dict) else 0.0
            st = d.get("stock")
            stock_val = int(st.get("stockLevel")) if isinstance(st, dict) and st.get("stockLevel") is not None else None
            return s, {"cost_price": round(cost_val, 2), "stock": stock_val}
        except Exception as fe:
            print(f"[cart-cost-sync] failed for {s}: {fe}")
            return s, None

    if target_skus:
        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = [ex.submit(_fetch_one, s) for s in target_skus]
            for fut in as_completed(futs):
                s, info = fut.result()
                if info:
                    results[s] = info

    updated = 0
    if results:
        with get_store_lock("cart.json"):
            cdata = load_json_store("cart.json", default=dict, raise_on_corrupt=True)
            items = cdata.get(sid, []) if isinstance(cdata, dict) else []
            for it in items:
                if not isinstance(it, dict):
                    continue
                sku = (it.get("sku") or "").strip()
                info = results.get(sku)
                if not info:
                    continue
                if info.get("cost_price", 0) > 0:
                    it["cost_price"] = info["cost_price"]
                    updated += 1
                if info.get("stock") is not None:
                    it["stock"] = info["stock"]
            if items:
                cdata[sid] = items
                save_json_store("cart.json", cdata)

    return {"success": True, "updated": updated, "costs": results}

@app.get("/api/dashboard/stats")
def api_dashboard_stats(shop_id: Optional[str] = Query("shop_1"), user: dict = Depends(require_auth)):
    return get_dashboard_summary(shop_id=shop_id or "shop_1")

@app.get("/api/search")
def api_search(
    request: Request,
    authorization: Optional[str] = Header(None),
    q: str = Query("*", description="Search query"),
    brand: Optional[str] = Query(None, description="Brand filter"),
    in_stock: bool = Query(True, description="In stock only"),
    exclude_spares: bool = Query(True, description="Filter out spare parts"),
    bestseller_only: bool = Query(False, description="Filter KTW bestseller items only"),
    exclude_listed: bool = Query(False, description="Filter out products already live on Shopee"),
    shop_id: Optional[str] = Query("shop_1", description="Active shop ID"),
    page: int = Query(0, description="Page index"),
    page_size: int = Query(20, description="Page size")
):
    sid = shop_id or "shop_1"
    user = get_current_user(request, authorization)
    listed_map = get_all_listed(shop_id=sid, refresh_stock=False)
    exclude_skus = set(listed_map.keys()) if exclude_listed else None

    data = search_products(
        query=q,
        brand=brand,
        in_stock_only=in_stock,
        exclude_spare_parts=exclude_spares,
        bestseller_only=bestseller_only,
        page=page,
        page_size=page_size,
        exclude_listed_skus=exclude_skus
    )
    
    # Cost is visible ONLY when logged in — actually strip wholesale cost from JSON when unauthenticated!
    is_hidden = (user is None)
    custom_titles_db = get_all_custom_shopee_titles(shop_id=sid)
    custom_titles_low = {k.strip().lower(): v for k, v in custom_titles_db.items() if isinstance(v, dict)}
    shop_covers = _filter_saved_covers_for_shop(_load_saved_covers_db(), sid) if not is_hidden else {}
    cust_db = (load_json_store("cover_customizations.json", default=dict) or {}) if not is_hidden else {}
    from app.seo_service import build_recommended_seo_title_from_detail
    from app.ktw_service import get_cached_product_detail
    filtered_products = []
    for p in data.get("products", []):
        p = dict(p)
        p["is_cost_hidden"] = is_hidden
        if is_hidden:
            p["price"] = None
            p["cost_price"] = None
            p["was_price"] = None
        sku = p.get("sku")
        raw_ktw = (p.get("name") or sku or "").strip()
        p["ktw_name"] = raw_ktw
        det_c = get_cached_product_detail(sku) if sku else None
        rec_seo = build_recommended_seo_title_from_detail(
            sku or "", detail=det_c, brand=p.get("brand") or p.get("manufacturer") or "", raw_name=raw_ktw, is_variation_group=False
        )
        p["recommended_seo_title"] = rec_seo
        saved_entry = (custom_titles_db.get(sku) or custom_titles_low.get((sku or "").strip().lower())) if sku else None
        saved_custom_t = (saved_entry or {}).get("title") if isinstance(saved_entry, dict) else None
        if saved_custom_t and saved_custom_t.strip() != raw_ktw and saved_custom_t.strip() != rec_seo:
            p["shopee_title"] = saved_custom_t.strip()
            p["has_custom_seo_title"] = True
        else:
            p["shopee_title"] = rec_seo
            p["has_custom_seo_title"] = False

        if not is_hidden:
            _attach_saved_asset_metadata(p, (sku or "").strip(), shop_covers, cust_db)
        else:
            p["saved_cover_url"] = None
            p["saved_covers_count"] = 0
            p["has_saved_cover"] = False
            p["has_cover_customization"] = False

        if sku in listed_map:
            p["is_listed"] = True
            p["shopee_url"] = listed_map[sku].get("shopee_url")
            p["listed_price"] = listed_map[sku].get("price")
        else:
            p["is_listed"] = False
            p["shopee_url"] = None
            
        if exclude_listed and p["is_listed"]:
            continue
        filtered_products.append(p)
            
    data["products"] = filtered_products
    return data

@app.get("/api/product/{sku}")
def api_product(sku: str, request: Request, shop_id: Optional[str] = Query("shop_1"), authorization: Optional[str] = Header(None)):
    detail = get_product_detail(sku)
    if not detail:
        raise HTTPException(status_code=404, detail="Product not found")
    sid = shop_id or "shop_1"
    user = get_current_user(request, authorization)
    res = dict(detail)
    is_hidden = (user is None)
    res["is_cost_hidden"] = is_hidden
    if is_hidden:
        res["price"] = None
    res["brand"] = clean_brand_name(res.get("manufacturer"), sku)
    imgs = extract_product_images(detail)
    res["all_images"] = imgs
    res["image"] = imgs[0] if imgs else ""
    res["custom_images"] = get_custom_product_images(sku)
    if not is_hidden:
        shop_covers = _filter_saved_covers_for_shop(_load_saved_covers_db(), sid)
        cust_db = load_json_store("cover_customizations.json", default=dict) or {}
        _attach_saved_asset_metadata(res, sku.strip(), shop_covers, cust_db)
        saved_t = get_custom_shopee_title(sku, shop_id=sid)
        if saved_t:
            res["shopee_title"] = saved_t
            res["has_custom_seo_title"] = True
    return res

class ImageOrderRequest(BaseModel):
    sku: str
    images: List[str]

@app.get("/api/image-orders")
def api_get_image_orders(user: dict = Depends(require_auth)):
    orders = load_json_store("image_orders.json", default=dict)
    return {"success": True, "orders": orders if isinstance(orders, dict) else {}}

@app.post("/api/image-orders")
def api_save_image_orders(req: ImageOrderRequest, user: dict = Depends(require_auth)):
    try:
        with get_store_lock("image_orders.json"):
            orders_db = load_json_store("image_orders.json", default=dict, raise_on_corrupt=True)
            if not isinstance(orders_db, dict):
                orders_db = {}
            orders_db[req.sku] = req.images
            save_json_store("image_orders.json", orders_db)
        return {"success": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/product-images/{sku}")
def api_product_images(sku: str):
    detail = get_product_detail(sku)
    images = extract_product_images(detail) if detail else []
    custom_images = get_custom_product_images(sku)
    for c_img in custom_images:
        c_fname = os.path.basename(c_img.split('?')[0].replace('\\', '/'))
        if c_fname and not any(c_fname in u for u in images):
            images.append(c_img)
    orders_db = load_json_store("image_orders.json", default=dict)
    custom_order = orders_db.get(sku) if isinstance(orders_db, dict) else None
    if custom_order and isinstance(custom_order, list):
        images.sort(key=lambda u: custom_order.index(u) if u in custom_order else 999)
    return {"sku": sku, "images": images, "custom_images": custom_images, "custom_order": custom_order}

class DeleteCustomImageRequest(BaseModel):
    sku: str
    image_url: str

@app.post("/api/delete-custom-image")
def api_delete_custom_image(req: DeleteCustomImageRequest, user: dict = Depends(require_auth)):
    removed = delete_custom_product_image(req.sku, req.image_url)
    return {"status": "ok", "removed": removed}

class SaveCustomTitleRequest(BaseModel):
    sku: str
    title: str
    source: Optional[str] = "manual"
    shop_id: Optional[str] = "shop_1"

class ResetCustomTitleRequest(BaseModel):
    sku: str
    shop_id: Optional[str] = "shop_1"

class SyncCustomTitlesRequest(BaseModel):
    titles: Dict[str, str]
    shop_id: Optional[str] = "shop_1"

@app.get("/api/shopee/custom-titles")
def api_get_custom_titles(shop_id: Optional[str] = Query("shop_1"), user: dict = Depends(require_auth)):
    return {"success": True, "titles": get_all_custom_shopee_titles(shop_id=shop_id or "shop_1")}

@app.post("/api/shopee/save-custom-title")
def api_save_custom_title(req: SaveCustomTitleRequest, user: dict = Depends(require_auth)):
    ok = save_custom_shopee_title(req.sku, req.title, source=req.source or "manual", shop_id=req.shop_id or "shop_1")
    return {"success": ok}

@app.post("/api/shopee/reset-custom-title")
def api_reset_custom_title(req: ResetCustomTitleRequest, user: dict = Depends(require_auth)):
    rec_title = delete_custom_shopee_title(req.sku, shop_id=req.shop_id or "shop_1")
    return {"success": True, "recommended_seo_title": rec_title}

@app.post("/api/shopee/sync-custom-titles")
def api_sync_custom_titles(req: SyncCustomTitlesRequest, user: dict = Depends(require_auth)):
    sid = req.shop_id or "shop_1"
    cur_db = get_all_custom_shopee_titles(shop_id=sid)
    for sku, title in (req.titles or {}).items():
        clean_s = (sku or "").strip()
        clean_t = (title or "").strip()
        if clean_s and clean_t and clean_s not in cur_db:
            save_custom_shopee_title(clean_s, clean_t, source="browser_backup_sync", shop_id=sid)
    return {"success": True, "titles": get_all_custom_shopee_titles(shop_id=sid)}

_MAX_EXCEL_UPLOAD_BYTES = 10 * 1024 * 1024  # 10MB cap for Render 512MB RAM safety

@app.post("/api/shopee/import-titles-excel")
async def api_import_titles_excel(
    file: UploadFile = File(...),
    shop_id: Optional[str] = Query("shop_1"),
    user: dict = Depends(require_auth),
):
    try:
        content = await file.read(_MAX_EXCEL_UPLOAD_BYTES + 1)
        if len(content) > _MAX_EXCEL_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="ไฟล์ Excel ขนาดใหญ่เกิน 10MB ครับ")
        res = import_shopee_titles_from_excel(content, filename=file.filename or "", shop_id=shop_id or "shop_1")
        return res
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

class PreviewRequest(BaseModel):
    sku: str
    image_url: str
    brand: Optional[str] = None
    badge_text: Optional[str] = None
    custom_footer: Optional[str] = None
    shop_id: Optional[str] = None
    shop_name: Optional[str] = "MEGATOOL"
    template_type: Optional[str] = "standard"
    custom_model: Optional[str] = None
    custom_category: Optional[str] = None
    custom_hero_pills: Optional[List[str]] = None
    custom_spec_cards: Optional[List[Dict[str, Any]]] = None
    custom_trust_s1: Optional[str] = None
    custom_trust_s2: Optional[str] = None

@app.get("/api/seo-title/{sku}")
def api_get_recommended_seo_title(sku: str, is_variation_group: bool = Query(False)):
    """Returns the full Top-Seller SEO v3 title using live KTW brand, name, warranty, and description specs."""
    from app.seo_service import build_recommended_seo_title_from_detail
    det = get_product_detail(sku) or {}
    title = build_recommended_seo_title_from_detail(sku, detail=det, is_variation_group=is_variation_group)
    return {"success": True, "sku": sku, "recommended_seo_title": title}

@app.get("/api/cover-spec-defaults/{sku}")
def api_cover_spec_defaults(sku: str, shop_name: Optional[str] = "MEGATOOL", shop_id: Optional[str] = "shop_1", user: dict = Depends(require_auth)):
    try:
        from app.image_service import get_auto_cover_defaults
        from app.seo_service import build_recommended_seo_title_from_detail, extract_warranty_from_detail
        det_live = get_product_detail(sku) or {}
        defaults = get_auto_cover_defaults(sku, detail=det_live, shop_name=shop_name or "MEGATOOL")
        saved_t = get_custom_shopee_title(sku, shop_id=shop_id or "shop_1")
        if saved_t:
            defaults["saved_shopee_title"] = saved_t
        defaults["warrenty"] = extract_warranty_from_detail(det_live)
        defaults["recommended_seo_title"] = build_recommended_seo_title_from_detail(sku, detail=det_live)
        return defaults
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

class CoverCustomizationRequest(BaseModel):
    sku: str
    custom_model: Optional[str] = None
    custom_category: Optional[str] = None
    custom_hero_pills: Optional[List[str]] = None
    custom_spec_cards: Optional[List[Dict[str, Any]]] = None
    custom_trust_s1: Optional[str] = None
    custom_trust_s2: Optional[str] = None
    shopee_title: Optional[str] = None
    use_template: Optional[bool] = True
    unframed_images: Optional[List[str]] = None
    cover_mode: Optional[str] = "custom"
    template_type: Optional[str] = "auto_spec"
    custom_image_order: Optional[List[str]] = None
    excluded_indices: Optional[List[int]] = None
    excluded_image_urls: Optional[List[str]] = None
    manual_original_cover: Optional[bool] = None
    original_cover_url: Optional[str] = None
    shop_id: Optional[str] = "shop_1"

@app.get("/api/cover-customizations")
def api_get_all_cover_customizations(user: dict = Depends(require_auth)):
    raw_all = load_json_store("cover_customizations.json", default=dict)
    if isinstance(raw_all, dict):
        from app.image_service import is_stale_truncated_category
        cleaned = {}
        for k, v in raw_all.items():
            if isinstance(v, dict):
                nv = dict(v)
                if nv.get("custom_category") and is_stale_truncated_category(nv.get("custom_category"), nv.get("custom_model") or ""):
                    nv.pop("custom_category", None)
                cleaned[k] = nv
            else:
                cleaned[k] = v
        return {"success": True, "customizations": cleaned}
    return {"success": True, "customizations": {}}

@app.get("/api/cover-customizations/{sku}")
def api_get_cover_customizations(sku: str, shop_id: Optional[str] = Query("shop_1"), user: dict = Depends(require_auth)):
    sid = shop_id or "shop_1"
    data = load_json_store("cover_customizations.json", default=dict)
    orders_db = load_json_store("image_orders.json", default=dict)
    fallback_order = orders_db.get(sku) if isinstance(orders_db, dict) and isinstance(orders_db.get(sku), list) else None
    cust = data.get(sku) if isinstance(data, dict) else None
    saved_t = get_custom_shopee_title(sku, shop_id=sid)
    if isinstance(cust, dict):
        cust = dict(cust)
        if cust.get("custom_spec_cards") or cust.get("custom_category"):
            valid_saved = [c for c in (cust.get("custom_spec_cards") or []) if isinstance(c, dict) and c.get("label") and c.get("val")]
            from app.image_service import get_auto_cover_defaults, enrich_spec_cards, is_stale_truncated_category
            need_cards = bool(cust.get("custom_spec_cards")) and len(valid_saved) < 4
            need_cat = bool(cust.get("custom_category")) and is_stale_truncated_category(cust.get("custom_category"), cust.get("custom_model") or "")
            if need_cards or need_cat:
                try:
                    d_auto = get_auto_cover_defaults(sku)
                    if need_cards:
                        enriched = enrich_spec_cards(valid_saved, d_auto.get("spec_cards") or [])
                        if len(enriched) > len(valid_saved):
                            cust["custom_spec_cards"] = enriched
                    if need_cat and d_auto.get("category_title"):
                        cust["custom_category"] = d_auto["category_title"]
                except Exception as e_en:
                    print(f"Cover customization enrich warning for {sku}: {e_en}")
        if not cust.get("custom_image_order") and fallback_order:
            cust["custom_image_order"] = list(fallback_order)
        if saved_t:
            cust["shopee_title"] = saved_t
            cust["has_custom_shopee_title"] = True
        else:
            # Never resurrect a stale non-authoritative title over fresh SEO v3
            cust.pop("shopee_title", None)
            cust["has_custom_shopee_title"] = False
        return {"success": True, "customizations": cust}
    if saved_t or fallback_order:
        res_cust = {"has_custom_shopee_title": bool(saved_t)}
        if saved_t:
            res_cust["shopee_title"] = saved_t
        if fallback_order:
            res_cust["custom_image_order"] = list(fallback_order)
        return {"success": True, "customizations": res_cust}
    return {"success": True, "customizations": None}

@app.post("/api/cover-customizations")
def api_save_cover_customizations(req: CoverCustomizationRequest, user: dict = Depends(require_auth)):
    sid = req.shop_id or "shop_1"
    try:
        from app.seo_service import build_recommended_seo_title_from_detail
        from app.ktw_service import get_cached_product_detail
        with get_store_lock("cover_customizations.json"):
            data = load_json_store("cover_customizations.json", default=dict, raise_on_corrupt=True)
            if not isinstance(data, dict):
                data = {}
            prev = data.get(req.sku) if isinstance(data.get(req.sku), dict) else {}
            existing_t = prev.get("shopee_title")
            req_t = (req.shopee_title or "").strip()
            final_t = req_t if req_t else existing_t
            data[req.sku] = {
                "custom_model": req.custom_model if req.custom_model is not None else prev.get("custom_model"),
                "custom_category": req.custom_category if req.custom_category is not None else prev.get("custom_category"),
                "custom_hero_pills": req.custom_hero_pills if req.custom_hero_pills is not None else prev.get("custom_hero_pills"),
                "custom_spec_cards": req.custom_spec_cards if req.custom_spec_cards is not None else prev.get("custom_spec_cards"),
                "custom_trust_s1": req.custom_trust_s1 if req.custom_trust_s1 is not None else prev.get("custom_trust_s1"),
                "custom_trust_s2": req.custom_trust_s2 if req.custom_trust_s2 is not None else prev.get("custom_trust_s2"),
                "shopee_title": final_t,
                "use_template": req.use_template if req.use_template is not None else prev.get("use_template", True),
                "unframed_images": req.unframed_images if req.unframed_images is not None else prev.get("unframed_images", []),
                "cover_mode": req.cover_mode or prev.get("cover_mode", "custom"),
                "template_type": req.template_type or prev.get("template_type", "auto_spec"),
                "custom_image_order": req.custom_image_order if req.custom_image_order is not None else prev.get("custom_image_order", []),
                "excluded_indices": req.excluded_indices if req.excluded_indices is not None else prev.get("excluded_indices", []),
                "excluded_image_urls": req.excluded_image_urls if req.excluded_image_urls is not None else prev.get("excluded_image_urls", []),
                "manual_original_cover": req.manual_original_cover if req.manual_original_cover is not None else prev.get("manual_original_cover", False),
                "original_cover_url": req.original_cover_url if req.original_cover_url is not None else (prev.get("original_cover_url") if req.manual_original_cover is None else None),
                "updated_at": int(time.time())
            }
            save_json_store("cover_customizations.json", data)
        if req_t:
            det_c = get_cached_product_detail(req.sku) or {}
            raw_n = (det_c.get("name") or "").strip() if isinstance(det_c, dict) else ""
            rec_seo = build_recommended_seo_title_from_detail(req.sku, detail=det_c or None, raw_name=raw_n or req.sku)
            # Only persist as custom SEO override when it genuinely differs from raw KTW name and recommended SEO v3
            if req_t != raw_n and req_t != rec_seo:
                save_custom_shopee_title(req.sku, req_t, source="cover_modal", shop_id=sid)
        if req.custom_image_order and isinstance(req.custom_image_order, list):
            with get_store_lock("image_orders.json"):
                orders_db = load_json_store("image_orders.json", default=dict, raise_on_corrupt=True)
                if not isinstance(orders_db, dict):
                    orders_db = {}
                orders_db[req.sku] = req.custom_image_order
                save_json_store("image_orders.json", orders_db)
        return {"success": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

class SaveCoverRequest(BaseModel):
    sku: str
    url: str
    cdn_url: Optional[str] = None
    image_url: Optional[str] = None
    specs: Optional[Dict[str, Any]] = None
    shop_id: Optional[str] = "shop_1"

@app.get("/api/saved-covers")
def api_get_all_saved_covers(shop_id: Optional[str] = Query("shop_1"), user: dict = Depends(require_auth)):
    db = _load_saved_covers_db()
    return {"success": True, "saved_covers": _filter_saved_covers_for_shop(db, shop_id=shop_id or "shop_1")}

@app.get("/api/saved-covers/{sku}")
def api_get_saved_covers(sku: str, shop_id: Optional[str] = Query("shop_1"), user: dict = Depends(require_auth)):
    db = _load_saved_covers_db()
    sc_key = _saved_cover_key(sku, shop_id or "shop_1")
    items = db.get(sc_key, [])
    return {"success": True, "sku": sku, "covers": items}

@app.post("/api/saved-covers")
def api_save_cover_entry(req: SaveCoverRequest, user: dict = Depends(require_auth)):
    if not req.sku or not req.url:
        raise HTTPException(status_code=400, detail="Missing sku or url")
    sc_key = _saved_cover_key(req.sku, req.shop_id or "shop_1")
    with get_store_lock("saved_covers.json"):
        db = _load_saved_covers_db(raise_on_corrupt=True)
        if sc_key not in db:
            db[sc_key] = []
        clean_url = req.url.split("?")[0]
        exists = False
        for existing in db[sc_key]:
            existing_url = (existing.get("url") if isinstance(existing, dict) else str(existing)).split("?")[0]
            existing_cdn = (existing.get("cdn_url") if isinstance(existing, dict) else "") or ""
            if existing_url == clean_url or (existing_cdn and existing_cdn.split("?")[0] == clean_url):
                exists = True
                if isinstance(existing, dict):
                    if req.specs: existing["specs"] = req.specs
                    if req.cdn_url and "onrender.com" not in req.cdn_url: existing["cdn_url"] = req.cdn_url
                    if req.image_url: existing["image_url"] = req.image_url
                break
        if not exists:
            from datetime import datetime
            db[sc_key].insert(0, {
                "url": req.url,
                "cdn_url": req.cdn_url if (req.cdn_url and "onrender.com" not in req.cdn_url) else None,
                "image_url": req.image_url,
                "specs": req.specs or {},
                "shop_id": req.shop_id or "shop_1",
                "created_at": datetime.now().isoformat()
            })
            db[sc_key] = db[sc_key][:15]
        _save_saved_covers_db(db)
    return {"success": True, "covers": db[sc_key]}

class DeleteCoverRequest(BaseModel):
    sku: str
    url: str
    shop_id: Optional[str] = "shop_1"

@app.delete("/api/saved-covers")
def api_delete_saved_cover(req: DeleteCoverRequest, user: dict = Depends(require_auth)):
    if not req.sku or not req.url:
        raise HTTPException(status_code=400, detail="Missing sku or url")
    raw_local_part = None
    safe_local_fpath = None
    if "/static/covers/" in req.url:
        raw_local_part = req.url.split("/static/covers/")[-1].split("?")[0]
        safe_local_fpath = _safe_cover_path(raw_local_part)
        if not safe_local_fpath:
            raise HTTPException(status_code=400, detail="Invalid cover path")
    sc_key = _saved_cover_key(req.sku, req.shop_id or "shop_1")
    clean_target = req.url.split("?")[0]
    fnames_to_invalidate = []
    urls_to_invalidate = [clean_target]
    with get_store_lock("saved_covers.json"):
        db = _load_saved_covers_db(raise_on_corrupt=True)
        if sc_key in db:
            kept = []
            for it in db[sc_key]:
                it_u = (it.get("url") if isinstance(it, dict) else str(it)).split("?")[0]
                it_cdn = (it.get("cdn_url") if isinstance(it, dict) else "") or ""
                if it_u == clean_target or (it_cdn and it_cdn.split("?")[0] == clean_target):
                    if it_cdn:
                        urls_to_invalidate.append(it_cdn)
                    if "/static/covers/" in it_u:
                        fn = os.path.basename(it_u.split("/static/covers/")[-1].split("?")[0])
                        if fn:
                            fnames_to_invalidate.append(fn)
                else:
                    kept.append(it)
            db[sc_key] = kept
            _save_saved_covers_db(db)

    if safe_local_fpath:
        fnames_to_invalidate.append(os.path.basename(safe_local_fpath))
        if os.path.exists(safe_local_fpath):
            try:
                os.remove(safe_local_fpath)
            except OSError as e_rm:
                print(f"Warning removing deleted cover {raw_local_part}: {e_rm}")

    invalidate_cdn_cache(filenames=fnames_to_invalidate, url_matches=urls_to_invalidate, flush_db=True)
    return {"success": True}

@app.get("/api/standard-frame-preview")
def api_standard_frame_preview(
    url: str = Query(..., description="Raw product image URL"),
    shop_name: Optional[str] = Query("MEGATOOL"),
    badge_text: Optional[str] = Query("มีสต็อกพร้อมส่งทันที"),
    v: Optional[str] = Query(""),
):
    """Fast WYSIWYG 1200x1200 Standard Shop Frame preview using exact pixel-tight placement.
    Strictly whitelists product image domains to prevent SSRF."""
    import hashlib
    from urllib.parse import urlparse
    from app.image_service import STANDARD_FRAME_LAYOUT_VER

    clean_u = (url or "").strip()
    if not clean_u:
        raise HTTPException(status_code=400, detail="Missing image URL")

    ALLOWED_PREVIEW_HOSTS = {"shop.ktw.co.th", "res.cloudinary.com", "iili.io", "freeimage.host", "uguu.se"}
    if clean_u.startswith("/static/covers/"):
        local_src = _safe_cover_path(clean_u.split("/static/covers/", 1)[-1].split("?")[0])
        if not local_src or not os.path.exists(local_src):
            raise HTTPException(status_code=404, detail="Local image not found")
        src_target = local_src
    else:
        parsed = urlparse(clean_u)
        if parsed.scheme not in ("http", "https") or (parsed.hostname or "").lower() not in ALLOWED_PREVIEW_HOSTS:
            raise HTTPException(status_code=400, detail="Disallowed image host")
        src_target = clean_u

    s_name = (shop_name or "MEGATOOL").strip() or "MEGATOOL"
    b_text = (badge_text or "มีสต็อกพร้อมส่งทันที").strip() or "มีสต็อกพร้อมส่งทันที"
    key_hash = hashlib.md5(f"{clean_u}|{s_name}|{b_text}|{STANDARD_FRAME_LAYOUT_VER}".encode("utf-8")).hexdigest()[:14]
    cache_fn = f"stdprev_{key_hash}.jpg"
    cache_path = _safe_cover_path(cache_fn)
    if not cache_path:
        raise HTTPException(status_code=400, detail="Invalid cache key")

    cache_headers = {"Cache-Control": "public, max-age=86400"}
    if os.path.exists(cache_path) and os.path.getsize(cache_path) > 4000:
        return FileResponse(cache_path, media_type="image/jpeg", headers=cache_headers)

    with _get_cover_file_lock(cache_fn):
        if os.path.exists(cache_path) and os.path.getsize(cache_path) > 4000:
            return FileResponse(cache_path, media_type="image/jpeg", headers=cache_headers)
        try:
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            generate_cover(
                src_target,
                cache_path,
                badge_text=b_text,
                shop_name=s_name,
                overwrite=True,
                template_type="standard",
                hd_scale=1,
            )
            if os.path.exists(cache_path) and os.path.getsize(cache_path) > 4000:
                return FileResponse(cache_path, media_type="image/jpeg", headers=cache_headers)
        except Exception as e_prev:
            print(f"Standard frame preview warning ({clean_u[:60]}): {e_prev}")
            raise HTTPException(status_code=502, detail="Failed to render preview")
    raise HTTPException(status_code=500, detail="Preview render produced empty file")


@app.post("/api/preview-cover")
def api_preview_cover(req: PreviewRequest, user: dict = Depends(require_auth)):
    import hashlib
    brand = req.brand or detect_brand_from_sku(req.sku)
    shop_str = re.sub(r'[^a-zA-Z0-9]', '', (req.shop_name or 'MEGATOOL').lower()) or 'megatool'
    tmpl_type = req.template_type or "standard"
    source_img_url = (req.image_url or "").strip()
    if not source_img_url or not source_img_url.startswith("http") or "/static/covers/" in source_img_url:
        try:
            det = get_product_detail(req.sku) or {}
            raw_imgs = extract_product_images(det)
            if raw_imgs:
                source_img_url = raw_imgs[0]
        except Exception as e_det:
            print(f"Preview source fallback lookup error ({req.sku}): {e_det}")
    from app.image_service import AUTO_SPEC_TYPO_VER, STANDARD_FRAME_LAYOUT_VER
    typo_ver = f"_{AUTO_SPEC_TYPO_VER}" if tmpl_type == "auto_spec" else f"_{STANDARD_FRAME_LAYOUT_VER}"
    custom_str = f"{brand}_{req.custom_category}_{req.custom_hero_pills}_{req.custom_spec_cards}_{req.custom_trust_s1}_{req.custom_trust_s2}"
    url_hash = hashlib.md5(f"{source_img_url}_{shop_str}_{tmpl_type}{typo_ver}_{req.badge_text}_{req.custom_model}_{custom_str}".encode('utf-8')).hexdigest()[:8]
    safe_sku = _safe_sku_for_filename(req.sku)
    output_filename = f"{safe_sku}_{shop_str}_{tmpl_type}_{url_hash}_preview.jpg"
    output_path = os.path.join("app/static/covers", output_filename)
    
    # Fast Disk Cache for Standard Angle Templates: 0ms return if already generated
    if tmpl_type == "standard" and os.path.exists(output_path) and os.path.getsize(output_path) > 5000:
        return {"preview_url": f"/static/covers/{output_filename}", "cdn_url": get_cached_cdn_url(output_filename)}

    try:
        # Invalidate any stale CDN cache entry before re-rendering this exact filename
        invalidate_cdn_cache(filenames=[output_filename], flush_db=False)
        generate_cover(
            source_img_url,
            output_path,
            brand=brand,
            sku=req.sku,
            badge_text=req.badge_text,
            custom_footer=req.custom_footer,
            shop_name=req.shop_name or "MEGATOOL",
            overwrite=True,
            template_type=tmpl_type,
            custom_model=req.custom_model,
            custom_category=req.custom_category,
            custom_hero_pills=req.custom_hero_pills,
            custom_spec_cards=req.custom_spec_cards,
            custom_trust_s1=req.custom_trust_s1,
            custom_trust_s2=req.custom_trust_s2
        )
        t_stamp = int(time.time())
        preview_url = f"/static/covers/{output_filename}?t={t_stamp}"

        clear_image_caches()
        gc.collect()

        cdn_uploaded = None
        if tmpl_type == "auto_spec":
            # Fast 8s sync CDN upload so preview NEVER stalls past Render's HTTP timeout (no 503!)
            try:
                cdn_res = upload_to_cdn(output_path, max_retries=1, force=True, timeout_override=8)
                if cdn_res and cdn_res.startswith("http") and "onrender.com" not in cdn_res:
                    cdn_uploaded = cdn_res
                    flush_cdn_cache_to_db()
            except Exception as ue:
                print("Sync CDN upload skipped:", ue)

            try:
                from datetime import datetime
                eff_preview_sid = _infer_shop_id_from_name(req.shop_name, req.shop_id)
                sc_preview_key = _saved_cover_key(req.sku, eff_preview_sid)
                with get_store_lock("saved_covers.json"):
                    db = _load_saved_covers_db(raise_on_corrupt=True)
                    if sc_preview_key not in db:
                        db[sc_preview_key] = []
                    clean_url = f"/static/covers/{output_filename}"
                    existing_entry = next(
                        (
                            c for c in db[sc_preview_key]
                            if isinstance(c, dict) and c.get("url", "").split("?")[0] == clean_url
                        ),
                        None
                    )
                    if existing_entry:
                        existing_entry["url"] = clean_url
                        existing_entry["cdn_url"] = cdn_uploaded
                        existing_entry["image_url"] = source_img_url
                        existing_entry["brand"] = brand
                        existing_entry["badge_text"] = req.badge_text
                        existing_entry["shop_name"] = req.shop_name or "MEGATOOL"
                        existing_entry["shop_id"] = eff_preview_sid
                        existing_entry["template_type"] = tmpl_type
                        existing_entry["specs"] = {
                            "custom_category": req.custom_category,
                            "custom_model": req.custom_model,
                            "custom_hero_pills": req.custom_hero_pills,
                            "custom_spec_cards": req.custom_spec_cards,
                            "custom_trust_s1": req.custom_trust_s1,
                            "custom_trust_s2": req.custom_trust_s2
                        }
                        existing_entry["created_at"] = datetime.now().isoformat()
                    else:
                        new_cover_entry = {
                            "url": clean_url,
                            "cdn_url": cdn_uploaded,
                            "sku": req.sku,
                            "image_url": source_img_url,
                            "brand": brand,
                            "badge_text": req.badge_text,
                            "shop_name": req.shop_name or "MEGATOOL",
                            "shop_id": eff_preview_sid,
                            "template_type": tmpl_type,
                            "specs": {
                                "custom_category": req.custom_category,
                                "custom_model": req.custom_model,
                                "custom_hero_pills": req.custom_hero_pills,
                                "custom_spec_cards": req.custom_spec_cards,
                                "custom_trust_s1": req.custom_trust_s1,
                                "custom_trust_s2": req.custom_trust_s2
                            },
                            "created_at": datetime.now().isoformat()
                        }
                        db[sc_preview_key].insert(0, new_cover_entry)
                        db[sc_preview_key] = db[sc_preview_key][:15]
                    _save_saved_covers_db(db)

                # Merge into cover_customizations.json (NEVER wipe unframed_images, excluded_indices, custom_image_order!)
                try:
                    with get_store_lock("cover_customizations.json"):
                        cust_data = load_json_store("cover_customizations.json", default=dict, raise_on_corrupt=True)
                        if not isinstance(cust_data, dict):
                            cust_data = {}
                        prev = cust_data.get(req.sku) if isinstance(cust_data.get(req.sku), dict) else {}
                        merged = dict(prev)
                        merged.update({
                            "custom_model": req.custom_model,
                            "custom_category": req.custom_category,
                            "custom_hero_pills": req.custom_hero_pills,
                            "custom_spec_cards": req.custom_spec_cards,
                            "custom_trust_s1": req.custom_trust_s1,
                            "custom_trust_s2": req.custom_trust_s2,
                            "shopee_title": prev.get("shopee_title") or get_custom_shopee_title(req.sku),
                            "updated_at": int(time.time())
                        })
                        cust_data[req.sku] = merged
                        save_json_store("cover_customizations.json", cust_data)
                except Exception as ce:
                    print("Auto-save cover_customizations error:", ce)

                if not cdn_uploaded:
                    _enqueue_batch_cdn_uploads([(output_path, req.sku, clean_url)], None)
            except Exception as e:
                print("Auto-save cover failed:", e)

        return {"preview_url": preview_url, "cdn_url": cdn_uploaded}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

class CollageRequest(BaseModel):
    sku: str
    image_urls: List[str]
    model_text: Optional[str] = ""
    title: Optional[str] = ""
    badge_text: Optional[str] = "มีสต็อกพร้อมส่งทันที"
    shop_name: Optional[str] = "MEGATOOL"
    font_size: Optional[int] = 34
    position: Optional[str] = "top-left"
    text_color: Optional[str] = "#FFFFFF"
    badge_style: Optional[str] = "solid"

@app.post("/api/generate-collage")
def api_generate_collage(req: CollageRequest, user: dict = Depends(require_auth)):
    import hashlib
    if not req.image_urls or len(req.image_urls) < 1:
        raise HTTPException(status_code=400, detail="กรุณาเลือกรูปภาพอย่างน้อย 1 รูปภาพครับ")
    
    clean_model = (req.model_text if req.model_text is not None else "").strip()
    clean_title = (req.title if req.title is not None else "").strip()
    clean_badge = (req.badge_text or "มีสต็อกพร้อมส่งทันที").strip()
    font_sz = int(req.font_size or 38)
    pos = (req.position or "top-left").lower().strip()
    color = (req.text_color or "#FFFFFF").strip()
    b_style = (req.badge_style or "solid").lower().strip()
    raw_hash_str = f"{req.sku}_{'_'.join(req.image_urls[:4])}_{clean_model}_{clean_title}_{clean_badge}_{font_sz}_{pos}_{color}_{b_style}"
    url_hash = hashlib.md5(raw_hash_str.encode('utf-8')).hexdigest()[:8]
    safe_sku = _safe_sku_for_filename(req.sku)
    filename = f"collage_{safe_sku}_{url_hash}.jpg"
    local_path = os.path.join("app/static/covers", filename)
    
    try:
        generate_collage(
            req.image_urls[:4],
            local_path,
            model_text=clean_model,
            title=clean_title,
            badge_text=clean_badge,
            shop_name=req.shop_name or "MEGATOOL",
            font_size=font_sz,
            position=pos,
            text_color=color,
            badge_style=b_style
        )
        
        cdn_url = upload_to_cdn(local_path, max_retries=2, force=True, fast_fail=True, timeout_override=12)
        valid_cdn = cdn_url if (cdn_url and cdn_url.startswith('http') and 'onrender.com' not in cdn_url) else None
        if valid_cdn:
            flush_cdn_cache_to_db()
        
        # Never persist ephemeral onrender.com URLs as cdn_url!
        save_custom_product_image(req.sku, f"/static/covers/{filename}", cdn_url=valid_cdn)
        
        return {
            "collage_url": f"/static/covers/{filename}",
            "cdn_url": valid_cdn,
            "filename": filename
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

class ComparisonCardRequest(BaseModel):
    items: List[dict]
    parent_title: Optional[str] = "เปรียบเทียบสเปกและฟังก์ชันแต่ละรุ่น"
    shop_name: Optional[str] = "MEGATOOL"

@app.post("/api/generate-comparison")
def api_generate_comparison(req: ComparisonCardRequest, user: dict = Depends(require_auth)):
    import hashlib
    if not req.items or len(req.items) < 2:
        raise HTTPException(status_code=400, detail="จำเป็นต้องมีสินค้าอย่างน้อย 2 รุ่นเพื่อสร้างตารางเปรียบเทียบ")
    
    items_sig = "_".join([f"{item.get('sku', '')}:{item.get('price', '')}:{item.get('name', '')}" for item in req.items])
    url_hash = hashlib.md5(f"{items_sig}_{req.parent_title}_{time.time()}".encode('utf-8')).hexdigest()[:8]
    filename = f"comparison_{url_hash}.jpg"
    local_path = os.path.join("app/static/covers", filename)
    
    try:
        generate_comparison_card(
            req.items,
            local_path,
            parent_title=req.parent_title or "เปรียบเทียบสเปกและฟังก์ชันแต่ละรุ่น",
            shop_name=req.shop_name or "MEGATOOL"
        )
        
        cdn_url = upload_to_cdn(local_path, max_retries=2, force=True, fast_fail=True, timeout_override=12)
        valid_cdn = cdn_url if (cdn_url and cdn_url.startswith('http') and 'onrender.com' not in cdn_url) else None
        if valid_cdn:
            flush_cdn_cache_to_db()
        
        return {
            "card_url": f"/static/covers/{filename}",
            "cdn_url": valid_cdn,
            "filename": filename
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

class ExportItem(BaseModel):
    sku: str
    price: Optional[float] = None
    badge: Optional[str] = None
    variation_name: Optional[str] = None
    shopee_title: Optional[str] = None
    selected_image: Optional[str] = None
    selected_images: Optional[List[str]] = None
    use_template: Optional[bool] = True
    template_type: Optional[str] = "auto_spec"
    unframed_images: Optional[List[str]] = None
    custom_model: Optional[str] = None
    custom_category: Optional[str] = None
    custom_hero_pills: Optional[List[str]] = None
    custom_spec_cards: Optional[List[Dict[str, Any]]] = None
    custom_trust_s1: Optional[str] = None
    custom_trust_s2: Optional[str] = None
    shopee_url: Optional[str] = None
    group_id: Optional[str] = None
    group_parent_title: Optional[str] = None
    group_tier_name: Optional[str] = None

class ExportRequest(BaseModel):
    items: List[ExportItem]
    filename: Optional[str] = "Shopee_Mass_Upload_Batch_Auto.xlsx"
    shop_id: Optional[str] = "shop_1"
    shop_name: Optional[str] = None
    is_variation_group: Optional[bool] = False
    export_mode: Optional[str] = "smart_mixed"
    parent_title: Optional[str] = None
    variation_group_name: Optional[str] = "รุ่นสินค้า"
    comparison_card_url: Optional[str] = None
    include_comparison: Optional[bool] = True

export_tasks = {}
_EXPORT_TASKS_LOCK = threading.Lock()


def _prune_old_exports():
    now = time.time()
    with _EXPORT_TASKS_LOCK:
        stale_ids = [tid for tid, t in export_tasks.items() if now - float(t.get("created_at") or 0) > 3600]
        for tid in stale_ids:
            export_tasks.pop(tid, None)
    try:
        static_dir = "app/static"
        for fn in os.listdir(static_dir):
            if fn.lower().endswith(".xlsx") and fn.startswith("Shopee_Mass_Upload_"):
                fp = os.path.join(static_dir, fn)
                if os.path.isfile(fp) and now - os.path.getmtime(fp) > 7200:
                    try:
                        os.remove(fp)
                    except OSError:
                        pass
    except Exception:
        pass


def _build_content_disposition(safe_name: str) -> str:
    ascii_name = re.sub(r'[^a-zA-Z0-9._-]', '_', safe_name) or "Shopee_Export.xlsx"
    encoded = urllib.parse.quote(safe_name)
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded}"


class PrepareExportItemRequest(BaseModel):
    item: ExportItem
    shop_id: Optional[str] = "shop_1"
    shop_name: Optional[str] = None


@app.post("/api/export/prepare-item")
def api_export_prepare_item(req: PrepareExportItemRequest, request: Request, authorization: Optional[str] = Header(None)):
    """Prepares & caches 1 SKU's images to permanent CDN + Neon so large batch exports never OOM or 404."""
    require_auth(request, authorization)
    sid = req.shop_id or "shop_1"
    target_shop = get_shop(sid)
    eff_shop_name = req.shop_name or target_shop.get("brand_display") or "MEGATOOL"
    res = prepare_single_export_item(req.item.dict(), shop_name=eff_shop_name, shop_id=sid)
    return res


@app.post("/api/export")
def api_export(req: ExportRequest, request: Request, authorization: Optional[str] = Header(None)):
    require_auth(request, authorization)
    if not req.items:
        raise HTTPException(status_code=400, detail="No items to export")
    _prune_old_exports()
    items_data = [item.dict() for item in req.items]
    sid = req.shop_id or "shop_1"
    target_shop = get_shop(sid)
    eff_shop_name = req.shop_name or target_shop.get("brand_display") or "MEGATOOL"
    
    task_id = str(uuid.uuid4())[:12]
    # Build unique per-task safe filename so concurrent exports NEVER overwrite each other!
    raw_base = os.path.basename(str(req.filename or "Shopee_Mass_Upload_Batch_Auto.xlsx").replace("\\", "/"))
    safe_stem = re.sub(r'[^a-zA-Z0-9._-]', '_', os.path.splitext(raw_base)[0]).lstrip('.') or "Shopee_Mass_Upload_Batch"
    unique_export_filename = f"{safe_stem}_{task_id}.xlsx"

    with _EXPORT_TASKS_LOCK:
        export_tasks[task_id] = {
            "status": "processing",
            "current": 0,
            "total": len(items_data),
            "percent": 0,
            "sku": "",
            "download_url": None,
            "warnings": [],
            "uguu_count": 0,
            "created_at": time.time()
        }

    def run_worker():
        def progress(cur, tot, sku):
            with _EXPORT_TASKS_LOCK:
                if task_id in export_tasks:
                    export_tasks[task_id]["current"] = cur
                    export_tasks[task_id]["total"] = tot
                    export_tasks[task_id]["percent"] = min(int((cur / max(tot, 1)) * 95), 95)
                    export_tasks[task_id]["sku"] = sku

        try:
            eff_export_mode = req.export_mode or ("variations" if req.is_variation_group else "smart_mixed")
            export_meta = {}
            file_url = export_shopee_batch(
                items_data, 
                unique_export_filename, 
                shop_name=eff_shop_name,
                is_variation_group=req.is_variation_group or False,
                export_mode=eff_export_mode,
                parent_title=req.parent_title,
                variation_group_name=req.variation_group_name or "รุ่นสินค้า",
                comparison_card_url=req.comparison_card_url,
                include_comparison=req.include_comparison if req.include_comparison is not None else True,
                progress_callback=progress,
                shop_id=sid,
                meta_out=export_meta,
            )
            exp_fname = os.path.basename(file_url)
            try:
                import base64
                exp_local = os.path.join("app/static", exp_fname)
                if os.path.exists(exp_local):
                    with open(exp_local, "rb") as ef:
                        save_json_store("last_shopee_export.json", {
                            "filename": exp_fname,
                            "b64": base64.b64encode(ef.read()).decode("ascii"),
                            "created_at": time.time()
                        })
            except Exception as be:
                print("Backup last_shopee_export warning:", be)
            # CRITICAL: Set download_url, warnings & 100% BEFORE setting status="completed"
            with _EXPORT_TASKS_LOCK:
                export_tasks[task_id]["download_url"] = f"/api/download-export/{exp_fname}"
                export_tasks[task_id]["warnings"] = export_meta.get("warnings", [])
                export_tasks[task_id]["uguu_count"] = export_meta.get("uguu_count", 0)
                export_tasks[task_id]["current"] = len(items_data)
                export_tasks[task_id]["total"] = len(items_data)
                export_tasks[task_id]["percent"] = 100
                export_tasks[task_id]["sku"] = ""
                export_tasks[task_id]["status"] = "completed"
        except Exception as e:
            print(f"Export task {task_id} failed:", e)
            with _EXPORT_TASKS_LOCK:
                export_tasks[task_id]["status"] = "error"
                export_tasks[task_id]["message"] = str(e)

    threading.Thread(target=run_worker, daemon=True).start()
    return {"task_id": task_id}

@app.get("/api/export-progress/{task_id}")
def api_export_progress(task_id: str, user: dict = Depends(require_auth)):
    with _EXPORT_TASKS_LOCK:
        task = dict(export_tasks[task_id]) if task_id in export_tasks else None
    if not task:
        raise HTTPException(status_code=404, detail="Export task not found")
    return task

@app.get("/api/download-export/latest")
def api_download_latest_export_landing():
    """Returns a harmless HTML page so embedded webviews stuck on /latest never loop-download attachments."""
    from fastapi.responses import HTMLResponse
    return HTMLResponse(
        """<!doctype html><html lang="th"><head><meta charset="utf-8"><title>Shopee Export</title></head>
        <body style="font-family:sans-serif;background:#111;color:#eee;display:flex;align-items:center;justify-content:center;height:100vh;margin:0">
          <div style="text-align:center;max-width:420px;padding:24px;border:1px solid #333;border-radius:12px;background:#1a1a1a">
            <h3 style="margin-top:0;color:#4ade80">หยุดการดาวน์โหลดซ้ำเรียบร้อยแล้ว</h3>
            <p style="color:#aaa;font-size:14px">ลิงก์นี้ถูกปิดการดาวน์โหลดอัตโนมัติแล้ว คุณสามารถปิดแผงนี้ได้เลย หรือกดดาวน์โหลดแบบครั้งเดียวจากปุ่มด้านล่าง</p>
            <a href="/api/download-export/latest-file" style="display:inline-block;margin-top:12px;padding:10px 18px;background:#f97316;color:#fff;text-decoration:none;border-radius:8px;font-weight:bold">ดาวน์โหลดไฟล์ล่าสุด (1 ครั้ง)</a>
          </div>
        </body></html>""",
        status_code=200
    )

@app.get("/api/download-export/latest-file")
def api_download_latest_export(user: dict = Depends(require_auth)):
    """Downloads the most recently generated Shopee Excel directly from Neon-backed last_shopee_export.json."""
    try:
        import base64
        bdata = load_json_store("last_shopee_export.json", default=dict)
        if isinstance(bdata, dict) and bdata.get("filename") and bdata.get("b64"):
            safe_name = os.path.basename(bdata["filename"])
            if safe_name.lower().endswith(".xlsx"):
                local_path = os.path.join("app/static", safe_name)
                if not os.path.exists(local_path):
                    os.makedirs(os.path.dirname(local_path), exist_ok=True)
                    with open(local_path, "wb") as out_f:
                        out_f.write(base64.b64decode(bdata["b64"]))
                return FileResponse(
                    local_path,
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    filename=safe_name,
                    headers={
                        "Content-Disposition": _build_content_disposition(safe_name),
                        "Cache-Control": "no-store"
                    }
                )
    except Exception as e:
        print("Download latest export failed:", e)
    raise HTTPException(status_code=404, detail="ยังไม่พบไฟล์ Excel ล่าสุด กรุณากดสร้างไฟล์ใหม่ครับ")

@app.get("/api/download-export/{filename}")
def api_download_export(filename: str, user: dict = Depends(require_auth)):
    safe_name = os.path.basename(filename.replace("\\", "/"))
    if not safe_name or safe_name != filename or ".." in safe_name or not safe_name.lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="Invalid export filename")
    static_real = os.path.realpath("app/static")
    local_path = os.path.realpath(os.path.join(static_real, safe_name))
    if not local_path.startswith(static_real + os.sep):
        raise HTTPException(status_code=400, detail="Invalid export filename")
    if not os.path.exists(local_path):
        try:
            import base64
            bdata = load_json_store("last_shopee_export.json", default=dict)
            if isinstance(bdata, dict) and bdata.get("filename") == safe_name and bdata.get("b64"):
                os.makedirs(os.path.dirname(local_path), exist_ok=True)
                with open(local_path, "wb") as out_f:
                    out_f.write(base64.b64decode(bdata["b64"]))
        except Exception as re_err:
            print("Recover export from Neon backup failed:", re_err)
    if not os.path.exists(local_path):
        raise HTTPException(status_code=404, detail="ไม่พบไฟล์ Excel นี้แล้ว กรุณากดสร้างไฟล์ใหม่อีกครั้ง")
    return FileResponse(
        local_path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=safe_name,
        headers={
            "Content-Disposition": _build_content_disposition(safe_name),
            "Cache-Control": "no-store"
        }
    )

class BatchAutoSpecRequest(BaseModel):
    shop_id: Optional[str] = "shop_1"
    shop_name: Optional[str] = "MEGATOOL"
    skus: Optional[List[str]] = None
    items: Optional[List[dict]] = None
    force_regenerate: Optional[bool] = False

@app.post("/api/cart/batch-auto-spec")
def api_batch_auto_spec_cart(req: BatchAutoSpecRequest, user: dict = Depends(require_auth)):
    """Generates Ultra-HD 2400x2400 Auto-Spec covers for all items in the cart, uploads to CDN, and saves 100% online."""
    import hashlib
    from datetime import datetime
    from app.ktw_service import prefetch_product_details
    from app.image_service import get_auto_cover_defaults, AUTO_SPEC_TYPO_VER, enrich_spec_cards, is_stale_truncated_category

    sid = req.shop_id or "shop_1"
    s_name = req.shop_name or ("BIGPOWER TOOLS" if sid == "shop_2" else "MEGATOOL")

    with get_store_lock("cart.json"):
        cart_data = load_json_store("cart.json", default=lambda: {"shop_1": [], "shop_2": []}, raise_on_corrupt=True)
        if not isinstance(cart_data, dict):
            cart_data = {"shop_1": [], "shop_2": []}
        if req.items and isinstance(req.items, list) and len(req.items) > 0:
            if not req.skus or len(req.items) >= len(cart_data.get(sid, [])):
                cart_data[sid] = req.items
                save_json_store("cart.json", cart_data)
            else:
                # Upsert targeted items without ever overwriting other SKUs in cart.json
                cur_list = list(cart_data.get(sid, []))
                by_sku = {it.get("sku"): idx for idx, it in enumerate(cur_list) if isinstance(it, dict) and it.get("sku")}
                changed_up = False
                for incoming in req.items:
                    if not isinstance(incoming, dict) or not incoming.get("sku"):
                        continue
                    if incoming["sku"] not in by_sku:
                        cur_list.append(incoming)
                        by_sku[incoming["sku"]] = len(cur_list) - 1
                        changed_up = True
                if changed_up:
                    cart_data[sid] = cur_list
                    save_json_store("cart.json", cart_data)
        items_snapshot = [dict(it) for it in (cart_data.get(sid, []) or []) if isinstance(it, dict)]

    if not items_snapshot:
        return {"success": True, "processed": 0, "items": [], "saved_covers": _filter_saved_covers_for_shop(_load_saved_covers_db(), sid)}

    cust_db = load_json_store("cover_customizations.json", default=dict)
    if not isinstance(cust_db, dict):
        cust_db = {}

    target_skus = set(req.skus) if req.skus else {it.get("sku") for it in items_snapshot if it.get("sku")}
    prefetch_product_details(list(target_skus))
    bg_upload_jobs = []
    fnames_invalidated = []
    new_cover_entries = {}
    item_patches = {}

    def _is_edited_cover_url(u_val) -> bool:
        s = str(u_val or "").lower()
        return any(tok in s for tok in ("/static/covers/", "iili.io/", "pomf2.lain.la/f/", "pixhost.to/images/", "uguu.se"))

    def _process_cart_item(item):
        sku = item.get("sku")
        if not sku or sku not in target_skus:
            return False

        if item.get("use_template") is False and not req.force_regenerate:
            return False

        try:
            detail = get_product_detail(sku) or {}
            user_ordered_imgs = item.get("custom_image_order") or item.get("all_images")
            if user_ordered_imgs and isinstance(user_ordered_imgs, list) and len(user_ordered_imgs) > 0:
                raw_user_imgs = [u for u in user_ordered_imgs if u and not _is_edited_cover_url(u)]
                imgs = raw_user_imgs if raw_user_imgs else extract_product_images(detail)
            else:
                imgs = extract_product_images(detail)

            raw_img = imgs[0] if imgs else (item.get("image") or item.get("selected_image") or "")
            if _is_edited_cover_url(raw_img):
                if imgs:
                    raw_img = imgs[0]
            if not raw_img:
                return False

            brand = item.get("brand") or clean_brand_name(detail.get("manufacturer"), sku)
            cust_item = cust_db.get(sku) if isinstance(cust_db.get(sku), dict) else {}
            defaults = get_auto_cover_defaults(sku, detail=detail, shop_name=s_name)
            c_model = cust_item.get("custom_model") or item.get("custom_model") or defaults.get("model_name")
            raw_saved_cat = cust_item.get("custom_category") or item.get("custom_category")
            if raw_saved_cat and not is_stale_truncated_category(raw_saved_cat, c_model or ""):
                c_cat = raw_saved_cat
            else:
                c_cat = defaults.get("category_title")
            c_pills = cust_item.get("custom_hero_pills") or item.get("custom_hero_pills") or defaults.get("hero_pills")
            saved_cards = cust_item.get("custom_spec_cards") or item.get("custom_spec_cards")
            c_cards = enrich_spec_cards(saved_cards, defaults.get("spec_cards")) if saved_cards else defaults.get("spec_cards")
            c_s1 = cust_item.get("custom_trust_s1") or item.get("custom_trust_s1") or defaults.get("trust_s1")
            c_s2 = cust_item.get("custom_trust_s2") or item.get("custom_trust_s2") or defaults.get("trust_s2")
            badge = item.get("badge") or "มีสต็อกพร้อมส่งทันที"

            shop_str = re.sub(r'[^a-zA-Z0-9]', '', s_name).lower()[:12] or "megatool"
            extra_hash = f"{brand}_{c_model}_{c_cat}_{c_pills}_{c_cards}_{c_s1}_{c_s2}"
            url_hash = hashlib.md5(f"{raw_img}_{badge}_{s_name}_auto_spec_{AUTO_SPEC_TYPO_VER}_{extra_hash}".encode('utf-8')).hexdigest()[:8]
            safe_sku = _safe_sku_for_filename(sku)
            out_fn = f"{safe_sku}_{shop_str}_auto_spec_{url_hash}_preview.jpg"
            out_path = os.path.join("app/static/covers", out_fn)
            clean_url = f"/static/covers/{out_fn}"

            fnames_invalidated.append(out_fn)
            generate_cover(
                raw_img,
                out_path,
                brand=brand,
                sku=sku,
                badge_text=badge,
                shop_name=s_name,
                overwrite=True,
                template_type="auto_spec",
                custom_model=c_model,
                custom_category=c_cat,
                custom_hero_pills=c_pills,
                custom_spec_cards=c_cards,
                custom_trust_s1=c_s1,
                custom_trust_s2=c_s2
            )

            entry = {
                "url": clean_url,
                "cdn_url": None,
                "sku": sku,
                "image_url": raw_img,
                "brand": brand,
                "badge_text": badge,
                "shop_name": s_name,
                "shop_id": sid,
                "template_type": "auto_spec",
                "specs": {
                    "custom_category": c_cat,
                    "custom_model": c_model,
                    "custom_hero_pills": c_pills,
                    "custom_spec_cards": c_cards,
                    "custom_trust_s1": c_s1,
                    "custom_trust_s2": c_s2
                },
                "created_at": datetime.now().isoformat()
            }
            sc_batch_key = _saved_cover_key(sku, sid)
            new_cover_entries[sc_batch_key] = (clean_url, entry)
            bg_upload_jobs.append((out_path, sku, clean_url))

            excl_set = set(item.get("excluded_indices") or cust_item.get("excluded_indices") or [])
            extra_angles = [u for i_u, u in enumerate(imgs) if i_u > 0 and i_u not in excl_set][:8]
            patch_fields = {
                "selected_image": clean_url,
                "image": clean_url,
                "cdn_url": None,
                "use_template": True,
                "template_type": "auto_spec",
                "manual_original_cover": False,
                "original_cover_url": None,
                "all_images": imgs,
                "images": imgs,
                "selected_images": [clean_url] + extra_angles,
                "custom_model": c_model,
                "custom_category": c_cat,
                "custom_hero_pills": c_pills,
                "custom_spec_cards": c_cards,
            }
            item.update(patch_fields)
            item_patches[sku] = patch_fields
            clear_image_caches()
            gc.collect()
            return True
        except Exception as e:
            print(f"Batch Auto-Spec failed for {sku}: {e}")
            return False

    processed_count = 0
    for it in items_snapshot:
        if _process_cart_item(it):
            processed_count += 1

    if fnames_invalidated:
        invalidate_cdn_cache(filenames=fnames_invalidated, flush_db=True)

    # Atomic read-modify-write under store locks so _batch_cdn_worker_loop updates are NEVER overwritten!
    with get_store_lock("saved_covers.json"):
        fresh_saved_db = _load_saved_covers_db(raise_on_corrupt=True)
        for sc_batch_key, (clean_url, entry) in new_cover_entries.items():
            existing_list = fresh_saved_db.get(sc_batch_key, [])
            if not isinstance(existing_list, list):
                existing_list = []
            existing_list = [
                c for c in existing_list
                if not (isinstance(c, dict) and c.get("url", "").split("?")[0] == clean_url)
            ]
            existing_list.insert(0, entry)
            fresh_saved_db[sc_batch_key] = existing_list[:15]
        if new_cover_entries:
            clean_db = {k: _deduplicate_sku_covers(v) for k, v in fresh_saved_db.items()}
            save_json_store("saved_covers.json", clean_db)
            fresh_saved_db = clean_db

    with get_store_lock("cart.json"):
        fresh_cart = load_json_store("cart.json", default=lambda: {"shop_1": [], "shop_2": []}, raise_on_corrupt=True)
        if not isinstance(fresh_cart, dict):
            fresh_cart = {"shop_1": [], "shop_2": []}
        fresh_items = fresh_cart.get(sid, [])
        if item_patches and isinstance(fresh_items, list):
            for fi in fresh_items:
                if isinstance(fi, dict) and fi.get("sku") in item_patches:
                    fi.update(item_patches[fi["sku"]])
            fresh_cart[sid] = fresh_items
            save_json_store("cart.json", fresh_cart)

    if bg_upload_jobs:
        _enqueue_batch_cdn_uploads(bg_upload_jobs, sid)

    return {
        "success": True,
        "processed": processed_count,
        "items": fresh_items if isinstance(fresh_items, list) and fresh_items else items_snapshot,
        "saved_covers": _filter_saved_covers_for_shop(fresh_saved_db, sid)
    }


import queue as _stdlib_queue
_BATCH_CDN_Q = _stdlib_queue.Queue()
_BATCH_CDN_WORKER_STARTED = False
_BATCH_CDN_LOCK = threading.Lock()


def _enqueue_batch_cdn_uploads(jobs, target_sid):
    global _BATCH_CDN_WORKER_STARTED
    for fpath, target_sku, target_clean_url in jobs:
        _BATCH_CDN_Q.put((fpath, target_sku, target_clean_url, target_sid))
    with _BATCH_CDN_LOCK:
        if not _BATCH_CDN_WORKER_STARTED:
            _BATCH_CDN_WORKER_STARTED = True
            threading.Thread(target=_batch_cdn_worker_loop, daemon=True).start()


def _batch_cdn_worker_loop():
    while True:
        try:
            fpath, target_sku, target_clean_url, target_sid = _BATCH_CDN_Q.get()
            try:
                cdn_res = upload_to_cdn(fpath, max_retries=2, force=True)
                if cdn_res and cdn_res.startswith("http") and "onrender.com" not in cdn_res:
                    flush_cdn_cache_to_db()
                    with get_store_lock("saved_covers.json"):
                        cur_db = _load_saved_covers_db(raise_on_corrupt=True)
                        sc_bg_key = _saved_cover_key(target_sku, target_sid or "shop_1")
                        if sc_bg_key in cur_db:
                            for it in cur_db[sc_bg_key]:
                                if isinstance(it, dict) and it.get("url", "").split("?")[0] == target_clean_url:
                                    it["cdn_url"] = cdn_res
                                    break
                            _save_saved_covers_db(cur_db)
                    try:
                        with get_store_lock("cart.json"):
                            c_all = load_json_store("cart.json", default=dict, raise_on_corrupt=True)
                            if isinstance(c_all, dict):
                                changed = False
                                shop_keys = [target_sid] if target_sid else list(c_all.keys())
                                for s_k in shop_keys:
                                    for ci in (c_all.get(s_k) or []):
                                        if isinstance(ci, dict) and ci.get("sku") == target_sku and str(ci.get("selected_image", "")).split("?")[0] == target_clean_url:
                                            ci["cdn_url"] = cdn_res
                                            changed = True
                                if changed:
                                    save_json_store("cart.json", c_all)
                    except Exception as e_cart:
                        print(f"Background CDN cart update warning ({target_sku}): {e_cart}")
            except Exception as ue:
                print(f"Background batch CDN upload skipped for {target_sku}: {ue}")
            finally:
                _BATCH_CDN_Q.task_done()
        except Exception as e_loop:
            print(f"Background CDN worker loop warning: {e_loop}")
            time.sleep(1)

@app.get("/api/db/status")
def api_db_status(request: Request, authorization: Optional[str] = Header(None)):
    require_auth(request, authorization)
    return get_db_status()

@app.get("/api/ktw/auth-status")
def api_ktw_auth_status(request: Request, authorization: Optional[str] = Header(None)):
    require_auth(request, authorization)
    from app.ktw_service import refresh_token, get_product_detail, _get_auth_data
    ad = _get_auth_data()
    tok = refresh_token()
    probe = get_product_detail("P171-WARRIOR130", force_refresh=True) or {}
    pr = probe.get("price")
    return {
        "username": ad.get("username"),
        "has_token": bool(tok),
        "probe_sku": "P171-WARRIOR130",
        "probe_price": pr,
        "prices_working": bool(isinstance(pr, dict) and float(pr.get("value") or 0) > 0)
    }

@app.get("/api/stats")
def api_stats():
    return {
        "total_catalog": 96280,
        "in_stock_catalog": 52792,
        "brands": [
            {"name": "Makita", "count": 17203, "color": "teal"},
            {"name": "POLO", "count": 4890, "color": "red"},
            {"name": "Karcher", "count": 8065, "color": "yellow"},
            {"name": "Nachi", "count": 5445, "color": "red"},
            {"name": "Force", "count": 2898, "color": "blue"},
            {"name": "DongCheng", "count": 2781, "color": "indigo"},
            {"name": "INGCO", "count": 1956, "color": "orange"},
            {"name": "3M", "count": 1500, "color": "rose"}
        ]
    }
