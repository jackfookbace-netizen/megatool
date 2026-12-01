import os
import zipfile
import io
import re
import json
import xml.etree.ElementTree as ET
from app.image_service import generate_cover, upload_to_cdn, get_cached_cdn_url, flush_cdn_cache_to_db

# Keep official OOXML default namespace (<worksheet xmlns="..."> instead of <ns0:worksheet>)
ET.register_namespace('', 'http://schemas.openxmlformats.org/spreadsheetml/2006/main')
from app.ktw_service import get_product_detail, prefetch_product_details, clean_brand_name, detect_brand_from_sku, extract_product_images
from app.seo_service import build_shopee_seo_title, detect_shopee_category, auto_clean_option_name, get_brand_warranty_info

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
        from app.storage_service import save_json_store
        gmap_p = os.path.join("app/data", "gallery_angle_map.json")
        existing = {}
        if os.path.exists(gmap_p):
            try:
                with open(gmap_p, "r", encoding="utf-8") as gf:
                    d = json.load(gf)
                    if isinstance(d, dict):
                        existing = d
            except Exception:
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
    """Thread-safe write-back of permanent Cloudflare iili.io URL into saved_covers.json (Neon)."""
    if not cdn_url or 'iili.io' not in str(cdn_url):
        return
    with _SAVED_COVERS_LOCK:
        try:
            sc_path = "app/data/saved_covers.json"
            if not os.path.exists(sc_path):
                return
            with open(sc_path, "r", encoding="utf-8") as f:
                sc_db = json.load(f)
            if not isinstance(sc_db, dict):
                return
            changed = False
            for entry in sc_db.get(sku, []):
                if isinstance(entry, dict) and fname in str(entry.get("url", "")):
                    if entry.get("cdn_url") != cdn_url:
                        entry["cdn_url"] = cdn_url
                        changed = True
                    break
            if changed:
                from app.storage_service import save_json_store
                save_json_store("saved_covers.json", sc_db)
        except Exception as e:
            print(f"Persist saved_cover cdn_url warning ({sku}/{fname}):", e)


