import os
import sys
import json
import re
import threading
import uuid
import time
from fastapi import FastAPI, Query, HTTPException, Request, Response, Depends, Header, UploadFile, File
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from typing import List, Optional, Dict, Any

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from app.ktw_service import search_products, get_product_detail, extract_product_images, detect_brand_from_sku
from app.image_service import (
    generate_cover, generate_collage, generate_comparison_card, upload_to_cdn,
    save_custom_product_image, get_custom_product_images, delete_custom_product_image
)
from app.shopee_service import export_shopee_batch
from app.auth_service import verify_user, create_token, verify_token
from app.shop_service import get_all_shops, get_shop, save_shop
from app.listed_service import (
    get_all_listed, get_listed_product, save_listed_product,
    delete_listed_product, get_dashboard_summary, update_listed_product_price,
    clone_product_to_shop
)
from app.title_service import (
    save_custom_shopee_title, get_custom_shopee_title,
    get_all_custom_shopee_titles, import_shopee_titles_from_excel,
    delete_custom_shopee_title
)
from app.storage_service import save_json_store, sync_all_from_db_to_disk, get_db_status

from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="KTW to Shopee Automation Center")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Ensure static folders and hydrate persistent stores from Neon PostgreSQL if configured
os.makedirs("app/static/covers", exist_ok=True)
sync_all_from_db_to_disk()

SAVED_COVERS_FILE = "app/data/saved_covers.json"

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

def _load_saved_covers_db() -> dict:
    if os.path.exists(SAVED_COVERS_FILE):
        try:
            with open(SAVED_COVERS_FILE, "r", encoding="utf-8") as f:
                raw_db = json.load(f)
                if isinstance(raw_db, dict):
                    return {k: _deduplicate_sku_covers(v) for k, v in raw_db.items()}
        except Exception:
            pass
    return {}

def _save_saved_covers_db(db: dict):
    os.makedirs(os.path.dirname(SAVED_COVERS_FILE), exist_ok=True)
    clean_db = {k: _deduplicate_sku_covers(v) for k, v in (db or {}).items()}
    save_json_store("saved_covers.json", clean_db)

_COVER_HEAL_SEMAPHORE = threading.Semaphore(2)
_COVER_FILE_LOCKS = {}
_COVER_LOCKS_GUARD = threading.Lock()

def _get_cover_file_lock(fname: str) -> threading.Lock:
    with _COVER_LOCKS_GUARD:
        lk = _COVER_FILE_LOCKS.get(fname)
        if lk is None:
            lk = threading.Lock()
            _COVER_FILE_LOCKS[fname] = lk
        return lk

def _extract_sku_from_cover_filename(filename: str) -> str:
    # Handles SKUs containing underscores (e.g. DC-DCJZ1202I_E_megatool_auto_spec_xxxx_preview.jpg)
    m = re.split(r'_(?:megatool|bigpower|bigpowertools|auto_spec|standard)_', filename, maxsplit=1, flags=re.IGNORECASE)
    if len(m) >= 2 and m[0]:
        return m[0]
    return filename.split("_")[0]

