import os
import zipfile
import io
import re
import json
import gc
import hashlib
import xml.etree.ElementTree as ET
from app.image_service import (
    generate_cover, upload_to_cdn, get_cached_cdn_url,
    flush_cdn_cache_to_db, clear_image_caches
)

# Keep official OOXML namespaces (<worksheet xmlns="..."> with zero ns0:/ns1: corruption)
ET.register_namespace('', 'http://schemas.openxmlformats.org/spreadsheetml/2006/main')
ET.register_namespace('r', 'http://schemas.openxmlformats.org/officeDocument/2006/relationships')
ET.register_namespace('mc', 'http://schemas.openxmlformats.org/markup-compatibility/2006')
ET.register_namespace('x14ac', 'http://schemas.microsoft.com/office/spreadsheetml/2009/9/ac')
from app.ktw_service import get_product_detail, prefetch_product_details, clean_brand_name, detect_brand_from_sku, extract_product_images
from app.seo_service import build_shopee_seo_title, detect_shopee_category, auto_clean_option_name, extract_warranty_from_detail
from app.shop_service import calculate_shop_price

_XML_CTRL_CHARS_RE = re.compile(r'[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]')


def _sanitize_xml_text(val) -> str:
    if val is None:
        return ""
    return _XML_CTRL_CHARS_RE.sub('', str(val))


def _is_valid_external_shopee_url(url) -> bool:
    """Strictly validates that an image URL is external HTTPS/HTTP and NEVER points to Render/localhost or expired test CDN."""
    if not url:
        return False
    u = str(url).strip()
    if not u.startswith(('http://', 'https://')):
        return False
    u_low = u.lower()
    if any(bad in u_low for bad in ('onrender.com', 'localhost', '127.0.0.1', '0.0.0.0', '/static/covers/', 'uguu.se')):
        return False
    if u.startswith('https://iili.io/njU'):
        return False
    return True


def _normalize_shopee_url(url: str) -> str:
    u = (url or "").strip().lower().rstrip("/")
    if u in ("https://shopee.co.th", "http://shopee.co.th"):
        return ""
    return u

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.dirname(os.path.abspath(__file__))

CANDIDATE_PATHS = [
    os.path.join(APP_DIR, 'Shopee_template_original.xlsx'),
    os.path.join(ROOT_DIR, 'Shopee_template_original.xlsx'),
    'Shopee_template_original.xlsx'
]

TEMPLATE_PATH = CANDIDATE_PATHS[0]
for p in CANDIDATE_PATHS:
    if os.path.exists(p):
        TEMPLATE_PATH = p
        break

import concurrent.futures
import threading

_GALLERY_MAP_LOCK = threading.Lock()
_GALLERY_MAP_BUFFER = {}

def _record_gallery_angle(filename, sku, raw_url, use_template, brand, shop_name, badge_text=None):
    if not filename or not raw_url:
        return
    with _GALLERY_MAP_LOCK:
        _GALLERY_MAP_BUFFER[filename] = {
            "sku": sku,
            "raw_url": raw_url,
            "use_template": bool(use_template),
            "brand": brand,
            "shop_name": shop_name,
            "badge_text": badge_text,
        }

def _flush_gallery_angle_map():
    with _GALLERY_MAP_LOCK:
        if not _GALLERY_MAP_BUFFER:
            return
        updates = dict(_GALLERY_MAP_BUFFER)
        _GALLERY_MAP_BUFFER.clear()
    try:
        from app.storage_service import save_json_store, get_store_lock, load_json_store
        with get_store_lock("gallery_angle_map.json"):
            existing = load_json_store("gallery_angle_map.json", default=dict, raise_on_corrupt=True)
            if not isinstance(existing, dict):
                existing = {}
            existing.update(updates)
            # Keep most recent 2000 entries to stay lightweight in Neon
            if len(existing) > 2000:
                keys_keep = list(existing.keys())[-2000:]
                existing = {k: existing[k] for k in keys_keep}
            save_json_store("gallery_angle_map.json", existing)
    except Exception as e:
        print("Gallery angle map flush warning:", e)