def _process_single_image(raw_img_url, img_idx, sku, brand, badge_text, shop_name, use_template=True, template_type="standard", item_info=None):
    import hashlib
    import requests

    # Fast path: if already on Cloudflare iili.io CDN (e.g. saved cover or collage), return immediately!
    if raw_img_url and 'iili.io' in str(raw_img_url):
        return (img_idx, str(raw_img_url).strip())

    is_already_framed = (
        not use_template or 
        'collage_' in str(raw_img_url) or 
        'comparison_' in str(raw_img_url) or
        '_preview' in str(raw_img_url) or
        'custom_cover_' in str(raw_img_url) or
        '/static/covers/' in str(raw_img_url)
    )

    if is_already_framed:
        # If the file is already a local static file (like /static/covers/collage_... or _preview.jpg)
        if '/static/covers/' in str(raw_img_url):
            fname = str(raw_img_url).split('/static/covers/')[-1].split('?')[0]
            matched_entry = None
            # Check saved_covers.json first for existing permanent cdn_url + metadata for regeneration
            try:
                if os.path.exists("app/data/saved_covers.json"):
                    with open("app/data/saved_covers.json", "r", encoding="utf-8") as sc_f:
                        sc_db = json.load(sc_f)
                    sku_entries = sc_db.get(sku, []) if isinstance(sc_db, dict) else []
                    for entry in sku_entries:
                        if isinstance(entry, dict) and fname in str(entry.get("url", "")):
                            matched_entry = entry
                            c_u = str(entry.get("cdn_url") or "")
                            if c_u.startswith("http") and "onrender.com" not in c_u:
                                return (img_idx, c_u)
                            break
                    if not matched_entry and sku_entries and isinstance(sku_entries[0], dict):
                        matched_entry = sku_entries[0]
            except Exception:
                pass

            local_raw_path = f"app/static/covers/{fname}"
            cached_cdn = get_cached_cdn_url(fname)
            if cached_cdn:
                _persist_saved_cover_cdn_url(sku, fname, cached_cdn)
                return (img_idx, cached_cdn)

            # Self-heal on the spot if Render ephemeral disk was wiped after a deploy/restart!
            if not (os.path.exists(local_raw_path) and os.path.getsize(local_raw_path) > 5000):
                try:
                    specs = (matched_entry.get("specs") if isinstance(matched_entry, dict) else None) or {}
                    if not specs and os.path.exists("app/data/cover_customizations.json"):
                        with open("app/data/cover_customizations.json", "r", encoding="utf-8") as cf:
                            c_all = json.load(cf)
                            if isinstance(c_all, dict) and isinstance(c_all.get(sku), dict):
                                specs = c_all.get(sku) or {}
                    if not specs and isinstance(item_info, dict):
                        specs = item_info

                    src_img_url = (matched_entry.get("image_url") if isinstance(matched_entry, dict) else None) or None
                    if not src_img_url or '/static/covers/' in str(src_img_url):
                        ktw_det = get_product_detail(sku) or {}
                        ktw_imgs = extract_product_images(ktw_det)
                        src_img_url = ktw_imgs[0] if ktw_imgs else None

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
                        try:
                            import gc
                            from app.image_service import _HERO_PRODUCT_CACHE, _RAW_IMG_CACHE
                            _HERO_PRODUCT_CACHE.clear()
                            _RAW_IMG_CACHE.clear()
                            gc.collect()
                        except Exception:
                            pass
                except Exception as heal_err:
                    print(f"Export cover self-heal failed for {sku}/{fname}:", heal_err)

            if os.path.exists(local_raw_path) and os.path.getsize(local_raw_path) > 5000:
                uploaded_cdn = upload_to_cdn(local_raw_path, max_retries=2, fast_fail=True)
                if uploaded_cdn and uploaded_cdn.startswith('http'):
                    _persist_saved_cover_cdn_url(sku, fname, uploaded_cdn)
                    return (img_idx, uploaded_cdn)
            return (img_idx, f"https://megatool-yrho.onrender.com/static/covers/{fname}")

        url_hash = hashlib.md5(raw_img_url.encode('utf-8')).hexdigest()[:10]
        raw_filename = f"raw_{sku}_{url_hash}.jpg"
        local_raw_path = f"app/static/covers/{raw_filename}"
        _record_gallery_angle(raw_filename, sku, raw_img_url, False, brand, shop_name, badge_text)
        # Instant Neon/memory CDN cache hit BEFORE downloading KTW image!
        cached_cdn = get_cached_cdn_url(raw_filename)
        if cached_cdn:
            return (img_idx, cached_cdn)
        try:
            if not os.path.exists(local_raw_path):
                from app.image_service import fetch_image_safe
                im = fetch_image_safe(raw_img_url)
                im.convert('RGB').save(local_raw_path, 'JPEG', quality=92)

            # Tier 1: Cloudflare CDN
            if os.path.exists(local_raw_path):
                uploaded_cdn = upload_to_cdn(local_raw_path, max_retries=1, fast_fail=True)
                if uploaded_cdn and uploaded_cdn.startswith('http'):
                    return (img_idx, uploaded_cdn)

                # Tier 2: Public Render server URL
                render_url = f"https://megatool-yrho.onrender.com/static/covers/{raw_filename}"
                return (img_idx, render_url)
        except Exception as e:
            print(f"Error processing raw/framed image for {sku} {img_idx}:", e)

        # Tier 3: Direct original KTW image URL
        if raw_img_url and raw_img_url.startswith('http'):
            return (img_idx, raw_img_url)
        return (img_idx, None)

    # Auto-Spec covers are already pre-rendered & saved in "รูปปกที่แต่งแล้ว" (handled by is_already_framed above).
    # Raw KTW angle photos with per-image framing ON always receive the clean Standard shop template frame.
    cur_tmpl_type = "standard"
    info = item_info or {}
    c_model = info.get('custom_model')
    c_cat = info.get('custom_category')
    c_pills = info.get('custom_hero_pills')
    c_cards = info.get('custom_spec_cards')
    c_s1 = info.get('custom_trust_s1')
    c_s2 = info.get('custom_trust_s2')
    # Standard angle frame only depends on raw_img_url + brand + badge_text + shop_name -> stable cache key across re-exports!
    url_hash = hashlib.md5(f"{raw_img_url}_{brand}_{badge_text}_{shop_name}_standard".encode('utf-8')).hexdigest()[:10]
    local_img_path = f"app/static/covers/{sku}_{url_hash}.jpg"
    filename = f"{sku}_{url_hash}.jpg"
    _record_gallery_angle(filename, sku, raw_img_url, True, brand, shop_name, badge_text)

    # Instant Neon/memory CDN cache hit BEFORE downloading KTW or running Pillow!
    cached_cdn = get_cached_cdn_url(filename)
    if cached_cdn:
        return (img_idx, cached_cdn)

    # Keep full 2400x2400 Ultra-HD quality on ALL images (#1-#9)
    try:
        if not (os.path.exists(local_img_path) and os.path.getsize(local_img_path) > 5000):
            generate_cover(
                raw_img_url,
                local_img_path,
                brand=brand,
                sku=sku,
                badge_text=badge_text,
                shop_name=shop_name,
                template_type=cur_tmpl_type,
                custom_model=c_model,
                custom_category=c_cat,
                custom_hero_pills=c_pills,
                custom_spec_cards=c_cards,
                custom_trust_s1=c_s1,
                custom_trust_s2=c_s2,
                hd_scale=2
            )
        # Tier 1: Cloudflare CDN (Freeimage / iili.io) with fast batch circuit breaker
        uploaded_cdn = upload_to_cdn(local_img_path, max_retries=1, fast_fail=True)
        if uploaded_cdn and uploaded_cdn.startswith('http'):
            return (img_idx, uploaded_cdn)

        # Tier 2: Public Render server URL (branded template cover)
        if os.path.exists(local_img_path):
            render_url = f"https://megatool-yrho.onrender.com/static/covers/{filename}"
            return (img_idx, render_url)
    except Exception as e:
        print(f"Error applying template to {sku} image {img_idx}:", e)
        if os.path.exists(local_img_path):
            render_url = f"https://megatool-yrho.onrender.com/static/covers/{filename}"
            return (img_idx, render_url)

    # Tier 3: Direct original high-res KTW image URL
    if raw_img_url and raw_img_url.startswith('http'):
        return (img_idx, raw_img_url)

    return (img_idx, None)