@app.get("/static/covers/{filename}")
def serve_cover_image(filename: str):
    file_path = os.path.join("app/static/covers", filename)
    cache_headers = {"Cache-Control": "public, max-age=86400"}
    if os.path.exists(file_path) and os.path.getsize(file_path) > 5000:
        return FileResponse(file_path, media_type="image/jpeg", headers=cache_headers)

    # Per-filename lock prevents duplicate concurrent generation (e.g. main canvas + thumbnail hitting same URL)
    # and global Semaphore(2) prevents 19-thread OOM crashes on Render 512MB Free Tier!
    file_lock = _get_cover_file_lock(filename)
    with file_lock:
        # Re-check disk after acquiring per-file lock (another thread may have just finished writing it!)
        if os.path.exists(file_path) and os.path.getsize(file_path) > 5000:
            return FileResponse(file_path, media_type="image/jpeg", headers=cache_headers)
        elif os.path.exists(file_path):
            try:
                os.remove(file_path)
            except Exception:
                pass

        # Fast-path #1: Check Neon-hydrated cdn_cache.json for any filename (covers + gallery angles)
        try:
            from app.image_service import get_cached_cdn_url
            cached_cdn_fast = get_cached_cdn_url(filename)
            if cached_cdn_fast and cached_cdn_fast.startswith("https://iili.io/"):
                from fastapi.responses import RedirectResponse
                return RedirectResponse(cached_cdn_fast, status_code=302)
        except Exception:
            pass

        # Fast-path #2: Check gallery_angle_map.json so gallery angles (#2-#9) self-heal to the EXACT angle (never Cover #1!)
        try:
            gmap_p = os.path.join("app/data", "gallery_angle_map.json")
            if os.path.exists(gmap_p):
                with open(gmap_p, "r", encoding="utf-8") as gf:
                    gmap = json.load(gf)
                g_info = gmap.get(filename) if isinstance(gmap, dict) else None
                if isinstance(g_info, dict) and g_info.get("raw_url"):
                    os.makedirs(os.path.dirname(file_path), exist_ok=True)
                    with _COVER_HEAL_SEMAPHORE:
                        if not g_info.get("use_template", True):
                            from app.image_service import fetch_image_safe
                            im_raw = fetch_image_safe(g_info["raw_url"])
                            im_raw.convert("RGB").save(file_path, "JPEG", quality=92)
                        else:
                            from app.image_service import generate_cover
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
            print(f"Gallery angle self-heal error for {filename}:", g_err)

        # Self-Healing: Re-generate on demand if missing after container deploy/reboot
        db = _load_saved_covers_db()
        clean_target = f"/static/covers/{filename}"
        matched_entry = None
        for sku, items in db.items():
            for item in items:
                u = (item.get("url") if isinstance(item, dict) else str(item)).split("?")[0]
                if u == clean_target or filename in u:
                    matched_entry = item
                    break
            if matched_entry:
                break

        # Fast-path: if Neon/saved_covers already has a valid permanent Cloudflare iili.io CDN URL, redirect immediately!
        if isinstance(matched_entry, dict):
            cdn_fast = matched_entry.get("cdn_url")
            if cdn_fast and str(cdn_fast).startswith("https://iili.io/") and filename not in str(cdn_fast):
                from fastapi.responses import RedirectResponse
                return RedirectResponse(cdn_fast, status_code=302)

        # Fallback: infer SKU cleanly even if SKU contains underscores (e.g. DC-DCJZ1202I_E)
        if not matched_entry:
            possible_sku = _extract_sku_from_cover_filename(filename)
            if possible_sku in db and db[possible_sku]:
                matched_entry = db[possible_sku][0]
            elif "_" in filename:
                cust_specs = {}
                try:
                    if os.path.exists("app/data/cover_customizations.json"):
                        with open("app/data/cover_customizations.json", "r", encoding="utf-8") as cf:
                            cust_all = json.load(cf)
                            cust_specs = cust_all.get(possible_sku) or {}
                except Exception:
                    pass
                matched_entry = {
                    "sku": possible_sku,
                    "template_type": "standard" if "_standard_" in filename else "auto_spec",
                    "shop_name": "BIGPOWER TOOLS" if "bigpower" in filename.lower() else "MEGATOOL",
                    "specs": cust_specs
                }

        if matched_entry and isinstance(matched_entry, dict):
            raw_url = matched_entry.get("image_url")
            try:
                specs = matched_entry.get("specs", {})
                sku = matched_entry.get("sku") or _extract_sku_from_cover_filename(filename)
                if not raw_url:
                    from app.ktw_service import get_product_detail, extract_product_images
                    ktw_det = get_product_detail(sku) or {}
                    imgs = extract_product_images(ktw_det)
                    raw_url = imgs[0] if imgs else None

                if raw_url:
                    os.makedirs(os.path.dirname(file_path), exist_ok=True)
                    from app.image_service import generate_cover
                    from app.ktw_service import clean_brand_name
                    brand = matched_entry.get("brand") or clean_brand_name(None, sku)
                    with _COVER_HEAL_SEMAPHORE:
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
                        try:
                            import gc
                            from app.image_service import _HERO_PRODUCT_CACHE, _RAW_IMG_CACHE
                            _HERO_PRODUCT_CACHE.clear()
                            _RAW_IMG_CACHE.clear()
                            gc.collect()
                        except Exception:
                            pass
                    if os.path.exists(file_path) and os.path.getsize(file_path) > 5000:
                        # Queue permanent CDN upload so future restarts never need to re-generate this cover
                        if not matched_entry.get("cdn_url"):
                            try:
                                _enqueue_batch_cdn_uploads([(file_path, sku, clean_target)], "shop_1")
                            except Exception:
                                pass
                        return FileResponse(file_path, media_type="image/jpeg", headers=cache_headers)
            except Exception as e:
                print(f"Auto-heal cover {filename} failed:", e)

            # Fallback to CDN redirect if available so image NEVER fails to open
            cdn_u = matched_entry.get("cdn_url")
            if cdn_u and str(cdn_u).startswith("http") and filename not in str(cdn_u):
                from fastapi.responses import RedirectResponse
                return RedirectResponse(cdn_u, status_code=302)

            # Bulletproof fallback: Redirect to original KTW image URL so browser never shows broken icon!
            raw_fallback = matched_entry.get("image_url") or raw_url
            if raw_fallback and str(raw_fallback).startswith("http"):
                from fastapi.responses import RedirectResponse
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
def api_login(req: LoginRequest, response: Response):
    user = verify_user(req.email, req.password)
    if not user:
        raise HTTPException(status_code=401, detail="อีเมลหรือรหัสผ่านไม่ถูกต้อง")
    
    token = create_token(user, remember_me=bool(req.remember_me))
    max_age = (30 * 24 * 3600) if req.remember_me else (24 * 3600)
    
    response.set_cookie(
        key="megatool_token",
        value=token,
        max_age=max_age,
        httponly=True,
        samesite="lax",
        secure=False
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

@app.get("/api/listed")
def api_get_listed(shop_id: Optional[str] = Query("shop_1")):
    items = get_all_listed(shop_id=shop_id or "shop_1")
    for item in items.values():
        if not item.get("ktw_url"):
            item["ktw_url"] = f"https://shop.ktw.co.th/p/{item.get('sku')}"
    return {"items": list(items.values()), "total": len(items), "shop_id": shop_id}

@app.post("/api/listed/sync-now")
def api_sync_listed_now(shop_id: Optional[str] = Query("shop_1")):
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
    custom_price: Optional[float] = None
    custom_name: Optional[str] = None
    custom_image: Optional[str] = None

@app.post("/api/shops/clone")
def api_clone_products(req: CloneProductRequest, request: Request, authorization: Optional[str] = Header(None)):
    require_auth(request, authorization)
    if not req.skus:
        raise HTTPException(status_code=400, detail="กรุณาระบุอย่างน้อย 1 SKU เพื่อ Clone")
    cloned_items = []
    for sku in req.skus:
        item = clone_product_to_shop(
            sku=sku,
            from_shop_id=req.from_shop_id or "shop_1",
            to_shop_id=req.to_shop_id or "shop_2",
            price_mode=req.price_mode or "auto",
            custom_price=req.custom_price,
            custom_name=req.custom_name,
            custom_image=req.custom_image
        )
        cloned_items.append(item)
    return {"success": True, "cloned_count": len(cloned_items), "items": cloned_items}

class SaveCartRequest(BaseModel):
    shop_id: Optional[str] = "shop_1"
    items: List[dict]

@app.get("/api/cart")
def api_get_cart(shop_id: Optional[str] = Query("shop_1")):
    cart_file = "app/data/cart.json"
    if os.path.exists(cart_file):
        try:
            import json
            from app.ktw_service import DEALER_MASTER_COSTS
            from app.seo_service import build_shopee_seo_title
            custom_titles_db = get_all_custom_shopee_titles()
            with open(cart_file, "r", encoding="utf-8") as f:
                cdata = json.load(f)
            items = cdata.get(shop_id, [])
            listed_map = get_all_listed(shop_id=shop_id or "shop_1", refresh_stock=False)
            from app.ktw_service import get_product_detail, extract_product_images, prefetch_product_details

            def _img_basename(u: str) -> str:
                return str(u or "").split("?")[0].rstrip("/").split("/")[-1].lower()

            def _has_broken_or_dup_imgs(img_list) -> bool:
                if not img_list or not isinstance(img_list, list):
                    return True
                fns = [_img_basename(u) for u in img_list if u]
                if not fns:
                    return True
                # Detect KTW search's 4-resolution duplicate bug (e.g. 4x same "-1.jpg" filename)
                if len(set(fns)) < len(fns):
                    return True
                # If only 1 distinct KTW angle was stored from search, upgrade to full multi-angle gallery
                if len(set(fns)) <= 1 and all("shop.ktw.co.th" in str(u) for u in img_list if u):
                    return True
                return False

            # Only fetch KTW product details for items missing cost_price or having missing/duplicate images
            need_detail_skus = [
                (it.get("sku") or "").strip()
                for it in items
                if isinstance(it, dict) and (it.get("sku") or "").strip() and (
                    float(it.get("cost_price") or 0) <= 0
                    or _has_broken_or_dup_imgs(it.get("all_images"))
                    or _has_broken_or_dup_imgs(it.get("selected_images"))
                )
            ]
            if need_detail_skus:
                prefetch_product_details(need_detail_skus)
            # Load online image orders database
            orders_file = "app/data/image_orders.json"
            image_orders_db = {}
            if os.path.exists(orders_file):
                try:
                    with open(orders_file, "r", encoding="utf-8") as f:
                        image_orders_db = json.load(f)
                except Exception:
                    pass

            need_detail_set = set(need_detail_skus)
            cost_changed = False
            for it in items:
                sku = (it.get("sku") or "").strip()
                # Ensure default template is always True (MEGATOOL frame by default)
                if it.get("use_template") is None:
                    it["use_template"] = True
                if "unframed_images" not in it or it.get("unframed_images") is None:
                    it["unframed_images"] = []
                if not it.get("template_type"):
                    it["template_type"] = "auto_spec"

                # Ensure all_images and selected_images respect online custom image order and never duplicate KTW resolution variants
                detail = (get_product_detail(sku) or {}) if sku in need_detail_set else {}
                raw_imgs = extract_product_images(detail) if detail else list(it.get("all_images") or [])
                saved_order = it.get("custom_image_order") or image_orders_db.get(sku)
                if saved_order and isinstance(saved_order, list):
                    it["custom_image_order"] = saved_order
                    if raw_imgs:
                        raw_imgs.sort(key=lambda u: saved_order.index(u) if u in saved_order else 999)

                if raw_imgs:
                    had_dup_all = _has_broken_or_dup_imgs(it.get("all_images"))
                    had_dup_sel = _has_broken_or_dup_imgs(it.get("selected_images"))
                    it["all_images"] = raw_imgs
                    it["images"] = raw_imgs
                    cand_cover = it.get("cdn_url") or it.get("selected_image") or ""
                    is_custom_cover = bool(cand_cover and ("iili.io" in cand_cover or "/static/covers/" in cand_cover or "_preview" in cand_cover))
                    curr_sel = it.get("selected_images") or []
                    if had_dup_all or had_dup_sel or not curr_sel or (len(curr_sel) <= 2 and len(raw_imgs) > 1):
                        if is_custom_cover:
                            it["selected_image"] = cand_cover
                            it["image"] = cand_cover
                            it["selected_images"] = [cand_cover] + [u for u in raw_imgs if u != cand_cover]
                        else:
                            it["selected_image"] = raw_imgs[0]
                            it["image"] = raw_imgs[0]
                            it["selected_images"] = list(raw_imgs)
                        cost_changed = True
                raw_ktw = (it.get("ktw_name") or it.get("name") or sku).strip()
                it["ktw_name"] = raw_ktw
                rec_seo = build_shopee_seo_title(
                    it.get("brand") or "",
                    raw_ktw,
                    sku,
                    is_variation_group=False
                )
                it["recommended_seo_title"] = rec_seo
                saved_t = (custom_titles_db.get(sku) or {}).get("title")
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

            # Also populate permanent Cloudflare cdn_url from saved_covers.json so cart thumbnails load instantaneously even after Render restarts
            sc_for_cart = _load_saved_covers_db()
            for it in items:
                if not isinstance(it, dict):
                    continue
                s_k = (it.get("sku") or "").strip()
                sel_k = str(it.get("selected_image") or "").split("?")[0]
                if s_k and not it.get("cdn_url") and "/static/covers/" in sel_k:
                    for sc_e in (sc_for_cart.get(s_k) or []):
                        if isinstance(sc_e, dict) and str(sc_e.get("url") or "").split("?")[0] == sel_k and sc_e.get("cdn_url"):
                            it["cdn_url"] = sc_e["cdn_url"]
                            cost_changed = True
                            break

            if cost_changed:
                cdata[shop_id or "shop_1"] = items
                save_json_store("cart.json", cdata)

            return {"success": True, "items": items}
        except Exception as e:
            print("Error reading cart.json:", e)
    return {"success": True, "items": []}

@app.post("/api/cart")
def api_save_cart(req: SaveCartRequest):
    cart_file = "app/data/cart.json"
    cdata = {}
    if os.path.exists(cart_file):
        try:
            import json
            with open(cart_file, "r", encoding="utf-8") as f:
                cdata = json.load(f)
        except Exception:
            cdata = {}
    sid = req.shop_id or "shop_1"
    # Preserve permanent Cloudflare CDN URLs from saved_covers.json so client saves never erase cdn_url back to None
    try:
        sc_db = _load_saved_covers_db()
        for it in (req.items or []):
            if not isinstance(it, dict):
                continue
            sku_i = (it.get("sku") or "").strip()
            sel_i = str(it.get("selected_image") or "").split("?")[0]
            if sku_i and not it.get("cdn_url") and "/static/covers/" in sel_i:
                for sc_e in (sc_db.get(sku_i) or []):
                    if isinstance(sc_e, dict) and str(sc_e.get("url") or "").split("?")[0] == sel_i and sc_e.get("cdn_url"):
                        it["cdn_url"] = sc_e["cdn_url"]
                        break
    except Exception:
        pass
    cdata[sid] = req.items
    try:
        import json
        from app.seo_service import build_shopee_seo_title
        save_json_store("cart.json", cdata)
        # Also persist any customized shopee_title in cart items into shopee_custom_titles.json
        # Online Image Orders Sync: persist any custom image orders from cart items
        orders_file = "app/data/image_orders.json"
        orders_db = {}
        if os.path.exists(orders_file):
            try:
                with open(orders_file, "r", encoding="utf-8") as f:
                    orders_db = json.load(f)
            except Exception:
                pass
        orders_changed = False
        for it in (req.items or []):
            if isinstance(it, dict):
                sku = (it.get("sku") or "").strip()
                if sku and it.get("custom_image_order") and isinstance(it["custom_image_order"], list):
                    if orders_db.get(sku) != it["custom_image_order"]:
                        orders_db[sku] = it["custom_image_order"]
                        orders_changed = True
        if orders_changed:
            try:
                save_json_store("image_orders.json", orders_db)
            except Exception:
                pass

        for it in (req.items or []):
            if isinstance(it, dict):
                sku = (it.get("sku") or "").strip()
                s_title = (it.get("shopee_title") or "").strip()
                raw_n = (it.get("ktw_name") or it.get("name") or "").strip()
                rec_seo = build_shopee_seo_title(it.get("brand") or "", raw_n or sku, sku, is_variation_group=False)
                if sku and s_title and s_title != raw_n and s_title != rec_seo:
                    save_custom_shopee_title(sku, s_title, source="cart_sync")
        return {"success": True, "saved_count": len(req.items)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

class ClearCartCoversRequest(BaseModel):
    shop_id: Optional[str] = "shop_1"
    skus: Optional[List[str]] = None

@app.post("/api/cart/clear-edited-covers")
def api_clear_cart_edited_covers(req: ClearCartCoversRequest):
    """Deletes ONLY edited cover images (saved_covers + cover URL refs) for items in the cart.
    Preserves ALL cart items, SEO titles, prices, costs, raw KTW angle photos, and per-image settings."""
    cart_file = "app/data/cart.json"
    sid = req.shop_id or "shop_1"
    cdata = {}
    if os.path.exists(cart_file):
        try:
            with open(cart_file, "r", encoding="utf-8") as f:
                cdata = json.load(f)
        except Exception:
            cdata = {}
    items = cdata.get(sid, []) if isinstance(cdata, dict) else []

    target_skus = []
    if req.skus:
        target_skus = list(dict.fromkeys(str(s).strip() for s in req.skus if str(s).strip()))
    else:
        target_skus = list(dict.fromkeys(str(it.get("sku") or "").strip() for it in items if isinstance(it, dict) and it.get("sku")))

    if not target_skus:
        return {"success": True, "cleared_skus": [], "cleared_covers": 0, "reset_map": {}}

    # 1. Remove edited covers ONLY for cart SKUs from saved_covers.json (+ delete local disk files)
    db = _load_saved_covers_db()
    cleared_covers = 0
    cleared_skus = []
    for sku in target_skus:
        entries = db.get(sku)
        if entries:
            cleared_covers += len(entries)
            for entry in entries:
                u = (entry.get("url") if isinstance(entry, dict) else str(entry)) or ""
                if "/static/covers/" in u:
                    fname = u.split("/static/covers/")[-1].split("?")[0]
                    fpath = os.path.join("app/static/covers", fname)
                    if os.path.exists(fpath):
                        try:
                            os.remove(fpath)
                        except Exception:
                            pass
            del db[sku]
            cleared_skus.append(sku)
    if cleared_skus:
        _save_saved_covers_db(db)

    # 2. Reset ONLY selected_image / cdn_url / edited cover URLs inside cart.json items (NEVER touch titles/prices/raw photos!)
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
        else:
            it.pop("selected_image", None)
        it.pop("cdn_url", None)
        reset_map[sku] = raw_first
        cart_changed = True

    if cart_changed:
        cdata[sid] = items
        try:
            save_json_store("cart.json", cdata)
        except Exception as ce:
            print("[clear-edited-covers] save cart error:", ce)

    return {
        "success": True,
        "cleared_skus": target_skus,
        "cleared_covers": cleared_covers,
        "reset_map": reset_map
    }

class RefreshCartSeoRequest(BaseModel):
    shop_id: Optional[str] = "shop_1"

@app.post("/api/cart/refresh-seo-titles")
def api_refresh_cart_seo_titles(req: RefreshCartSeoRequest):
    """Regenerates Top-Seller Shopee SEO titles for all items in the cart (1-Click) without touching images or prices."""
    from app.seo_service import build_shopee_seo_title
    from app.ktw_service import prefetch_product_details, get_product_detail, clean_brand_name
    cart_file = "app/data/cart.json"
    sid = req.shop_id or "shop_1"
    cdata = {}
    if os.path.exists(cart_file):
        try:
            with open(cart_file, "r", encoding="utf-8") as f:
                cdata = json.load(f)
        except Exception:
            cdata = {}
    items = cdata.get(sid, []) if isinstance(cdata, dict) else []
    if not items:
        return {"success": True, "updated": 0, "titles": {}}

    skus = [str(it.get("sku") or "").strip() for it in items if isinstance(it, dict) and it.get("sku")]
    try:
        prefetch_product_details(skus)
    except Exception:
        pass

    titles_map = {}
    updated = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        sku = str(it.get("sku") or "").strip()
        if not sku:
            continue
        det = get_product_detail(sku) or {}
        brand = clean_brand_name(det.get("manufacturer") or it.get("brand"), sku)
        raw_name = (det.get("name") or it.get("ktw_name") or it.get("name") or sku).strip()
        war = (det.get("warrenty") or "").strip()
        desc_raw = (det.get("description") or "")
        new_seo = build_shopee_seo_title(brand, raw_name, sku=sku, is_variation_group=False, warranty=war, description=desc_raw)
        it["shopee_title"] = new_seo
        it["recommended_seo_title"] = new_seo
        if raw_name and not it.get("ktw_name"):
            it["ktw_name"] = raw_name
        titles_map[sku] = new_seo
        updated += 1
        try:
            save_custom_shopee_title(sku, new_seo, source="batch_seo_v2")
        except Exception:
            pass

    cdata[sid] = items
    try:
        save_json_store("cart.json", cdata)
    except Exception as e:
        print("[cart-seo-refresh] save cart error:", e)

    return {"success": True, "updated": updated, "titles": titles_map}

class SyncCartCostsRequest(BaseModel):
    shop_id: Optional[str] = "shop_1"
    skus: Optional[List[str]] = None
    force: Optional[bool] = False

@app.post("/api/cart/sync-ktw-costs")
def api_sync_cart_ktw_costs(req: SyncCartCostsRequest):
    from concurrent.futures import ThreadPoolExecutor, as_completed
    cart_file = "app/data/cart.json"
    sid = req.shop_id or "shop_1"
    cdata = {}
    if os.path.exists(cart_file):
        try:
            with open(cart_file, "r", encoding="utf-8") as f:
                cdata = json.load(f)
        except Exception:
            cdata = {}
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
    if results and items:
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
        cdata[sid] = items
        save_json_store("cart.json", cdata)

    return {"success": True, "updated": updated, "costs": results}

@app.get("/api/dashboard/stats")
def api_dashboard_stats(shop_id: Optional[str] = Query("shop_1")):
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
    page: int = Query(0, description="Page index"),
    page_size: int = Query(20, description="Page size")
):
    user = get_current_user(request, authorization)
    listed_map = get_all_listed()
    exclude_skus = set(listed_map.keys()) if exclude_listed else None

    # Perform search with pre-filtered listed items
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
    
    # Cost is visible when logged in, hidden otherwise
    is_hidden = (user is None)
    custom_titles_db = get_all_custom_shopee_titles()
    from app.seo_service import build_shopee_seo_title
    filtered_products = []
    for p in data.get("products", []):
        p["is_cost_hidden"] = is_hidden
        sku = p.get("sku")
        raw_ktw = (p.get("name") or sku or "").strip()
        p["ktw_name"] = raw_ktw
        rec_seo = build_shopee_seo_title(
            p.get("brand") or p.get("manufacturer") or "",
            raw_ktw,
            sku or "",
            is_variation_group=False
        )
        p["recommended_seo_title"] = rec_seo
        saved_custom_t = (custom_titles_db.get(sku) or {}).get("title") if sku else None
        if saved_custom_t and saved_custom_t.strip() != raw_ktw and saved_custom_t.strip() != rec_seo:
            p["shopee_title"] = saved_custom_t.strip()
            p["has_custom_seo_title"] = True
        else:
            p["shopee_title"] = rec_seo
            p["has_custom_seo_title"] = False

        if sku in listed_map:
            p["is_listed"] = True
            p["shopee_url"] = listed_map[sku].get("shopee_url")
        else:
            p["is_listed"] = False
            p["shopee_url"] = None
            
        if exclude_listed and p["is_listed"]:
            continue
        filtered_products.append(p)
            
    data["products"] = filtered_products
    return data

@app.get("/api/product/{sku}")
def api_product(sku: str, request: Request, authorization: Optional[str] = Header(None)):
    detail = get_product_detail(sku)
    if not detail:
        raise HTTPException(status_code=404, detail="Product not found")
    user = get_current_user(request, authorization)
    detail["is_cost_hidden"] = (user is None)
    detail["custom_images"] = get_custom_product_images(sku)
        
    return detail

class ImageOrderRequest(BaseModel):
    sku: str
    images: List[str]

@app.get("/api/image-orders")
def api_get_image_orders():
    orders_file = "app/data/image_orders.json"
    if os.path.exists(orders_file):
        try:
            with open(orders_file, "r", encoding="utf-8") as f:
                return {"success": True, "orders": json.load(f)}
        except Exception:
            pass
    return {"success": True, "orders": {}}

@app.post("/api/image-orders")
def api_save_image_orders(req: ImageOrderRequest):
    orders_file = "app/data/image_orders.json"
    os.makedirs(os.path.dirname(orders_file), exist_ok=True)
    orders_db = {}
    if os.path.exists(orders_file):
        try:
            with open(orders_file, "r", encoding="utf-8") as f:
                orders_db = json.load(f)
        except Exception:
            pass
    orders_db[req.sku] = req.images
    try:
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
        c_fname = c_img.split('/')[-1].split('?')[0]
        if not any(c_fname in u for u in images):
            images.append(c_img)
    # Online custom image order check
    orders_file = "app/data/image_orders.json"
    custom_order = None
    if os.path.exists(orders_file):
        try:
            with open(orders_file, "r", encoding="utf-8") as f:
                orders_db = json.load(f)
                custom_order = orders_db.get(sku)
        except Exception:
            pass
    if custom_order and isinstance(custom_order, list):
        images.sort(key=lambda u: custom_order.index(u) if u in custom_order else 999)
    return {"sku": sku, "images": images, "custom_images": custom_images, "custom_order": custom_order}

class DeleteCustomImageRequest(BaseModel):
    sku: str
    image_url: str

@app.post("/api/delete-custom-image")
def api_delete_custom_image(req: DeleteCustomImageRequest):
    removed = delete_custom_product_image(req.sku, req.image_url)
    return {"status": "ok", "removed": removed}

class SaveCustomTitleRequest(BaseModel):
    sku: str
    title: str
    source: Optional[str] = "manual"

class ResetCustomTitleRequest(BaseModel):
    sku: str

class SyncCustomTitlesRequest(BaseModel):
    titles: Dict[str, str]

@app.get("/api/shopee/custom-titles")
def api_get_custom_titles():
    return {"success": True, "titles": get_all_custom_shopee_titles()}

@app.post("/api/shopee/save-custom-title")
def api_save_custom_title(req: SaveCustomTitleRequest):
    ok = save_custom_shopee_title(req.sku, req.title, source=req.source or "manual")
    return {"success": ok}

@app.post("/api/shopee/reset-custom-title")
def api_reset_custom_title(req: ResetCustomTitleRequest):
    rec_title = delete_custom_shopee_title(req.sku)
    return {"success": True, "recommended_seo_title": rec_title}

@app.post("/api/shopee/sync-custom-titles")
def api_sync_custom_titles(req: SyncCustomTitlesRequest):
    cur_db = get_all_custom_shopee_titles()
    for sku, title in (req.titles or {}).items():
        clean_s = (sku or "").strip()
        clean_t = (title or "").strip()
        if clean_s and clean_t and clean_s not in cur_db:
            save_custom_shopee_title(clean_s, clean_t, source="browser_backup_sync")
    return {"success": True, "titles": get_all_custom_shopee_titles()}

@app.post("/api/shopee/import-titles-excel")
async def api_import_titles_excel(file: UploadFile = File(...)):
    try:
        content = await file.read()
        res = import_shopee_titles_from_excel(content, filename=file.filename or "")
        return res
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

class PreviewRequest(BaseModel):
    sku: str
    image_url: str
    brand: Optional[str] = None
    badge_text: Optional[str] = None
    custom_footer: Optional[str] = None
    shop_name: Optional[str] = "MEGATOOL"
    template_type: Optional[str] = "standard"
    custom_model: Optional[str] = None
    custom_category: Optional[str] = None
    custom_hero_pills: Optional[List[str]] = None
    custom_spec_cards: Optional[List[Dict[str, Any]]] = None
    custom_trust_s1: Optional[str] = None
    custom_trust_s2: Optional[str] = None

@app.get("/api/seo-title/{sku}")
def api_get_recommended_seo_title(sku: str):
    """Returns the full Top-Seller SEO v3 title using live KTW brand, name, warranty, and description specs."""
    from app.seo_service import build_shopee_seo_title
    from app.ktw_service import get_product_detail, clean_brand_name
    det = get_product_detail(sku) or {}
    brand = clean_brand_name(det.get("manufacturer"), sku)
    raw_name = (det.get("name") or sku).strip()
    war = (det.get("warrenty") or "").strip()
    desc = det.get("description") or ""
    title = build_shopee_seo_title(brand, raw_name, sku=sku, is_variation_group=False, warranty=war, description=desc)
    return {"success": True, "sku": sku, "recommended_seo_title": title}

@app.get("/api/cover-spec-defaults/{sku}")
def api_cover_spec_defaults(sku: str, shop_name: Optional[str] = "MEGATOOL"):
    try:
        from app.image_service import get_auto_cover_defaults
        from app.seo_service import build_shopee_seo_title
        from app.ktw_service import clean_brand_name
        defaults = get_auto_cover_defaults(sku, shop_name=shop_name or "MEGATOOL")
        saved_t = get_custom_shopee_title(sku)
        if saved_t:
            defaults["saved_shopee_title"] = saved_t
        ktw_raw = defaults.get("ktw_raw") or {}
        det_live = get_product_detail(sku) or {}
        b_name = clean_brand_name(det_live.get("manufacturer") or ktw_raw.get("brand") or ktw_raw.get("manufacturer"), sku)
        r_name = det_live.get("name") or ktw_raw.get("name") or sku
        war_val = (det_live.get("warrenty") or "").strip()
        desc_val = det_live.get("description") or ktw_raw.get("description") or ""
        defaults["recommended_seo_title"] = build_shopee_seo_title(
            b_name, r_name, sku, is_variation_group=False, warranty=war_val, description=desc_val
        )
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

@app.get("/api/cover-customizations")
def api_get_all_cover_customizations():
    file_path = "app/data/cover_customizations.json"
    if os.path.exists(file_path):
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                raw_all = json.load(f)
            from app.image_service import is_stale_truncated_category
            cleaned = {}
            for k, v in (raw_all or {}).items():
                if isinstance(v, dict):
                    nv = dict(v)
                    if nv.get("custom_category") and is_stale_truncated_category(nv.get("custom_category"), nv.get("custom_model") or ""):
                        nv.pop("custom_category", None)
                    cleaned[k] = nv
                else:
                    cleaned[k] = v
            return {"success": True, "customizations": cleaned}
        except Exception:
            pass
    return {"success": True, "customizations": {}}

@app.get("/api/cover-customizations/{sku}")
def api_get_cover_customizations(sku: str):
    file_path = "app/data/cover_customizations.json"
    if os.path.exists(file_path):
        try:
            import json
            with open(file_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                cust = data.get(sku) or {}
                if isinstance(cust, dict) and (cust.get("custom_spec_cards") or cust.get("custom_category")):
                    valid_saved = [c for c in (cust.get("custom_spec_cards") or []) if isinstance(c, dict) and c.get("label") and c.get("val")]
                    from app.image_service import get_auto_cover_defaults, enrich_spec_cards, is_stale_truncated_category
                    need_cards = bool(cust.get("custom_spec_cards")) and len(valid_saved) < 4
                    need_cat = bool(cust.get("custom_category")) and is_stale_truncated_category(cust.get("custom_category"), cust.get("custom_model") or "")
                    if need_cards or need_cat:
                        try:
                            d_auto = get_auto_cover_defaults(sku)
                            cust = dict(cust)
                            if need_cards:
                                enriched = enrich_spec_cards(valid_saved, d_auto.get("spec_cards") or [])
                                if len(enriched) > len(valid_saved):
                                    cust["custom_spec_cards"] = enriched
                            if need_cat and d_auto.get("category_title"):
                                cust["custom_category"] = d_auto["category_title"]
                        except Exception:
                            pass
                saved_t = get_custom_shopee_title(sku)
                if saved_t and isinstance(cust, dict):
                    cust["shopee_title"] = saved_t
                return {"success": True, "customizations": cust or None}
        except Exception:
            pass
    saved_t = get_custom_shopee_title(sku)
    if saved_t:
        return {"success": True, "customizations": {"shopee_title": saved_t}}
    return {"success": True, "customizations": None}

@app.post("/api/cover-customizations")
def api_save_cover_customizations(req: CoverCustomizationRequest):
    import time
    file_path = "app/data/cover_customizations.json"
    os.makedirs(os.path.dirname(file_path), exist_ok=True)
    data = {}
    if os.path.exists(file_path):
        try:
            import json
            with open(file_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
    prev = data.get(req.sku) or {}
    existing_t = prev.get("shopee_title") if isinstance(prev, dict) else None
    final_t = req.shopee_title if (req.shopee_title and req.shopee_title.strip()) else existing_t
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
        "updated_at": int(time.time())
    }
    try:
        save_json_store("cover_customizations.json", data)
        if req.shopee_title and req.shopee_title.strip():
            save_custom_shopee_title(req.sku, req.shopee_title.strip(), source="cover_modal")
        if req.custom_image_order and isinstance(req.custom_image_order, list):
            orders_file = "app/data/image_orders.json"
            os.makedirs(os.path.dirname(orders_file), exist_ok=True)
            orders_db = {}
            if os.path.exists(orders_file):
                try:
                    with open(orders_file, "r", encoding="utf-8") as f:
                        orders_db = json.load(f)
                except Exception:
                    pass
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

@app.get("/api/saved-covers")
def api_get_all_saved_covers():
    db = _load_saved_covers_db()
    return {"success": True, "saved_covers": db}

@app.get("/api/saved-covers/{sku}")
def api_get_saved_covers(sku: str):
    db = _load_saved_covers_db()
    items = db.get(sku, [])
    # Return all saved covers with specs and CDN urls (self-healing route handles disk misses)
    return {"success": True, "sku": sku, "covers": items}

@app.post("/api/saved-covers")
def api_save_cover_entry(req: SaveCoverRequest):
    if not req.sku or not req.url:
        raise HTTPException(status_code=400, detail="Missing sku or url")
    db = _load_saved_covers_db()
    if req.sku not in db:
        db[req.sku] = []
    
    clean_url = req.url.split("?")[0]
    exists = False
    for existing in db[req.sku]:
        existing_url = (existing.get("url") if isinstance(existing, dict) else str(existing)).split("?")[0]
        existing_cdn = (existing.get("cdn_url") if isinstance(existing, dict) else "") or ""
        if existing_url == clean_url or (existing_cdn and existing_cdn.split("?")[0] == clean_url):
            exists = True
            if isinstance(existing, dict):
                if req.specs: existing["specs"] = req.specs
                if req.cdn_url: existing["cdn_url"] = req.cdn_url
                if req.image_url: existing["image_url"] = req.image_url
            break
            
    if not exists:
        from datetime import datetime
        db[req.sku].insert(0, {
            "url": req.url,
            "cdn_url": req.cdn_url,
            "image_url": req.image_url,
            "specs": req.specs or {},
            "created_at": datetime.now().isoformat()
        })
        db[req.sku] = db[req.sku][:15]
        
    _save_saved_covers_db(db)
    return {"success": True, "covers": db[req.sku]}

class DeleteCoverRequest(BaseModel):
    sku: str
    url: str

@app.delete("/api/saved-covers")
def api_delete_saved_cover(req: DeleteCoverRequest):
    if not req.sku or not req.url:
        raise HTTPException(status_code=400, detail="Missing sku or url")
    db = _load_saved_covers_db()
    if req.sku in db:
        clean_target = req.url.split("?")[0]
        db[req.sku] = [
            it for it in db[req.sku]
            if (it.get("url") if isinstance(it, dict) else str(it)).split("?")[0] != clean_target
        ]
        _save_saved_covers_db(db)
    if "/static/covers/" in req.url:
        fname = req.url.split("/static/covers/")[-1].split("?")[0]
        fpath = f"app/static/covers/{fname}"
        if os.path.exists(fpath):
            try:
                os.remove(fpath)
            except Exception:
                pass
    return {"success": True}

@app.post("/api/preview-cover")
def api_preview_cover(req: PreviewRequest):
    import hashlib, re, time
    brand = req.brand or detect_brand_from_sku(req.sku)
    shop_str = re.sub(r'[^a-zA-Z0-9]', '', (req.shop_name or 'MEGATOOL').lower())
    tmpl_type = req.template_type or "standard"
    source_img_url = (req.image_url or "").strip()
    if not source_img_url or not source_img_url.startswith("http") or "/static/covers/" in source_img_url:
        try:
            det = get_product_detail(req.sku) or {}
            raw_imgs = extract_product_images(det)
            if raw_imgs:
                source_img_url = raw_imgs[0]
        except Exception:
            pass
    from app.image_service import AUTO_SPEC_TYPO_VER
    typo_ver = f"_{AUTO_SPEC_TYPO_VER}" if tmpl_type == "auto_spec" else ""
    custom_str = f"{req.custom_category}_{req.custom_hero_pills}_{req.custom_spec_cards}_{req.custom_trust_s1}_{req.custom_trust_s2}"
    url_hash = hashlib.md5(f"{source_img_url}_{shop_str}_{tmpl_type}{typo_ver}_{req.badge_text}_{req.custom_model}_{custom_str}".encode('utf-8')).hexdigest()[:8]
    output_filename = f"{req.sku}_{shop_str}_{tmpl_type}_{url_hash}_preview.jpg"
    output_path = f"app/static/covers/{output_filename}"
    
    # Fast Disk Cache for Standard Angle Templates: 0ms return if already generated
    if tmpl_type == "standard" and os.path.exists(output_path) and os.path.getsize(output_path) > 5000:
        return {"preview_url": f"/static/covers/{output_filename}", "cdn_url": None}

    try:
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

        # Free Pillow working buffers immediately to prevent 512MB RAM pressure / 503 on Render
        try:
            import gc
            from app.image_service import _HERO_PRODUCT_CACHE, _RAW_IMG_CACHE
            _HERO_PRODUCT_CACHE.clear()
            _RAW_IMG_CACHE.clear()
            gc.collect()
        except Exception:
            pass

        # Auto-register newly generated cover into saved_covers.json ONLY if auto_spec cover
        cdn_uploaded = None
        if tmpl_type == "auto_spec":
            # Fast 8s sync CDN upload so preview NEVER stalls past Render's HTTP timeout (no more 503!).
            # If Freeimage takes >8s, fall back immediately to local cover + background CDN retry.
            try:
                from app.image_service import upload_to_cdn
                cdn_res = upload_to_cdn(output_path, max_retries=1, force=True, timeout_override=8)
                if cdn_res and cdn_res.startswith("http"):
                    cdn_uploaded = cdn_res
            except Exception as ue:
                print("Sync CDN upload skipped:", ue)

            try:
                from datetime import datetime
                db = _load_saved_covers_db()
                if req.sku not in db:
                    db[req.sku] = []
                clean_url = f"/static/covers/{output_filename}"
                existing_entry = next(
                    (
                        c for c in db[req.sku]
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
                    db[req.sku].insert(0, new_cover_entry)
                    db[req.sku] = db[req.sku][:15]
                _save_saved_covers_db(db)

                # Auto-save customizations to app/data/cover_customizations.json
                try:
                    cust_file = "app/data/cover_customizations.json"
                    cust_data = {}
                    if os.path.exists(cust_file):
                        with open(cust_file, "r", encoding="utf-8") as f:
                            cust_data = json.load(f)
                    prev_t = (cust_data.get(req.sku) or {}).get("shopee_title") if isinstance(cust_data.get(req.sku), dict) else None
                    cust_data[req.sku] = {
                        "custom_model": req.custom_model,
                        "custom_category": req.custom_category,
                        "custom_hero_pills": req.custom_hero_pills,
                        "custom_spec_cards": req.custom_spec_cards,
                        "custom_trust_s1": req.custom_trust_s1,
                        "custom_trust_s2": req.custom_trust_s2,
                        "shopee_title": prev_t or get_custom_shopee_title(req.sku),
                        "updated_at": int(time.time())
                    }
                    save_json_store("cover_customizations.json", cust_data)
                except Exception as ce:
                    print("Auto-save cover_customizations error:", ce)

                # Fallback background retry ONLY if sync CDN upload did not succeed
                if not cdn_uploaded:
                    try:
                        from app.image_service import _MEM_CACHE, _CACHE_LOCK
                        with _CACHE_LOCK:
                            _MEM_CACHE.pop(output_filename, None)
                    except Exception:
                        pass
                    _enqueue_batch_cdn_uploads([(output_path, req.sku, clean_url)], "shop_1")
            except Exception as e:
                print("Auto-save cover failed:", e)

        cdn_cached = cdn_uploaded
        if not cdn_cached:
            try:
                with open("app/static/covers/cdn_cache.json", "r", encoding="utf-8") as f:
                    c_data = json.load(f)
                    cdn_cached = c_data.get(output_filename)
            except Exception:
                pass

        return {"preview_url": preview_url, "cdn_url": cdn_cached}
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
def api_generate_collage(req: CollageRequest):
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
    filename = f"collage_{req.sku}_{url_hash}.jpg"
    local_path = f"app/static/covers/{filename}"
    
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
        
        cdn_url = upload_to_cdn(local_path, force=True)
        public_url = cdn_url if (cdn_url and cdn_url.startswith('http')) else f"https://megatool-yrho.onrender.com/static/covers/{filename}"
        
        # Save to persistent storage permanently
        save_custom_product_image(req.sku, f"/static/covers/{filename}", cdn_url=public_url)
        
        return {
            "collage_url": f"/static/covers/{filename}",
            "cdn_url": public_url,
            "filename": filename
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

class ComparisonCardRequest(BaseModel):
    items: List[dict]
    parent_title: Optional[str] = "เปรียบเทียบสเปกและฟังก์ชันแต่ละรุ่น"
    shop_name: Optional[str] = "MEGATOOL"

@app.post("/api/generate-comparison")
def api_generate_comparison(req: ComparisonCardRequest):
    import hashlib
    import time
    if not req.items or len(req.items) < 2:
        raise HTTPException(status_code=400, detail="จำเป็นต้องมีสินค้าอย่างน้อย 2 รุ่นเพื่อสร้างตารางเปรียบเทียบ")
    
    items_sig = "_".join([f"{item.get('sku', '')}:{item.get('price', '')}:{item.get('name', '')}" for item in req.items])
    url_hash = hashlib.md5(f"{items_sig}_{req.parent_title}_{time.time()}".encode('utf-8')).hexdigest()[:8]
    filename = f"comparison_{url_hash}.jpg"
    local_path = f"app/static/covers/{filename}"
    
    try:
        generate_comparison_card(
            req.items,
            local_path,
            parent_title=req.parent_title or "เปรียบเทียบสเปกและฟังก์ชันแต่ละรุ่น",
            shop_name=req.shop_name or "MEGATOOL"
        )
        
        cdn_url = upload_to_cdn(local_path, force=True)
        public_url = cdn_url if (cdn_url and cdn_url.startswith('http')) else f"https://megatool-yrho.onrender.com/static/covers/{filename}"
        
        return {
            "card_url": f"/static/covers/{filename}",
            "cdn_url": public_url,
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

@app.post("/api/export")
def api_export(req: ExportRequest, request: Request, authorization: Optional[str] = Header(None)):
    # Requires logged-in user
    require_auth(request, authorization)
    if not req.items:
        raise HTTPException(status_code=400, detail="No items to export")
    items_data = [item.dict() for item in req.items]
    target_shop = get_shop(req.shop_id or "shop_1")
    eff_shop_name = req.shop_name or target_shop.get("brand_display") or "MEGATOOL"
    
    task_id = str(uuid.uuid4())[:12]
    export_tasks[task_id] = {
        "status": "processing",
        "current": 0,
        "total": len(items_data),
        "percent": 0,
        "sku": "",
        "download_url": None,
        "created_at": time.time()
    }

    def run_worker():
        def progress(cur, tot, sku):
            if task_id in export_tasks:
                export_tasks[task_id]["current"] = cur
                export_tasks[task_id]["total"] = tot
                export_tasks[task_id]["percent"] = min(int((cur / max(tot, 1)) * 95), 95)
                export_tasks[task_id]["sku"] = sku

        try:
            eff_export_mode = req.export_mode or ("variations" if req.is_variation_group else "smart_mixed")
            file_url = export_shopee_batch(
                items_data, 
                req.filename, 
                shop_name=eff_shop_name,
                is_variation_group=req.is_variation_group or False,
                export_mode=eff_export_mode,
                parent_title=req.parent_title,
                variation_group_name=req.variation_group_name or "รุ่นสินค้า",
                comparison_card_url=req.comparison_card_url,
                include_comparison=req.include_comparison if req.include_comparison is not None else True,
                progress_callback=progress
            )
            exp_fname = os.path.basename(file_url)
            # Backup latest ~120KB Excel into Neon PostgreSQL BEFORE marking status="completed"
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
            # CRITICAL: Set download_url & 100% BEFORE setting status="completed" so polling never sees completed+null!
            export_tasks[task_id]["download_url"] = f"/api/download-export/{exp_fname}"
            export_tasks[task_id]["current"] = len(items_data)
            export_tasks[task_id]["total"] = len(items_data)
            export_tasks[task_id]["percent"] = 100
            export_tasks[task_id]["sku"] = ""
            export_tasks[task_id]["status"] = "completed"
        except Exception as e:
            print(f"Export task {task_id} failed:", e)
            export_tasks[task_id]["status"] = "error"
            export_tasks[task_id]["message"] = str(e)

    threading.Thread(target=run_worker, daemon=True).start()
    return {"task_id": task_id}

@app.get("/api/export-progress/{task_id}")
def api_export_progress(task_id: str):
    task = export_tasks.get(task_id)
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
def api_download_latest_export():
    """Downloads the most recently generated Shopee Excel directly from Neon-backed last_shopee_export.json."""
    try:
        import base64
        backup_p = os.path.join("app/data", "last_shopee_export.json")
        if os.path.exists(backup_p):
            with open(backup_p, "r", encoding="utf-8") as bf:
                bdata = json.load(bf)
            if isinstance(bdata, dict) and bdata.get("filename") and bdata.get("b64"):
                safe_name = os.path.basename(bdata["filename"])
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
                        "Content-Disposition": f'attachment; filename="{safe_name}"',
                        "Cache-Control": "no-store"
                    }
                )
    except Exception as e:
        print("Download latest export failed:", e)
    raise HTTPException(status_code=404, detail="ยังไม่พบไฟล์ Excel ล่าสุด กรุณากดสร้างไฟล์ใหม่ครับ")

@app.get("/api/download-export/{filename}")
def api_download_export(filename: str):
    safe_name = os.path.basename(filename)
    if not safe_name.lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="Invalid export filename")
    local_path = os.path.join("app/static", safe_name)
    if not os.path.exists(local_path):
        # Recover from Neon-backed last_shopee_export.json if Render restarted since generation
        try:
            import base64
            backup_p = os.path.join("app/data", "last_shopee_export.json")
            if os.path.exists(backup_p):
                with open(backup_p, "r", encoding="utf-8") as bf:
                    bdata = json.load(bf)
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
            "Content-Disposition": f'attachment; filename="{safe_name}"',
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
def api_batch_auto_spec_cart(req: BatchAutoSpecRequest):
    """Generates Ultra-HD 2400x2400 Auto-Spec covers for all items in the cart, uploads to CDN, and saves 100% online."""
    import hashlib
    from datetime import datetime
    from concurrent.futures import ThreadPoolExecutor
    from app.ktw_service import get_product_detail, prefetch_product_details, clean_brand_name, extract_product_images
    from app.image_service import generate_cover, upload_to_cdn, get_auto_cover_defaults

    sid = req.shop_id or "shop_1"
    s_name = req.shop_name or ("BIGPOWER TOOLS" if sid == "shop_2" else "MEGATOOL")

    cart_file = "app/data/cart.json"
    cart_data = {"shop_1": [], "shop_2": []}
    if os.path.exists(cart_file):
        try:
            with open(cart_file, "r", encoding="utf-8") as f:
                cart_data = json.load(f)
        except Exception as e:
            print("Error loading cart.json in batch-auto-spec:", e)

    if req.items and isinstance(req.items, list) and len(req.items) > 0:
        cart_data[sid] = req.items

    items_list = cart_data.get(sid, [])
    if not items_list:
        return {"success": True, "processed": 0, "items": [], "saved_covers": _load_saved_covers_db()}

    cust_file = "app/data/cover_customizations.json"
    cust_db = {}
    if os.path.exists(cust_file):
        try:
            with open(cust_file, "r", encoding="utf-8") as f:
                cust_db = json.load(f)
        except Exception:
            pass

    saved_db = _load_saved_covers_db()
    target_skus = set(req.skus) if req.skus else {it.get("sku") for it in items_list if it.get("sku")}
    prefetch_product_details(list(target_skus))
    db_lock = threading.Lock()
    bg_upload_jobs = []

    def _process_cart_item(item):
        sku = item.get("sku")
        if not sku or sku not in target_skus:
            return False

        # If user explicitly set item to use original raw cover, do not overwrite unless forced
        if item.get("use_template") is False and not req.force_regenerate:
            return False

        try:
            detail = get_product_detail(sku) or {}
            user_ordered_imgs = item.get("custom_image_order") or item.get("all_images")
            if user_ordered_imgs and isinstance(user_ordered_imgs, list) and len(user_ordered_imgs) > 0:
                raw_user_imgs = [u for u in user_ordered_imgs if u and "/static/covers/" not in str(u) and "iili.io" not in str(u)]
                imgs = raw_user_imgs if raw_user_imgs else extract_product_images(detail)
            else:
                imgs = extract_product_images(detail)

            # Core Rule: ALWAYS use Image 1 (imgs[0]) as the primary raw source photo for cover creation
            raw_img = imgs[0] if imgs else (item.get("image") or item.get("selected_image") or "")
            if "iili.io" in str(raw_img) or "/static/covers/" in str(raw_img):
                if imgs:
                    raw_img = imgs[0]
            if not raw_img:
                return False

            brand = item.get("brand") or clean_brand_name(detail.get("manufacturer"), sku)
            cust_item = cust_db.get(sku) if isinstance(cust_db.get(sku), dict) else {}
            defaults = get_auto_cover_defaults(sku, detail=detail, shop_name=s_name)
            from app.image_service import AUTO_SPEC_TYPO_VER, enrich_spec_cards, is_stale_truncated_category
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
            extra_hash = f"{c_model}_{c_cat}_{c_pills}_{c_cards}_{c_s1}_{c_s2}"
            url_hash = hashlib.md5(f"{raw_img}_{badge}_{s_name}_auto_spec_{AUTO_SPEC_TYPO_VER}_{extra_hash}".encode('utf-8')).hexdigest()[:8]
            out_fn = f"{sku}_{shop_str}_auto_spec_{url_hash}_preview.jpg"
            out_path = f"app/static/covers/{out_fn}"
            clean_url = f"/static/covers/{out_fn}"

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
            with db_lock:
                if sku not in saved_db:
                    saved_db[sku] = []
                # Always ADD newly generated cover at #1 while keeping any previous saved covers intact (only dedupe exact URL)
                saved_db[sku] = [
                    c for c in saved_db[sku]
                    if not (isinstance(c, dict) and c.get("url", "").split("?")[0] == clean_url)
                ]
                saved_db[sku].insert(0, entry)
                saved_db[sku] = saved_db[sku][:15]
                bg_upload_jobs.append((out_path, sku, clean_url))

            item["selected_image"] = clean_url
            item["image"] = clean_url
            item["cdn_url"] = None
            item["use_template"] = True
            item["template_type"] = "auto_spec"
            item["all_images"] = imgs
            item["images"] = imgs
            item["selected_images"] = [clean_url] + (imgs[1:] if len(imgs) > 1 else [])
            item["custom_model"] = c_model
            item["custom_category"] = c_cat
            item["custom_hero_pills"] = c_pills
            item["custom_spec_cards"] = c_cards
            try:
                import gc
                from app.image_service import _HERO_PRODUCT_CACHE, _RAW_IMG_CACHE
                _HERO_PRODUCT_CACHE.clear()
                _RAW_IMG_CACHE.clear()
                gc.collect()
            except Exception:
                pass
            return True
        except Exception as e:
            print(f"Batch Auto-Spec failed for {sku}: {e}")
            return False

    processed_count = 0
    for it in items_list:
        if _process_cart_item(it):
            processed_count += 1

    _save_saved_covers_db(saved_db)
    save_json_store("cart.json", cart_data)

    # Single serialized background CDN queue worker (prevents spawning 18 parallel threads & RAM spikes on 512MB Render)
    if bg_upload_jobs:
        _enqueue_batch_cdn_uploads(bg_upload_jobs, sid)

    return {
        "success": True,
        "processed": processed_count,
        "items": items_list,
        "saved_covers": saved_db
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
    from app.image_service import upload_to_cdn, flush_cdn_cache_to_db
    cart_file = "app/data/cart.json"
    while True:
        try:
            fpath, target_sku, target_clean_url, target_sid = _BATCH_CDN_Q.get()
            try:
                cdn_res = upload_to_cdn(fpath, max_retries=2, force=True)
                if cdn_res and cdn_res.startswith("http"):
                    try:
                        flush_cdn_cache_to_db()
                    except Exception:
                        pass
                    cur_db = _load_saved_covers_db()
                    if target_sku in cur_db:
                        for it in cur_db[target_sku]:
                            if isinstance(it, dict) and it.get("url", "").split("?")[0] == target_clean_url:
                                it["cdn_url"] = cdn_res
                                break
                        _save_saved_covers_db(cur_db)
                    try:
                        if os.path.exists(cart_file):
                            with open(cart_file, "r", encoding="utf-8") as cf:
                                c_all = json.load(cf)
                            changed = False
                            for ci in c_all.get(target_sid, []):
                                if ci.get("sku") == target_sku and str(ci.get("selected_image", "")).split("?")[0] == target_clean_url:
                                    ci["cdn_url"] = cdn_res
                                    changed = True
                            if changed:
                                save_json_store("cart.json", c_all)
                    except Exception:
                        pass
            except Exception as ue:
                print(f"Background batch CDN upload skipped for {target_sku}: {ue}")
            finally:
                _BATCH_CDN_Q.task_done()
        except Exception:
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