def clean_html(text):
    if not text:
        return ""
    text = re.sub(r'<br\s*/?>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(r'</p>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(r'<[^>]+>', '', text)
    return text.strip()

def prioritize_variation_lines(desc_text: str, budget: int = 550) -> str:
    raw = (desc_text or '').strip()
    if not raw:
        return ""
    
    # Group lines into complete, intact blocks by bullet point (never break up sentences!)
    lines = [l.strip() for l in raw.splitlines() if l.strip()]
    if not lines:
        return ""
        
    blocks = []
    curr_block = []
    for l in lines:
        if l.startswith('•') or l.startswith('-') or l.startswith('*') or 'รายละเอียดสินค้า' in l or any(l.startswith(k) for k in ['อุปกรณ์มาตรฐาน', 'คุณสมบัติ']):
            if curr_block:
                blocks.append("\n".join(curr_block))
                curr_block = []
            curr_block.append(l)
        else:
            curr_block.append(l)
    if curr_block:
        blocks.append("\n".join(curr_block))
        
    full_joined = "\n".join(blocks)
    if len(full_joined) <= budget:
        return full_joined
        
    spec_keywords = [
        'กำลังมอเตอร์', 'แรงดัน', 'ปริมาณน้ำ', 'อัตราการฉีด', 'อัตราการไหล',
        'กำลังไฟฟ้า', 'ประเภทมอเตอร์', 'สายอัดฉีด', 'ความยาวสาย', 'ขนาด',
        'น้ำหนัก', 'อุปกรณ์มาตรฐาน', 'ความเร็วรอบ', 'ขนาดแกน', 'ข้อต่อน้ำ',
        'ความยาว', 'ความกว้าง', 'ความสูง', 'โวลต์', 'วัตต์', 'บาร์', 'ระบบ', 'สวิตช์', 'สวิทช์'
    ]
    
    # Prioritize title, specs, then general marketing bullets in original sequence
    selected = []
    curr = 0
    # First pass: title and key specs
    for b in blocks:
        is_title = 'รายละเอียดสินค้า' in b or any(k in b for k in ['เครื่องฉีดน้ำ', 'เครื่องเจียร์', 'สว่าน', 'เลื่อย', 'ปั๊ม'])
        is_spec = any(k in b for k in spec_keywords)
        if (is_title or is_spec) and curr + len(b) + 1 <= budget:
            selected.append(b)
            curr += len(b) + 1
            
    # Second pass: fill remaining budget with other intact blocks
    for b in blocks:
        if b not in selected and curr + len(b) + 1 <= budget:
            selected.append(b)
            curr += len(b) + 1
            
    return "\n".join(selected) if selected else "\n".join(blocks[:2])

_SAVED_COVERS_LOCK = threading.Lock()

def _persist_saved_cover_cdn_url(sku: str, fname: str, cdn_url: str):
    """Thread-safe write-back of permanent Cloudflare CDN URL (iili.io / i.ibb.co) into saved_covers.json (Neon, all shop keys)."""
    if not cdn_url or not any(h in str(cdn_url).lower() for h in ('iili.io/', 'i.ibb.co/')) or str(cdn_url).startswith('https://iili.io/njU'):
        return
    with _SAVED_COVERS_LOCK:
        try:
            from app.storage_service import save_json_store, get_store_lock, load_json_store
            with get_store_lock("saved_covers.json"):
                sc_db = load_json_store("saved_covers.json", default=dict, raise_on_corrupt=True)
                if not isinstance(sc_db, dict):
                    return
                changed = False
                candidate_keys = [k for k in sc_db.keys() if k == sku or str(k).endswith(f"::{sku}")]
                for ck in candidate_keys:
                    for entry in sc_db.get(ck, []):
                        if isinstance(entry, dict) and fname in str(entry.get("url", "")):
                            if entry.get("cdn_url") != cdn_url:
                                entry["cdn_url"] = cdn_url
                                changed = True
                            break
                if changed:
                    save_json_store("saved_covers.json", sc_db)
        except Exception as e:
            print(f"Persist saved_cover cdn_url warning ({sku}/{fname}):", e)


def _process_single_image(raw_img_url, img_idx, sku, brand, badge_text, shop_name, use_template=True, template_type="standard", item_info=None):
    # Fast path: if already a valid permanent external CDN URL (iili.io / i.ibb.co / pomf2.lain.la / pixhost.to), return immediately!
    if raw_img_url and any(h in str(raw_img_url).lower() for h in ('iili.io/', 'i.ibb.co/', 'pomf2.lain.la/f/', 'pixhost.to/images/')) and _is_valid_external_shopee_url(raw_img_url):
        return (img_idx, str(raw_img_url).strip())

    raw_str = str(raw_img_url or "").strip()
    is_collage_or_comp = ('collage_' in raw_str) or ('comparison_' in raw_str)
    is_cover_file = ('_preview' in raw_str) or ('custom_cover_' in raw_str)
    is_already_framed = (
        not use_template
        or is_collage_or_comp
        or is_cover_file
        or '/static/covers/' in raw_str
    )

    if is_already_framed:
        # Local static file (e.g. /static/covers/SKU_..._preview.jpg or /static/covers/collage_...jpg)
        if '/static/covers/' in raw_str:
            fname = os.path.basename(raw_str.split('/static/covers/')[-1].split('?')[0])
            if not fname:
                return (img_idx, None)
            matched_entry = None
            fallback_ktw_src = None

            # 1. Check collage DB for collage_/comparison_ files first (NEVER overwrite a collage with Cover #1!)
            if is_collage_or_comp:
                try:
                    from app.storage_service import load_json_store
                    coll_db = load_json_store("product_collages.json", default=dict)
                    for centry in (coll_db.get(sku, []) if isinstance(coll_db, dict) else []):
                        if isinstance(centry, dict) and fname in str(centry.get("url", "")):
                            c_u = str(centry.get("cdn_url") or "")
                            if _is_valid_external_shopee_url(c_u):
                                return (img_idx, c_u)
                except Exception as e_c:
                    print(f"Collage lookup warning ({sku}/{fname}):", e_c)
            else:
                # 2. Check saved_covers.json for existing permanent cdn_url + regeneration metadata (shop-aware!)
                try:
                    from app.storage_service import load_json_store
                    sc_db = load_json_store("saved_covers.json", default=dict)
                    is_bp = bool(
                        "bigpower" in str(fname).lower()
                        or "bigpower" in str(shop_name or "").lower()
                        or "big power" in str(shop_name or "").lower()
                    )
                    pref_key = f"shop_2::{sku}" if is_bp else sku
                    candidate_keys = [pref_key] + [k for k in (sc_db.keys() if isinstance(sc_db, dict) else []) if k != pref_key and (k == sku or str(k).endswith(f"::{sku}"))]
                    for ck in candidate_keys:
                        for entry in (sc_db.get(ck, []) if isinstance(sc_db, dict) else []):
                            if isinstance(entry, dict) and fname in str(entry.get("url", "")):
                                matched_entry = entry
                                c_u = str(entry.get("cdn_url") or "")
                                if _is_valid_external_shopee_url(c_u):
                                    return (img_idx, c_u)
                                break
                        if matched_entry:
                            break
                    # Only fall back to shop-matching sku_entries[0] for genuine cover files — NEVER cross-shop!
                    shop_entries = (sc_db.get(pref_key, []) if isinstance(sc_db, dict) else []) or []
                    if not matched_entry and is_cover_file and shop_entries and isinstance(shop_entries[0], dict):
                        matched_entry = shop_entries[0]
                except Exception as e_sc:
                    print(f"Saved cover lookup warning ({sku}/{fname}):", e_sc)

            local_raw_path = os.path.join("app/static/covers", fname)
            cached_cdn = get_cached_cdn_url(fname)
            if cached_cdn and _is_valid_external_shopee_url(cached_cdn):
                if not is_collage_or_comp:
                    _persist_saved_cover_cdn_url(sku, fname, cached_cdn)
                return (img_idx, cached_cdn)

            # Self-heal on the spot if Render ephemeral disk was wiped after a deploy/restart!
            if not is_collage_or_comp and not (os.path.exists(local_raw_path) and os.path.getsize(local_raw_path) > 5000):
                try:
                    from app.storage_service import load_json_store
                    # Check gallery_angle_map first if this is a gallery angle file
                    gmap = load_json_store("gallery_angle_map.json", default=dict)
                    g_info = gmap.get(fname) if isinstance(gmap, dict) else None
                    if isinstance(g_info, dict) and g_info.get("raw_url"):
                        src_img_url = g_info["raw_url"]
                        fallback_ktw_src = src_img_url
                        os.makedirs(os.path.dirname(local_raw_path), exist_ok=True)
                        if g_info.get("use_template"):
                            generate_cover(
                                src_img_url,
                                local_raw_path,
                                brand=g_info.get("brand") or brand,
                                sku=sku,
                                badge_text=g_info.get("badge_text") or badge_text,
                                shop_name=g_info.get("shop_name") or shop_name,
                                overwrite=True,
                                template_type="standard",
                                hd_scale=2,
                            )
                        else:
                            from app.image_service import fetch_image_safe, _save_jpeg_atomic
                            im_raw = fetch_image_safe(src_img_url)
                            try:
                                im_rgb = im_raw if im_raw.mode == 'RGB' else im_raw.convert('RGB')
                                try:
                                    _save_jpeg_atomic(im_rgb, local_raw_path, quality=86)
                                finally:
                                    if im_rgb is not im_raw:
                                        im_rgb.close()
                            finally:
                                im_raw.close()
                    else:
                        specs = (matched_entry.get("specs") if isinstance(matched_entry, dict) else None) or {}
                        if not specs:
                            c_all = load_json_store("cover_customizations.json", default=dict)
                            if isinstance(c_all, dict) and isinstance(c_all.get(sku), dict):
                                specs = c_all.get(sku) or {}
                        if not specs and isinstance(item_info, dict):
                            specs = item_info

                        src_img_url = (matched_entry.get("image_url") if isinstance(matched_entry, dict) else None) or None
                        if not src_img_url or '/static/covers/' in str(src_img_url):
                            ktw_det = get_product_detail(sku) or {}
                            ktw_imgs = extract_product_images(ktw_det)
                            src_img_url = ktw_imgs[0] if ktw_imgs else None
                        fallback_ktw_src = src_img_url

                        if src_img_url:
                            os.makedirs(os.path.dirname(local_raw_path), exist_ok=True)
                            heal_brand = (matched_entry.get("brand") if isinstance(matched_entry, dict) else None) or brand or clean_brand_name(None, sku)
                            heal_shop = (matched_entry.get("shop_name") if isinstance(matched_entry, dict) else None) or shop_name or ("BIGPOWER TOOLS" if "bigpower" in fname.lower() else "MEGATOOL")
                            heal_badge = (matched_entry.get("badge_text") if isinstance(matched_entry, dict) else None) or badge_text or "มีสต็อกพร้อมส่งทันที"
                            heal_tmpl = (matched_entry.get("template_type") if isinstance(matched_entry, dict) else None) or ("standard" if "_standard_" in fname else "auto_spec")
                            generate_cover(
                                src_img_url,
                                local_raw_path,
                                brand=heal_brand,
                                sku=sku,
                                badge_text=heal_badge,
                                shop_name=heal_shop,
                                overwrite=True,
                                template_type=heal_tmpl,
                                custom_model=specs.get("custom_model"),
                                custom_category=specs.get("custom_category"),
                                custom_hero_pills=specs.get("custom_hero_pills"),
                                custom_spec_cards=specs.get("custom_spec_cards"),
                                custom_trust_s1=specs.get("custom_trust_s1"),
                                custom_trust_s2=specs.get("custom_trust_s2"),
                                hd_scale=2
                            )
                    clear_image_caches()
                    gc.collect()
                except Exception as heal_err:
                    print(f"Export cover self-heal failed for {sku}/{fname}:", heal_err)

            if os.path.exists(local_raw_path) and os.path.getsize(local_raw_path) > 5000:
                cdn_retries = 3 if img_idx == 0 else 2
                uploaded_cdn = upload_to_cdn(local_raw_path, max_retries=cdn_retries, fast_fail=True)
                if _is_valid_external_shopee_url(uploaded_cdn):
                    if not is_collage_or_comp:
                        _persist_saved_cover_cdn_url(sku, fname, uploaded_cdn)
                    return (img_idx, uploaded_cdn)

            # NEVER emit onrender.com URL into Shopee Excel! Fallback to direct external KTW HTTPS URL if available.
            if fallback_ktw_src and _is_valid_external_shopee_url(fallback_ktw_src):
                return (img_idx, fallback_ktw_src)
            if not is_collage_or_comp:
                try:
                    ktw_det = get_product_detail(sku) or {}
                    ktw_imgs = extract_product_images(ktw_det)
                    if ktw_imgs and _is_valid_external_shopee_url(ktw_imgs[0]):
                        return (img_idx, ktw_imgs[0])
                except Exception:
                    pass
            return (img_idx, None)

        url_hash = hashlib.md5(raw_str.encode('utf-8')).hexdigest()[:10]
        raw_filename = f"raw_{sku}_{url_hash}.jpg"
        local_raw_path = os.path.join("app/static/covers", raw_filename)
        _record_gallery_angle(raw_filename, sku, raw_str, False, brand, shop_name, badge_text)
        # Instant Neon/memory CDN cache hit BEFORE downloading KTW image!
        cached_cdn = get_cached_cdn_url(raw_filename)
        if cached_cdn and _is_valid_external_shopee_url(cached_cdn):
            return (img_idx, cached_cdn)
        try:
            if not os.path.exists(local_raw_path):
                from app.image_service import fetch_image_safe, _save_jpeg_atomic
                im = fetch_image_safe(raw_str)
                try:
                    im_rgb = im if im.mode == 'RGB' else im.convert('RGB')
                    try:
                        _save_jpeg_atomic(im_rgb, local_raw_path, quality=86)
                    finally:
                        if im_rgb is not im:
                            im_rgb.close()
                finally:
                    im.close()

            # Tier 1: External permanent Cloudflare CDN (iili.io)
            if os.path.exists(local_raw_path):
                cdn_retries = 3 if img_idx == 0 else 2
                uploaded_cdn = upload_to_cdn(local_raw_path, max_retries=cdn_retries, fast_fail=True)
                if _is_valid_external_shopee_url(uploaded_cdn):
                    if os.environ.get("RENDER"):
                        try:
                            os.remove(local_raw_path)
                        except OSError:
                            pass
                    return (img_idx, uploaded_cdn)
        except Exception as e:
            print(f"Error processing raw/framed image for {sku} {img_idx}:", e)

        # Tier 2: Direct original KTW HTTPS image URL (NEVER onrender.com!)
        if _is_valid_external_shopee_url(raw_str):
            return (img_idx, raw_str)
        return (img_idx, None)

    # Raw KTW angle photos with per-image framing ON always receive the clean Standard shop template frame at 2400x2400 Ultra-HD.
    cur_tmpl_type = "standard"
    from app.image_service import STANDARD_FRAME_LAYOUT_VER
    url_hash = hashlib.md5(f"{raw_str}_{brand}_{badge_text}_{shop_name}_standard_{STANDARD_FRAME_LAYOUT_VER}".encode('utf-8')).hexdigest()[:10]
    filename = f"{sku}_{url_hash}.jpg"
    local_img_path = os.path.join("app/static/covers", filename)
    _record_gallery_angle(filename, sku, raw_str, True, brand, shop_name, badge_text)

    # Instant Neon/memory CDN cache hit BEFORE downloading KTW or running Pillow!
    cached_cdn = get_cached_cdn_url(filename)
    if cached_cdn and _is_valid_external_shopee_url(cached_cdn):
        return (img_idx, cached_cdn)

    # Keep full 2400x2400 Ultra-HD quality on ALL images (#1-#9)
    try:
        if not (os.path.exists(local_img_path) and os.path.getsize(local_img_path) > 5000):
            generate_cover(
                raw_str,
                local_img_path,
                brand=brand,
                sku=sku,
                badge_text=badge_text,
                shop_name=shop_name,
                template_type=cur_tmpl_type,
                hd_scale=2
            )
        # Tier 1: External permanent Cloudflare CDN (Freeimage iili.io — higher retries for Cover #1!)
        cdn_retries = 3 if img_idx == 0 else 2
        uploaded_cdn = upload_to_cdn(local_img_path, max_retries=cdn_retries, fast_fail=True)
        if _is_valid_external_shopee_url(uploaded_cdn):
            if os.environ.get("RENDER"):
                try:
                    os.remove(local_img_path)
                except OSError:
                    pass
            return (img_idx, uploaded_cdn)
    except Exception as e:
        print(f"Error applying template to {sku} image {img_idx}:", e)

    # Tier 2: Direct original high-res KTW HTTPS image URL (NEVER emit onrender.com!)
    if _is_valid_external_shopee_url(raw_str):
        return (img_idx, raw_str)

    return (img_idx, None)


def prepare_single_export_item(item_info: dict, shop_name: str = 'MEGATOOL', shop_id: str = 'shop_1') -> dict:
    """
    Prepares & caches ALL Shopee export images for 1 single SKU to permanent CDN + Neon PostgreSQL,
    using the EXACT same cache keys & framing rules as export_shopee_batch().
    Designed for Render 512MB RAM: processes 1 image at a time, trims Linux heap, and persists to Neon
    immediately so a 25-SKU export can auto-resume per SKU with ZERO lost progress and ZERO HTTP 404s.
    """
    sku = str((item_info or {}).get('sku') or '').strip()
    if not sku:
        return {"success": False, "sku": "", "prepared_images": 0, "total_images": 0}

    badge_text = item_info.get('badge')
    detail = get_product_detail(sku) or {}
    brand = clean_brand_name(detail.get('manufacturer'), sku)
    ktw_default_imgs = extract_product_images(detail)

    custom_images = item_info.get('selected_images')
    if custom_images and isinstance(custom_images, list) and len(custom_images) > 0:
        raw_images = [u for u in custom_images if u and 'uguu.se' not in str(u).lower()]
    else:
        raw_images = list(ktw_default_imgs)

    selected_cover = item_info.get('selected_image')
    if selected_cover and 'uguu.se' in str(selected_cover).lower():
        selected_cover = None
    if selected_cover:
        if selected_cover in raw_images:
            raw_images.remove(selected_cover)
        raw_images.insert(0, selected_cover)
    if not raw_images and ktw_default_imgs:
        raw_images = list(ktw_default_imgs)
    raw_images = raw_images[:9]

    use_template = bool(item_info.get('use_template', True))
    unframed_images = {str(x).strip() for x in (item_info.get('unframed_images') or []) if str(x).strip()}
    unframed_fnames = {os.path.basename(x.split('?')[0].replace('\\', '/')) for x in unframed_images} - {''}

    def should_apply_template(img_u):
        if not img_u or not use_template:
            return False
        if unframed_images:
            u_str = str(img_u).strip()
            u_fname = os.path.basename(u_str.split('?')[0].replace('\\', '/'))
            if u_str in unframed_images or (u_fname and u_fname in unframed_fnames):
                return False
        return True

    cdn_urls = []
    tmpl_type = item_info.get('template_type', 'auto_spec')
    for idx, u in enumerate(raw_images):
        try:
            _, cdn_url = _process_single_image(
                u,
                idx,
                sku,
                brand,
                badge_text,
                shop_name,
                use_template=should_apply_template(u),
                template_type=tmpl_type,
                item_info=item_info,
            )
            if _is_valid_external_shopee_url(cdn_url):
                cdn_urls.append(cdn_url)
        except Exception as e:
            print(f"prepare_single_export_item warning ({sku} idx={idx}):", e)

    # Flush CDN cache + gallery angle map to Neon immediately and reclaim RAM
    try:
        flush_cdn_cache_to_db()
    except Exception as e_cdn:
        print(f"prepare_single_export_item CDN flush warning ({sku}):", e_cdn)
    try:
        _flush_gallery_angle_map()
    except Exception:
        pass
    clear_image_caches()
    gc.collect()
    return {
        "success": True,
        "sku": sku,
        "prepared_images": len(cdn_urls),
        "total_images": len(raw_images),
    }


def col_to_idx(col_str):
    num = 0
    for ch in col_str:
        num = num * 26 + (ord(ch.upper()) - ord('A') + 1)
    return num

def export_shopee_batch(
    product_items,
    output_filename='Shopee_Batch_Export.xlsx',
    shop_name='MEGATOOL',
    is_variation_group=False,
    export_mode='smart_mixed',
    parent_title=None,
    variation_group_name='รุ่นสินค้า',
    comparison_card_url=None,
    include_comparison=True,
    progress_callback=None,
    shop_id='shop_1',
    meta_out=None,
):
    """
    Takes product_items: [{'sku': '...', 'price': 145, 'badge': '...'}]
    Generates branded template images for ALL angles (2400x2400 Ultra-HD), uploads to external CDN,
    and injects into official Shopee template with strict OOXML integrity and ZERO onrender.com URLs.
    """
    if not os.path.exists(TEMPLATE_PATH):
        raise FileNotFoundError(f"Template {TEMPLATE_PATH} not found")

    # Sanitize output filename strictly (prevent path traversal writes!)
    raw_base = os.path.basename(str(output_filename or 'Shopee_Batch_Export.xlsx').replace('\\', '/'))
    safe_output_filename = re.sub(r'[^a-zA-Z0-9._-]', '_', raw_base).lstrip('.') or 'Shopee_Batch_Export.xlsx'
    if not safe_output_filename.lower().endswith('.xlsx'):
        safe_output_filename += '.xlsx'

    warnings_list = []
    uguu_url_count = 0

    # Prefetch all KTW product details concurrently in one burst
    try:
        prefetch_product_details([it.get('sku') for it in (product_items or []) if isinstance(it, dict) and it.get('sku')])
    except Exception as e_pre:
        print("Prefetch warning:", e_pre)

    with open(TEMPLATE_PATH, 'rb') as f:
        zip_bytes = f.read()

    with zipfile.ZipFile(io.BytesIO(zip_bytes), 'r') as in_zip:
        ss_bytes = in_zip.read('xl/sharedStrings.xml')
        s2_bytes = in_zip.read('xl/worksheets/sheet2.xml')
        orig_files = [(item.filename, in_zip.read(item.filename)) for item in in_zip.infolist()]

    ss_root = ET.fromstring(ss_bytes)
    ns = {'main': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
    XML_SPACE_ATTR = '{http://www.w3.org/XML/1998/namespace}space'

    existing_si = list(ss_root.findall('main:si', ns))
    current_si_count = len(existing_si)
    existing_count_attr = int(ss_root.attrib.get('count') or current_si_count)
    added_str_refs = 0

    existing_map = {}
    for i, si in enumerate(existing_si):
        t = si.find('main:t', ns)
        if t is not None and t.text is not None:
            existing_map[t.text] = i

    new_strings_map = {}

    def get_or_add_str(val):
        nonlocal added_str_refs
        val_str = _sanitize_xml_text(val)
        added_str_refs += 1
        if val_str in existing_map:
            return existing_map[val_str]
        if val_str in new_strings_map:
            return new_strings_map[val_str]

        idx = current_si_count + len(new_strings_map)
        new_strings_map[val_str] = idx
        si_elem = ET.Element('{http://schemas.openxmlformats.org/spreadsheetml/2006/main}si')
        t_elem = ET.SubElement(si_elem, '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t')
        if val_str and (val_str[0].isspace() or val_str[-1].isspace() or '\n' in val_str):
            t_elem.set(XML_SPACE_ATTR, 'preserve')
        t_elem.text = val_str
        ss_root.append(si_elem)
        return idx

    def append_sorted_cells(row_el, cells_d, r_num):
        for col_l in sorted(cells_d.keys(), key=col_to_idx):
            c_type, val = cells_d[col_l]
            if val is None or val == "":
                continue
            c_node = ET.SubElement(row_el, '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}c', {'r': f"{col_l}{r_num}"})
            if c_type == 's':
                c_node.attrib['t'] = 's'
                s_idx = get_or_add_str(val)
                v_node = ET.SubElement(c_node, '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}v')
                v_node.text = str(s_idx)
            else:
                v_node = ET.SubElement(c_node, '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}v')
                v_node.text = str(val)

    # Read sheet2.xml
    s2_root = ET.fromstring(s2_bytes)
    sheet_data = s2_root.find('main:sheetData', ns)

    # Dynamically detect template columns & shipping channels from Row 1 of sheet2.xml
    ss_list = []
    for si in existing_si:
        ss_list.append(''.join((t_el.text or '') for t_el in si.findall('.//main:t', ns)))

    total_cols = 41
    last_col_letter = 'AO'
    shipping_channel_cols = []
    row1_el = None
    for r_el in sheet_data.findall('main:row', ns):
        if r_el.attrib.get('r') == '1':
            row1_el = r_el
            break
    if row1_el is not None:
        max_c_idx = 0
        max_c_let = 'AO'
        for c_el in row1_el.findall('main:c', ns):
            ref = c_el.attrib.get('r', '')
            col_let = ''.join(ch for ch in ref if ch.isalpha())
            if not col_let:
                continue
            c_idx = col_to_idx(col_let)
            if c_idx > max_c_idx:
                max_c_idx = c_idx
                max_c_let = col_let
            val = ''
            v_el = c_el.find('main:v', ns)
            if c_el.attrib.get('t') == 's' and v_el is not None and v_el.text is not None:
                s_i = int(v_el.text)
                if 0 <= s_i < len(ss_list):
                    val = ss_list[s_i]
            elif v_el is not None and v_el.text is not None:
                val = v_el.text
            if val.startswith('channel_id.'):
                shipping_channel_cols.append((col_let, val))
        if max_c_idx > 0:
            total_cols = max_c_idx
            last_col_letter = max_c_let

    if not shipping_channel_cols:
        shipping_channel_cols = [
            ('AI', 'channel_id.7000|0|0'),
            ('AJ', 'channel_id.7001|0|0'),
            ('AK', 'channel_id.7002|0|0'),
            ('AL', 'channel_id.70036|0|0'),
            ('AM', 'channel_id.70074|0|0'),
        ]

    def apply_shipping_channels(cells_dict, weight_kg=1.0, enable_both_std_and_bulky=False, force_bulky=None):
        """
        Enables Shopee shipping channels cleanly:
        - Single <=20kg or all-standard group: Standard Delivery (7000) = เปิด, Bulky (7001) = ปิด
        - Single >20kg or all-bulky group:    Standard Delivery (7000) = ปิด,  Bulky (7001) = เปิด
        - Mixed-weight variation group (has BOTH <=20kg and >20kg models):
            BOTH 7000 & 7001 = เปิด on ALL rows so Shopee's product-level channel validator
            (code 333500007: models with no valid channels) validates every model!
        """
        if enable_both_std_and_bulky:
            enabled_prefixes = ('channel_id.7000', 'channel_id.7001')
        else:
            is_bulky = bool(force_bulky) if force_bulky is not None else (float(weight_kg or 1.0) > 20.0)
            enabled_prefixes = ('channel_id.7001',) if is_bulky else ('channel_id.7000',)

        has_enabled = False
        for col_let, hdr_key in shipping_channel_cols:
            if any(hdr_key.startswith(pref + '|') or hdr_key == pref for pref in enabled_prefixes):
                cells_dict[col_let] = ('s', "เปิด")
                has_enabled = True
            else:
                cells_dict[col_let] = ('s', "ปิด")
        if not has_enabled and shipping_channel_cols:
            cells_dict[shipping_channel_cols[0][0]] = ('s', "เปิด")

    start_row = 7

    def process_item_data(item_info):
        nonlocal uguu_url_count
        sku = item_info['sku']
        override_price = item_info.get('price')
        badge_text = item_info.get('badge')
        custom_var_name = item_info.get('variation_name')
        
        detail = get_product_detail(sku)
        if not detail:
            warnings_list.append(f"ไม่พบข้อมูล SKU {sku} บน KTW (ข้ามรายการนี้)")
            return None
            
        brand = clean_brand_name(detail.get('manufacturer'), sku)
        raw_name = detail.get('name', sku)
        raw_desc = clean_html(detail.get('description', ''))
        price_obj = detail.get('price') if isinstance(detail.get('price'), dict) else {}
        cost_price = float(price_obj.get('value') or 0.0)
        raw_warrenty = extract_warranty_from_detail(detail)
        
        if override_price and float(override_price) > 0:
            sale_price = round(float(override_price), 2)
        elif cost_price > 0:
            sale_price = float(calculate_shop_price(cost_price, shop_id))
        else:
            warnings_list.append(f"SKU {sku}: ไม่พบราคาขายและราคาทุน KTW=0 (ข้ามรายการเพื่อป้องกันการส่งออกราคาผิดพลาด)")
            return None
            
        stock_obj = detail.get('stock') if isinstance(detail.get('stock'), dict) else {}
        stock_qty = stock_obj.get('stockLevel', 0)
        if stock_qty is None or stock_qty < 0:
            stock_qty = 0
            
        weight_kg = 1.0
        width_cm = 10
        length_cm = 15
        height_cm = 10
        units = detail.get('conversionUnits') or []
        if units and isinstance(units[0], dict):
            u0 = units[0]
            try:
                raw_w = float(u0.get('conversionGross') or u0.get('conversionNet') or 1.0)
                weight_kg = max(0.05, round(raw_w, 2))
            except (TypeError, ValueError):
                weight_kg = 1.0
            try:
                length_cm = max(1, int(round(float(u0.get('conversionLength') or 150.0) / 10.0)))
            except (TypeError, ValueError):
                length_cm = 15
            try:
                width_cm = max(1, int(round(float(u0.get('conversionWidth') or 100.0) / 10.0)))
            except (TypeError, ValueError):
                width_cm = 10
            try:
                height_cm = max(1, int(round(float(u0.get('conversionHeight') or 100.0) / 10.0)))
            except (TypeError, ValueError):
                height_cm = 10
        elif detail.get('weight'):
            try:
                weight_kg = max(0.05, round(float(detail.get('weight')), 2))
            except (TypeError, ValueError):
                weight_kg = 1.0

        ktw_default_imgs = extract_product_images(detail)
        custom_images = item_info.get('selected_images')
        if custom_images and isinstance(custom_images, list) and len(custom_images) > 0:
            raw_images = [u for u in custom_images if u and 'uguu.se' not in str(u).lower()]
        else:
            raw_images = list(ktw_default_imgs)

        selected_cover = item_info.get('selected_image')
        if selected_cover and 'uguu.se' in str(selected_cover).lower():
            selected_cover = None
        if selected_cover:
            if selected_cover in raw_images:
                raw_images.remove(selected_cover)
            raw_images.insert(0, selected_cover)
        # Always guarantee the 1st product photo is selected as Cover #1 if user didn't pick/customize one
        if not raw_images and ktw_default_imgs:
            raw_images = list(ktw_default_imgs)
        raw_images = raw_images[:9]

        use_template = bool(item_info.get('use_template', True))
        unframed_images = {str(x).strip() for x in (item_info.get('unframed_images') or []) if str(x).strip()}
        unframed_fnames = {os.path.basename(x.split('?')[0].replace('\\', '/')) for x in unframed_images} - {''}

        def should_apply_template(img_u):
            if not img_u or not use_template:
                return False
            if unframed_images:
                u_str = str(img_u).strip()
                u_fname = os.path.basename(u_str.split('?')[0].replace('\\', '/'))
                if u_str in unframed_images or (u_fname and u_fname in unframed_fnames):
                    return False
            return True

        cdn_results = {}
        # Strictly 1 worker on Render 512MB RAM so decoded 2400x2400 images NEVER overlap in RAM!
        done_imgs = 0
        total_imgs = len(raw_images)
        export_img_workers = 1 if os.environ.get("RENDER") else 4
        with concurrent.futures.ThreadPoolExecutor(max_workers=export_img_workers) as executor:
            future_to_idx = {
                executor.submit(
                    _process_single_image, 
                    u, 
                    idx, 
                    sku, 
                    brand, 
                    badge_text, 
                    shop_name, 
                    use_template=should_apply_template(u),
                    template_type=item_info.get('template_type', 'auto_spec'),
                    item_info=item_info
                ): idx
                for idx, u in enumerate(raw_images)
            }
            for fut in concurrent.futures.as_completed(future_to_idx):
                idx = future_to_idx[fut]
                done_imgs += 1
                try:
                    img_idx, cdn_url = fut.result()
                    if _is_valid_external_shopee_url(cdn_url):
                        cdn_results[img_idx] = cdn_url
                        if 'uguu.se' in cdn_url.lower():
                            uguu_url_count += 1
                except Exception as e:
                    print(f"Failed processing image {idx} for {sku}:", e)
                if progress_callback and total_imgs > 1:
                    try:
                        progress_callback(processed_count, total_items, f"{sku} (รูป {done_imgs}/{total_imgs})")
                    except Exception:
                        pass

        # Release Pillow image memory immediately after each SKU (thread-safe!)
        clear_image_caches()
        gc.collect()

        # Guarantee Cover #1 (index 0) is NEVER missing — fallback to 1st valid external product image!
        if 0 not in cdn_results:
            fallback_cover = None
            if raw_images and _is_valid_external_shopee_url(raw_images[0]):
                fallback_cover = raw_images[0]
            elif ktw_default_imgs:
                fallback_cover = next((u for u in ktw_default_imgs if _is_valid_external_shopee_url(u)), None)
            if fallback_cover:
                cdn_results[0] = fallback_cover

        cdn_urls = [cdn_results[i] for i in range(len(raw_images)) if i in cdn_results]
        if not cdn_urls and raw_images:
            cdn_urls = [u for u in raw_images if _is_valid_external_shopee_url(u)]
        if not cdn_urls and ktw_default_imgs:
            cdn_urls = [u for u in ktw_default_imgs if _is_valid_external_shopee_url(u)][:9]

        # Warn clearly if any Cover #1 could only use direct shop.ktw.co.th (Shopee's overseas crawler may fail to fetch KTW directly)
        if cdn_urls and 'shop.ktw.co.th' in str(cdn_urls[0]).lower():
            warnings_list.append(f"SKU {sku}: อัปโหลดรูปปกขึ้น CDN ภายนอกไม่สำเร็จทั้ง 3 ช่องทาง (ใช้ลิงก์ KTW สำรอง — หากรูปไม่ขึ้นบน Shopee กรุณากดส่งออก SKU นี้อีกครั้ง)")

        var_cover = cdn_urls[0] if cdn_urls else ""

        opt_name = (custom_var_name or "").strip()
        if not opt_name:
            opt_name = auto_clean_option_name(raw_name, sku, brand)
        if len(opt_name) > 20:
            opt_name = opt_name[:20]

        return {
            "sku": sku,
            "raw_name": raw_name,
            "raw_desc": raw_desc,
            "brand": brand,
            "sale_price": sale_price,
            "stock_qty": stock_qty,
            "weight_kg": weight_kg,
            "length_cm": length_cm,
            "width_cm": width_cm,
            "height_cm": height_cm,
            "opt_name": opt_name,
            "warrenty": raw_warrenty,
            "var_cover": var_cover,
            "cdn_urls": cdn_urls,
            "item_info": item_info
        }

    def write_single_row(p_data, r_num):
        sku = p_data['sku']
        brand = p_data['brand']
        raw_name = p_data['raw_name']
        raw_desc = p_data['raw_desc']
        item_info = p_data['item_info']
        
        from app.title_service import get_custom_shopee_title, save_custom_shopee_title
        rec_seo_title = build_shopee_seo_title(brand, raw_name, sku, is_variation_group=False, warranty=p_data.get('warrenty') or '', description=raw_desc)
        persisted_title = get_custom_shopee_title(sku, raw_ktw_name=raw_name, shop_id=shop_id)
        ui_title = (item_info.get('shopee_title') or item_info.get('custom_shopee_title') or '').strip()
        if ui_title and ui_title != raw_name.strip():
            shopee_title = ui_title
            if ui_title != rec_seo_title:
                save_custom_shopee_title(sku, ui_title, source="export_batch", shop_id=shop_id)
        elif persisted_title and persisted_title.strip():
            shopee_title = persisted_title.strip()
        else:
            shopee_title = rec_seo_title

        if len(shopee_title) > 120:
            shopee_title = shopee_title[:117] + "..."

        single_war = p_data['warrenty']
        warranty_section = ""
        if single_war and single_war != '-':
            warranty_section = f"""\n\n【 การรับประกันสินค้าและศูนย์บริการ 】
• การรับประกัน: ประกันศูนย์แท้ {single_war}
• เงื่อนไขการรับประกัน: ครอบคลุมข้อบกพร่องจากการผลิตตามมาตรฐานศูนย์บริการอย่างเป็นทางการ
• หากมีข้อสงสัยหรือต้องการส่งตรวจเช็ค สามารถติดต่อประสานงานผ่านร้านค้าได้ตลอดอายุการใช้งานครับ"""

        brand_hdr = f"[{brand} แท้ 100%] " if brand else ""
        shopee_desc = f"""{brand_hdr}{raw_name}
สินค้าของแท้ 100% สต็อกไทย พร้อมส่งทันที

【 จุดเด่นและสเปกสินค้า 】
{raw_desc}

【 ข้อมูลจำเพาะ 】
• แบรนด์: {brand or 'แท้มาตรฐานศูนย์'}{warranty_section}

【 มั่นใจได้เมื่อซื้อกับเรา 】
• สินค้าของแท้ 100% ส่งตรงจากตัวแทนจำหน่ายอย่างเป็นทางการ
• สินค้าใหม่มือ 1 บรรจุในกล่องแพ็คเกจซีลเรียบร้อย พร้อมส่งถึงมือคุณอย่างปลอดภัย
• สินค้ามีสต็อกจริงพร้อมส่ง จัดส่งรวดเร็วทุกวัน มีบริการเก็บเงินปลายทาง (COD) ครับ"""

        if len(shopee_desc) > 3000:
            shopee_desc = shopee_desc[:2997] + "..."

        cat_id = detect_shopee_category(raw_name, brand)

        row_elem = ET.Element('{http://schemas.openxmlformats.org/spreadsheetml/2006/main}row', {'r': str(r_num), 'spans': f'1:{total_cols}'})
        cells = {}
        cells['A'] = ('n', cat_id)
        cells['B'] = ('s', shopee_title)
        cells['C'] = ('s', shopee_desc)
        cells['I'] = ('s', sku)
        cells['P'] = ('n', p_data['sale_price'])
        cells['Q'] = ('n', p_data['stock_qty'])
        cells['R'] = ('s', sku)

        cols_img = ['V', 'W', 'X', 'Y', 'Z', 'AA', 'AB', 'AC', 'AD']
        valid_urls = [u for u in p_data['cdn_urls'] if _is_valid_external_shopee_url(u)]
        for c_idx, col_l in enumerate(cols_img):
            if c_idx < len(valid_urls):
                cells[col_l] = ('s', valid_urls[c_idx])

        cells['AE'] = ('n', p_data['weight_kg'])
        cells['AF'] = ('n', int(p_data['length_cm']))
        cells['AG'] = ('n', int(p_data['width_cm']))
        cells['AH'] = ('n', int(p_data['height_cm']))
        apply_shipping_channels(cells, weight_kg=p_data['weight_kg'])

        append_sorted_cells(row_elem, cells, r_num)
        sheet_data.append(row_elem)
        return r_num + 1

    def write_variation_group(processed_items, start_r_num, integration_no, group_parent_title=None, tier_name="รุ่นสินค้า"):
        nonlocal uguu_url_count
        if not processed_items:
            return start_r_num

        first_p = processed_items[0]
        group_brand = first_p['brand']
        first_sku = first_p['sku']
        parent_sku = f"PARENT_{first_sku}"
        group_cat_id = detect_shopee_category(first_p['raw_name'], group_brand)

        if group_parent_title and str(group_parent_title).strip():
            final_parent_title = str(group_parent_title).strip()
        else:
            final_parent_title = build_shopee_seo_title(
                group_brand,
                first_p['raw_name'],
                parent_sku,
                is_variation_group=True,
                warranty=first_p.get('warrenty') or '',
                description=first_p.get('raw_desc') or '',
            )
        if len(final_parent_title) > 120:
            final_parent_title = final_parent_title[:117] + "..."

        valid_warranties = [p['warrenty'] for p in processed_items if p.get('warrenty') and p['warrenty'] != '-']
        warranty_section = ""
        if valid_warranties:
            actual_war = valid_warranties[0]
            warranty_section = f"""\n\n【 การรับประกันสินค้าและศูนย์บริการ 】
• การรับประกัน: ประกันศูนย์แท้ {actual_war}
• เงื่อนไขการรับประกัน: ครอบคลุมข้อบกพร่องจากการผลิตตามมาตรฐานศูนย์บริการอย่างเป็นทางการ
• หากมีข้อสงสัยหรือต้องการส่งตรวจเช็ค สามารถติดต่อประสานงานผ่านร้านค้าได้ตลอดอายุการใช้งานครับ"""

        confidence_section = f"""\n\n【 มั่นใจได้เมื่อซื้อกับเรา 】
• สินค้าของแท้ 100% ส่งตรงจากตัวแทนจำหน่ายอย่างเป็นทางการ
• สินค้าใหม่มือ 1 บรรจุในกล่องแพ็คเกจซีลเรียบร้อย พร้อมส่งถึงมือคุณอย่างปลอดภัย
• สินค้ามีสต็อกจริงพร้อมส่ง จัดส่งรวดเร็วทุกวัน มีบริการเก็บเงินปลายทาง (COD) ครับ"""

        brand_hdr = f"[{group_brand} แท้ 100%] " if group_brand else ""
        header_text = f"{brand_hdr}รวมตัวเลือกสินค้าคุณภาพมาตรฐานสากล\nสินค้าของแท้ 100% สต็อกไทย พร้อมส่งทันที\n\n【 รายละเอียดตัวเลือกสินค้าในรายการนี้ 】"

        fixed_len = len(header_text) + len(warranty_section) + len(confidence_section) + 60
        total_budget_for_items = max(600, 2900 - fixed_len)
        budget_per_item = max(120, total_budget_for_items // max(1, len(processed_items)))

        item_blocks = []
        for p in processed_items:
            opt_title = p['opt_name']
            p_war = f" | รับประกัน: {p['warrenty']}" if (p.get('warrenty') and p['warrenty'] != '-') else ""
            item_header = f"▶ ตัวเลือก: {opt_title}{p_war}"
            p_desc = p.get('raw_desc', '').strip()
            formatted_body = prioritize_variation_lines(p_desc, budget=budget_per_item)
            item_blocks.append(f"{item_header}\n{formatted_body}")

        desc_bullet_text = "\n\n".join(item_blocks)
        final_parent_desc = f"{header_text}\n\n{desc_bullet_text}{warranty_section}{confidence_section}"
        if len(final_parent_desc) > 3000:
            final_parent_desc = final_parent_desc[:2997] + "..."

        # Build gallery images (strictly external CDN URLs — ZERO onrender.com!)
        all_gallery_images = []
        for p in processed_items:
            if _is_valid_external_shopee_url(p['var_cover']) and p['var_cover'] not in all_gallery_images:
                all_gallery_images.append(p['var_cover'])
        
        final_gallery = all_gallery_images[:9]
        if include_comparison:
            if _is_valid_external_shopee_url(comparison_card_url):
                if comparison_card_url in final_gallery:
                    final_gallery.remove(comparison_card_url)
                if len(final_gallery) > 0:
                    final_gallery.insert(1, comparison_card_url)
                else:
                    final_gallery.append(comparison_card_url)
            elif len(processed_items) > 1:
                try:
                    var_skus = "_".join([p['sku'] for p in processed_items])
                    comp_hash = hashlib.md5(f"comp_{var_skus}_v2".encode('utf-8')).hexdigest()[:8]
                    comp_file = f"comparison_{comp_hash}.jpg"
                    comp_local = os.path.join("app/static/covers", comp_file)
                    from app.image_service import generate_comparison_card
                    generate_comparison_card(processed_items, comp_local, parent_title=final_parent_title, shop_name=shop_name)
                    uploaded_comp = upload_to_cdn(comp_local, max_retries=2, force=True, fast_fail=True)
                    clear_image_caches()
                    gc.collect()
                    if _is_valid_external_shopee_url(uploaded_comp):
                        if 'uguu.se' in uploaded_comp.lower():
                            uguu_url_count += 1
                        if len(final_gallery) > 0:
                            final_gallery.insert(1, uploaded_comp)
                        else:
                            final_gallery.append(uploaded_comp)
                except Exception as comp_err:
                    print("Auto comparison card generation in batch:", comp_err)

        if len(final_gallery) < 9:
            for p in processed_items:
                for u in p.get('cdn_urls', []):
                    if _is_valid_external_shopee_url(u) and u not in final_gallery and len(final_gallery) < 9:
                        final_gallery.append(u)
        final_gallery = final_gallery[:9]

        clean_var_tier = (tier_name or "รุ่นสินค้า").strip()
        if len(clean_var_tier) > 14:
            clean_var_tier = clean_var_tier[:14]

        # Compute product-level shipping channels across ALL variations in this group so Shopee
        # NEVER rejects mixed-weight groups with code 333500007 ("models with no valid channels error").
        group_has_bulky = any(float(p.get('weight_kg') or 1.0) > 20.0 for p in processed_items)
        group_has_standard = any(float(p.get('weight_kg') or 1.0) <= 20.0 for p in processed_items)
        group_mixed_channels = bool(group_has_bulky and group_has_standard)
        group_all_bulky = bool(group_has_bulky and not group_has_standard)

        # Guarantee unique option names in Column L (Shopee rejects duplicate variation option names!)
        used_opt_names = set()
        r_num = start_r_num
        for idx, p_item in enumerate(processed_items):
            row_elem = ET.Element('{http://schemas.openxmlformats.org/spreadsheetml/2006/main}row', {'r': str(r_num), 'spans': f'1:{total_cols}'})
            cells = {}
            cells['A'] = ('n', group_cat_id)
            cells['B'] = ('s', final_parent_title)
            cells['C'] = ('s', final_parent_desc)
            cells['I'] = ('s', parent_sku)
            cells['J'] = ('s', str(integration_no))
            cells['K'] = ('s', clean_var_tier)

            base_opt = (p_item['opt_name'] or "มาตรฐาน").strip()[:20]
            clean_opt = base_opt
            suffix_n = 2
            while clean_opt.lower() in used_opt_names:
                suf = f"-{suffix_n}"
                clean_opt = base_opt[:20 - len(suf)].rstrip() + suf
                suffix_n += 1
            used_opt_names.add(clean_opt.lower())

            cells['L'] = ('s', clean_opt)
            if _is_valid_external_shopee_url(p_item['var_cover']):
                cells['M'] = ('s', p_item['var_cover'])

            cells['P'] = ('n', p_item['sale_price'])
            cells['Q'] = ('n', p_item['stock_qty'])
            cells['R'] = ('s', p_item['sku'])

            if idx == 0:
                cols_img = ['V', 'W', 'X', 'Y', 'Z', 'AA', 'AB', 'AC', 'AD']
                for c_idx, col_l in enumerate(cols_img):
                    if c_idx < len(final_gallery):
                        cells[col_l] = ('s', final_gallery[c_idx])

            cells['AE'] = ('n', p_item['weight_kg'])
            cells['AF'] = ('n', int(p_item['length_cm']))
            cells['AG'] = ('n', int(p_item['width_cm']))
            cells['AH'] = ('n', int(p_item['height_cm']))
            apply_shipping_channels(
                cells,
                weight_kg=p_item['weight_kg'],
                enable_both_std_and_bulky=group_mixed_channels,
                force_bulky=group_all_bulky,
            )

            append_sorted_cells(row_elem, cells, r_num)
            sheet_data.append(row_elem)
            r_num += 1

        return r_num

    # Build lookup for listed products scoped strictly to the exporting shop_id (no multi-shop collision!)
    listed_lookup = {}
    try:
        from app.storage_service import load_json_store
        all_lp_data = load_json_store("listed_products.json", default=dict)
        if isinstance(all_lp_data, dict):
            s_items = all_lp_data.get(shop_id)
            if isinstance(s_items, dict):
                for sku_k, v in s_items.items():
                    if isinstance(v, dict):
                        listed_lookup[sku_k] = v
    except Exception as e_lp:
        print("Warning loading listed_products for grouping:", e_lp)

    # Count occurrences of normalized non-empty shopee_url in the current export batch
    url_counts = {}
    for it in product_items:
        sku = it.get('sku')
        u = _normalize_shopee_url(it.get('shopee_url') or (listed_lookup.get(sku, {}).get('shopee_url')) or '')
        if u:
            url_counts[u] = url_counts.get(u, 0) + 1

    batches = [] # List of tuples: ('single' | 'group', [items], group_title, group_tier)
    eff_mode = export_mode or ("variations" if is_variation_group else "smart_mixed")

    if eff_mode == 'single':
        for it in product_items:
            batches.append(('single', [it], None, None))
    elif eff_mode == 'variations':
        batches.append(('group', product_items, parent_title, variation_group_name or "รุ่นสินค้า"))
    else: # 'smart_mixed'
        from collections import OrderedDict
        group_map = OrderedDict()
        for it in product_items:
            sku = it.get('sku')
            gid = (it.get('group_id') or (listed_lookup.get(sku, {}).get('group_id')) or '').strip()
            u = _normalize_shopee_url(it.get('shopee_url') or (listed_lookup.get(sku, {}).get('shopee_url')) or '')
            
            if gid:
                key = f"group_{gid}"
            elif u and url_counts.get(u, 0) > 1:
                key = f"url_{u}"
            else:
                key = f"single_{sku}"

            if key not in group_map:
                group_map[key] = {
                    'items': [],
                    'parent_title': it.get('group_parent_title') or (listed_lookup.get(sku, {}).get('group_parent_title')),
                    'tier_name': (it.get('group_tier_name') or variation_group_name or "รุ่นสินค้า").strip() or "รุ่นสินค้า"
                }
            group_map[key]['items'].append(it)
            if not group_map[key]['parent_title'] and it.get('group_parent_title'):
                group_map[key]['parent_title'] = it.get('group_parent_title')
            if it.get('group_tier_name') and group_map[key]['tier_name'] in ("", "รุ่นสินค้า"):
                group_map[key]['tier_name'] = str(it.get('group_tier_name')).strip()

        for key, g_info in group_map.items():
            g_items = g_info['items']
            if len(g_items) > 1:
                batches.append(('group', g_items, g_info['parent_title'] or parent_title, g_info['tier_name']))
            else:
                batches.append(('single', g_items, None, None))

    current_row_num = start_row
    var_group_counter = 101
    total_items = len(product_items)
    processed_count = 0

    for b_type, b_items, b_title, b_tier in batches:
        if b_type == 'single':
            if progress_callback:
                try:
                    progress_callback(processed_count, total_items, b_items[0]['sku'])
                except Exception as cb_e:
                    print("Progress callback warning:", cb_e)
            p_data = process_item_data(b_items[0])
            processed_count += 1
            if progress_callback:
                try:
                    progress_callback(processed_count, total_items, b_items[0]['sku'])
                except Exception as cb_e:
                    print("Progress callback warning:", cb_e)
            if p_data:
                current_row_num = write_single_row(p_data, current_row_num)
            if processed_count % 3 == 0:
                try:
                    flush_cdn_cache_to_db()
                except Exception:
                    pass
        else: # 'group'
            group_processed = []
            for it in b_items:
                if progress_callback:
                    try:
                        progress_callback(processed_count, total_items, it['sku'])
                    except Exception as cb_e:
                        print("Progress callback warning:", cb_e)
                p_data = process_item_data(it)
                processed_count += 1
                if progress_callback:
                    try:
                        progress_callback(processed_count, total_items, it['sku'])
                    except Exception as cb_e:
                        print("Progress callback warning:", cb_e)
                if p_data:
                    group_processed.append(p_data)
                if processed_count % 3 == 0:
                    try:
                        flush_cdn_cache_to_db()
                    except Exception:
                        pass
            
            if group_processed:
                current_row_num = write_variation_group(
                    group_processed,
                    current_row_num,
                    integration_no=var_group_counter,
                    group_parent_title=b_title,
                    tier_name=b_tier
                )
                var_group_counter += 1

    # Persist any newly uploaded CDN URLs & gallery angle map to Neon PostgreSQL
    try:
        flush_cdn_cache_to_db()
    except Exception as e_cdn:
        print("CDN cache DB flush warning:", e_cdn)
    try:
        _flush_gallery_angle_map()
    except Exception as e_gm:
        print("Gallery angle map flush warning:", e_gm)

    if uguu_url_count > 0:
        warnings_list.append(
            f"มีรูปภาพ {uguu_url_count} รูปที่ใช้ลิงก์สำรองชั่วคราว (uguu.se อายุ 3 ชม.) เนื่องจาก iili.io ขัดข้องชั่วคราว — กรุณาอัปโหลดไฟล์ Excel ขึ้น Shopee ภายใน 3 ชั่วโมงครับ"
        )

    if isinstance(meta_out, dict):
        meta_out["warnings"] = warnings_list
        meta_out["uguu_count"] = uguu_url_count
        meta_out["exported_rows"] = max(0, current_row_num - start_row)

    # Update sharedStrings counts accurately
    unique_ss = current_si_count + len(new_strings_map)
    ss_root.attrib['count'] = str(existing_count_attr + added_str_refs)
    ss_root.attrib['uniqueCount'] = str(unique_ss)
    new_ss_xml = ET.tostring(ss_root, encoding='utf-8', xml_declaration=True)

    # Update dimension (never point to empty row 7 if 0 items exported)
    last_row = max(start_row - 1, current_row_num - 1)
    dim = s2_root.find('main:dimension', ns)
    if dim is not None:
        dim.attrib['ref'] = f'A1:{last_col_letter}{last_row}'
    new_s2_xml = ET.tostring(s2_root, encoding='utf-8', xml_declaration=True)

    # Repackage zip cleanly with fresh ZipInfo entries
    out_io = io.BytesIO()
    with zipfile.ZipFile(out_io, 'w', compression=zipfile.ZIP_DEFLATED) as out_zip:
        for fname_in_zip, raw_b in orig_files:
            zinfo = zipfile.ZipInfo(fname_in_zip)
            zinfo.compress_type = zipfile.ZIP_DEFLATED
            if fname_in_zip == 'xl/sharedStrings.xml':
                out_zip.writestr(zinfo, new_ss_xml)
            elif fname_in_zip == 'xl/worksheets/sheet2.xml':
                out_zip.writestr(zinfo, new_s2_xml)
            else:
                out_zip.writestr(zinfo, raw_b)

    os.makedirs("app/static", exist_ok=True)
    export_path = os.path.join("app/static", safe_output_filename)
    with open(export_path, 'wb') as f_out:
        f_out.write(out_io.getvalue())

    return f"/static/{safe_output_filename}"