def col_to_idx(col_str):
    num = 0
    for ch in col_str:
        num = num * 26 + (ord(ch.upper()) - ord('A') + 1)
    return num

def export_shopee_batch(product_items, output_filename='Shopee_Batch_Export.xlsx', shop_name='MEGATOOL', is_variation_group=False, export_mode='smart_mixed', parent_title=None, variation_group_name='รุ่นสินค้า', comparison_card_url=None, include_comparison=True, progress_callback=None):
    """
    Takes product_items: [{'sku': '...', 'price': 145, 'badge': '...'}]
    Generates branded template images for ALL angles, uploads to CDN, and injects into official Shopee template.
    Supports export_mode='smart_mixed' (auto groups multi-variation items + separates single items),
    'single' (all separate products), or 'variations' (all in 1 variation group).
    """
    if not os.path.exists(TEMPLATE_PATH):
        raise FileNotFoundError(f"Template {TEMPLATE_PATH} not found")

    # Prefetch all KTW product details concurrently in one burst
    try:
        prefetch_product_details([it.get('sku') for it in (product_items or []) if isinstance(it, dict) and it.get('sku')])
    except Exception as e_pre:
        print("Prefetch warning:", e_pre)

    with open(TEMPLATE_PATH, 'rb') as f:
        zip_bytes = f.read()

    in_zip = zipfile.ZipFile(io.BytesIO(zip_bytes), 'r')
    ss_bytes = in_zip.read('xl/sharedStrings.xml')
    ss_root = ET.fromstring(ss_bytes)
    ns = {'main': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}

    current_si_count = len(list(ss_root.findall('main:si', ns)))
    existing_map = {}
    for i, si in enumerate(ss_root.findall('main:si', ns)):
        t = si.find('main:t', ns)
        if t is not None and t.text:
            existing_map[t.text] = i

    new_strings = []

    def get_or_add_str(val):
        nonlocal current_si_count
        val_str = str(val) if val is not None else ""
        if val_str in existing_map:
            return existing_map[val_str]
        if val_str in new_strings:
            return current_si_count + new_strings.index(val_str)
            
        new_strings.append(val_str)
        idx = current_si_count + len(new_strings) - 1
        si_elem = ET.Element('{http://schemas.openxmlformats.org/spreadsheetml/2006/main}si')
        t_elem = ET.SubElement(si_elem, '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t')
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
    s2_bytes = in_zip.read('xl/worksheets/sheet2.xml')
    s2_root = ET.fromstring(s2_bytes)
    sheet_data = s2_root.find('main:sheetData', ns)

    # Dynamically detect template columns & shipping channels from Row 1 of sheet2.xml
    # (Supports both 39-col A..AM and 41-col A..AO with SPX Pickup/Locker channels AL/AM, plus any future Shopee channels!)
    ss_list = []
    for si in ss_root.findall('main:si', ns):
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

    def apply_shipping_channels(cells_dict):
        has_enabled = False
        for col_let, hdr_key in shipping_channel_cols:
            if hdr_key.startswith('channel_id.7000|') or hdr_key == 'channel_id.7000':
                cells_dict[col_let] = ('s', "เปิด")
                has_enabled = True
            else:
                cells_dict[col_let] = ('s', "ปิด")
        if not has_enabled and shipping_channel_cols:
            cells_dict[shipping_channel_cols[0][0]] = ('s', "เปิด")

    start_row = 7

    def process_item_data(item_info):
        sku = item_info['sku']
        override_price = item_info.get('price')
        badge_text = item_info.get('badge')
        custom_var_name = item_info.get('variation_name')
        
        detail = get_product_detail(sku)
        if not detail:
            return None
            
        brand = clean_brand_name(detail.get('manufacturer'), sku)
        raw_name = detail.get('name', sku)
        raw_desc = clean_html(detail.get('description', ''))
        cost_price = detail.get('price', {}).get('value', 0)
        raw_warrenty = (detail.get('warrenty') or '').strip()
        
        if override_price and float(override_price) > 0:
            sale_price = float(override_price)
        else:
            target_net = max(cost_price * 1.07, cost_price + 30)
            sale_price = round(target_net / (1 - 0.28), 0)
            
        stock_qty = detail.get('stock', {}).get('stockLevel', 0)
        if stock_qty is None or stock_qty < 0:
            stock_qty = 0
            
        weight_kg = 1.0
        width_cm = 10.0
        length_cm = 15.0
        height_cm = 10.0
        units = detail.get('conversionUnits', [])
        if units:
            u0 = units[0]
            weight_kg = u0.get('conversionGross', 1.0)
            length_cm = round(u0.get('conversionLength', 150.0) / 10.0, 1)
            width_cm = round(u0.get('conversionWidth', 100.0) / 10.0, 1)
            height_cm = round(u0.get('conversionHeight', 100.0) / 10.0, 1)

        custom_images = item_info.get('selected_images')
        if custom_images and isinstance(custom_images, list) and len(custom_images) > 0:
            raw_images = [u for u in custom_images if u]
        else:
            raw_images = extract_product_images(detail)

        selected_cover = item_info.get('selected_image')
        if selected_cover:
            if selected_cover in raw_images:
                raw_images.remove(selected_cover)
            raw_images.insert(0, selected_cover)
        raw_images = raw_images[:9]

        use_template = item_info.get('use_template', True)
        unframed_images = set(item_info.get('unframed_images') or [])

        def should_apply_template(img_u):
            if not img_u:
                return False
            if unframed_images:
                u_fname = str(img_u).split('/')[-1].split('?')[0]
                if img_u in unframed_images or any(u_fname in str(x) for x in unframed_images):
                    return False
                return True
            return use_template

        cdn_results = {}
        # Keep max_workers=2 on Render 512MB RAM so full 2400x2400 Ultra-HD never triggers OOM
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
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
                try:
                    img_idx, cdn_url = fut.result()
                    if cdn_url and cdn_url.startswith('http'):
                        cdn_results[img_idx] = cdn_url
                except Exception as e:
                    print(f"Failed processing image {idx} for {sku}:", e)

        # Release Pillow image memory immediately after each SKU to stay well below 512MB RAM
        try:
            import gc
            from app.image_service import _HERO_PRODUCT_CACHE, _RAW_IMG_CACHE
            _HERO_PRODUCT_CACHE.clear()
            _RAW_IMG_CACHE.clear()
            gc.collect()
        except Exception:
            pass

        cdn_urls = [cdn_results[i] for i in range(len(raw_images)) if i in cdn_results]
        if not cdn_urls and raw_images:
            cdn_urls = [u for u in raw_images if u and u.startswith('http')]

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
        persisted_title = get_custom_shopee_title(sku, raw_ktw_name=raw_name)
        ui_title = (item_info.get('shopee_title') or item_info.get('custom_shopee_title') or '').strip()
        if ui_title and ui_title != raw_name.strip() and ui_title != rec_seo_title:
            shopee_title = ui_title
            save_custom_shopee_title(sku, ui_title, source="export_batch")
        elif persisted_title and persisted_title.strip() and persisted_title.strip() != rec_seo_title:
            shopee_title = persisted_title.strip()
        else:
            shopee_title = rec_seo_title

        single_war = p_data['warrenty']
        warranty_section = ""
        if single_war and single_war != '-':
            warranty_section = f"""\n\n【 การรับประกันสินค้าและศูนย์บริการ 】
• การรับประกัน: ประกันศูนย์แท้ {single_war}
• เงื่อนไขการรับประกัน: ครอบคลุมข้อบกพร่องจากการผลิตตามมาตรฐานศูนย์บริการอย่างเป็นทางการ
• หากมีข้อสงสัยหรือต้องการส่งตรวจเช็ค สามารถติดต่อประสานงานผ่านร้านค้าได้ตลอดอายุการใช้งานครับ"""

        shopee_desc = f"""[{brand} แท้ 100%] {raw_name}
สินค้าของแท้ 100% สต็อกไทย พร้อมส่งทันที

【 จุดเด่นและสเปกสินค้า 】
{raw_desc}

【 ข้อมูลจำเพาะ 】
• แบรนด์: {brand}{warranty_section}

【 มั่นใจได้เมื่อซื้อกับเรา 】
• สินค้าของแท้ 100% ส่งตรงจากตัวแทนจำหน่ายอย่างเป็นทางการ
• สินค้าใหม่มือ 1 บรรจุในกล่องแพ็คเกจซีลเรียบร้อย พร้อมส่งถึงมือคุณอย่างปลอดภัย
• สินค้ามีสต็อกจริงพร้อมส่ง จัดส่งรวดเร็วทุกวัน มีบริการเก็บเงินปลายทาง (COD) ครับ"""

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
        for c_idx, col_l in enumerate(cols_img):
            if c_idx < len(p_data['cdn_urls']):
                cells[col_l] = ('s', p_data['cdn_urls'][c_idx])

        cells['AE'] = ('n', p_data['weight_kg'])
        cells['AF'] = ('n', int(p_data['length_cm']))
        cells['AG'] = ('n', int(p_data['width_cm']))
        cells['AH'] = ('n', int(p_data['height_cm']))
        apply_shipping_channels(cells)

        append_sorted_cells(row_elem, cells, r_num)
        sheet_data.append(row_elem)
        return r_num + 1

    def write_variation_group(processed_items, start_r_num, integration_no, group_parent_title=None, tier_name="รุ่นสินค้า"):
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
            final_parent_title = build_shopee_seo_title(group_brand, first_p['raw_name'], parent_sku, is_variation_group=True)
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

        header_text = f"[{group_brand} แท้ 100%] รวมตัวเลือกสินค้าคุณภาพมาตรฐานสากล\nสินค้าของแท้ 100% สต็อกไทย พร้อมส่งทันที\n\n【 รายละเอียดตัวเลือกสินค้าในรายการนี้ 】"

        fixed_len = len(header_text) + len(warranty_section) + len(confidence_section) + 50
        total_budget_for_items = max(1000, 2900 - fixed_len)
        budget_per_item = max(400, total_budget_for_items // len(processed_items))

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

        # Build gallery images
        all_gallery_images = []
        for p in processed_items:
            if p['var_cover'] and p['var_cover'] not in all_gallery_images:
                all_gallery_images.append(p['var_cover'])
        
        final_gallery = all_gallery_images[:9]
        if include_comparison:
            if comparison_card_url and str(comparison_card_url).startswith('http'):
                if comparison_card_url in final_gallery:
                    final_gallery.remove(comparison_card_url)
                if len(final_gallery) > 0:
                    final_gallery.insert(1, comparison_card_url)
                else:
                    final_gallery.append(comparison_card_url)
            elif len(processed_items) > 1:
                try:
                    import hashlib
                    var_skus = "_".join([p['sku'] for p in processed_items])
                    comp_hash = hashlib.md5(f"comp_{var_skus}_v2".encode('utf-8')).hexdigest()[:8]
                    comp_file = f"comparison_{comp_hash}.jpg"
                    comp_local = f"app/static/covers/{comp_file}"
                    from app.image_service import generate_comparison_card
                    generate_comparison_card(processed_items, comp_local, parent_title=final_parent_title, shop_name=shop_name)
                    uploaded_comp = upload_to_cdn(comp_local, force=True)
                    comp_url = uploaded_comp if (uploaded_comp and uploaded_comp.startswith('http')) else f"https://megatool-yrho.onrender.com/static/covers/{comp_file}"
                    if comp_url:
                        if len(final_gallery) > 0:
                            final_gallery.insert(1, comp_url)
                        else:
                            final_gallery.append(comp_url)
                except Exception as comp_err:
                    print("Auto comparison card generation in batch:", comp_err)

        if len(final_gallery) < 9:
            for p in processed_items:
                for u in p.get('cdn_urls', []):
                    if u and u not in final_gallery and len(final_gallery) < 9:
                        final_gallery.append(u)
        final_gallery = final_gallery[:9]

        clean_var_tier = (tier_name or "รุ่นสินค้า").strip()
        if len(clean_var_tier) > 14:
            clean_var_tier = clean_var_tier[:14]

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
            clean_opt = (p_item['opt_name'] or "มาตรฐาน").strip()
            if len(clean_opt) > 20:
                clean_opt = clean_opt[:20]
            cells['L'] = ('s', clean_opt)
            if p_item['var_cover']:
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
            apply_shipping_channels(cells)

            append_sorted_cells(row_elem, cells, r_num)
            sheet_data.append(row_elem)
            r_num += 1

        return r_num

    # Build lookup for listed products so shared shopee URLs and group info are known
    listed_lookup = {}
    try:
        lp_path = os.path.join(APP_DIR, 'data', 'listed_products.json')
        if os.path.exists(lp_path):
            with open(lp_path, 'r', encoding='utf-8') as f_lp:
                all_lp_data = json.load(f_lp)
                for s_key, s_items in all_lp_data.items():
                    if isinstance(s_items, dict):
                        for sku_k, v in s_items.items():
                            if isinstance(v, dict) and sku_k not in listed_lookup:
                                listed_lookup[sku_k] = v
    except Exception as e_lp:
        print("Warning loading listed_products for grouping:", e_lp)

    # Count occurrences of non-empty shopee_url in the current export batch
    url_counts = {}
    for it in product_items:
        sku = it.get('sku')
        u = (it.get('shopee_url') or (listed_lookup.get(sku, {}).get('shopee_url')) or '').strip()
        if u and u not in ['https://shopee.co.th', 'https://shopee.co.th/']:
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
            u = (it.get('shopee_url') or (listed_lookup.get(sku, {}).get('shopee_url')) or '').strip()
            
            if gid:
                key = f"group_{gid}"
            elif u and u not in ['https://shopee.co.th', 'https://shopee.co.th/'] and url_counts.get(u, 0) > 1:
                key = f"url_{u}"
            else:
                key = f"single_{sku}"

            if key not in group_map:
                group_map[key] = {
                    'items': [],
                    'parent_title': it.get('group_parent_title') or (listed_lookup.get(sku, {}).get('group_parent_title')),
                    'tier_name': variation_group_name or "รุ่นสินค้า"
                }
            group_map[key]['items'].append(it)
            if not group_map[key]['parent_title'] and it.get('group_parent_title'):
                group_map[key]['parent_title'] = it.get('group_parent_title')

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
                except Exception:
                    pass
            p_data = process_item_data(b_items[0])
            processed_count += 1
            if progress_callback:
                try:
                    progress_callback(processed_count, total_items, b_items[0]['sku'])
                except Exception:
                    pass
            if p_data:
                current_row_num = write_single_row(p_data, current_row_num)
        else: # 'group'
            group_processed = []
            for it in b_items:
                if progress_callback:
                    try:
                        progress_callback(processed_count, total_items, it['sku'])
                    except Exception:
                        pass
                p_data = process_item_data(it)
                processed_count += 1
                if progress_callback:
                    try:
                        progress_callback(processed_count, total_items, it['sku'])
                    except Exception:
                        pass
                if p_data:
                    group_processed.append(p_data)
            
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

    # Update sharedStrings counts
    total_ss = current_si_count + len(new_strings)
    ss_root.attrib['count'] = str(total_ss)
    ss_root.attrib['uniqueCount'] = str(total_ss)
    new_ss_xml = ET.tostring(ss_root, encoding='utf-8', xml_declaration=True)

    # Update dimension
    last_row = max(start_row, current_row_num - 1)
    dim = s2_root.find('main:dimension', ns)
    if dim is not None:
        dim.attrib['ref'] = f'A1:{last_col_letter}{last_row}'
    new_s2_xml = ET.tostring(s2_root, encoding='utf-8', xml_declaration=True)


    # Repackage zip
    out_io = io.BytesIO()
    out_zip = zipfile.ZipFile(out_io, 'w', compression=zipfile.ZIP_DEFLATED)
    for item in in_zip.infolist():
        if item.filename == 'xl/sharedStrings.xml':
            out_zip.writestr(item, new_ss_xml)
        elif item.filename == 'xl/worksheets/sheet2.xml':
            out_zip.writestr(item, new_s2_xml)
        else:
            out_zip.writestr(item, in_zip.read(item.filename))
    out_zip.close()

    export_path = f"app/static/{output_filename}"
    with open(export_path, 'wb') as f_out:
        f_out.write(out_io.getvalue())

    return f"/static/{output_filename}"
