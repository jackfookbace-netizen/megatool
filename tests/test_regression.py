"""
MegaTool Shopee Web App — Automated Regression Test Suite
=========================================================
Covers all 7 hardened audit areas:
  1. Single Source of Truth (titles, prices, multi-shop isolation, cart sync)
  2. Auto-Spec Cover, Model Extraction, Thai Brand Mapping & SEO v3
  3. Render 512MB RAM / Ephemeral Disk Self-Heal & 2400x2400 Ultra-HD CDN
  4. Shopee Mass Upload Excel OOXML integrity & Mass Update import
  5. Security, Auth enforcement, Path Traversal & SSRF guards

SAFETY GUARANTEE:
  Every test runs against isolated tmp_path storage and explicitly disables
  DATABASE_URL so real shop data (Neon PostgreSQL & app/data/*.json) is NEVER touched.
"""

import io
import json
import os
import re
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

import openpyxl
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from app import (
    auth_service,
    image_service,
    ktw_service,
    listed_service,
    main as app_main,
    seo_service,
    shop_service,
    shopee_service,
    storage_service,
    title_service,
)


# ---------------------------------------------------------------------------
# Helpers & Global Isolation Fixture
# ---------------------------------------------------------------------------

def _make_sample_pil_image(size=(800, 800), color=(220, 60, 40)) -> Image.Image:
    """Create a realistic non-uniform product-like PIL image for fast local rendering."""
    img = Image.new("RGB", size, (255, 255, 255))
    draw = ImageDraw.Draw(img)
    w, h = size
    draw.rectangle([w // 5, h // 5, w * 4 // 5, h * 4 // 5], fill=color, outline=(30, 30, 30), width=6)
    draw.ellipse([w // 3, h // 3, w * 2 // 3, h * 2 // 3], fill=(40, 120, 210))
    return img


@pytest.fixture(autouse=True)
def isolated_storage(tmp_path, monkeypatch):
    """Redirect ALL JSON stores, covers cache, and Neon DB away from production."""
    data_dir = tmp_path / "data"
    covers_dir = tmp_path / "covers"
    data_dir.mkdir(parents=True, exist_ok=True)
    covers_dir.mkdir(parents=True, exist_ok=True)

    # Strictly disable Neon PostgreSQL during all tests
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(storage_service, "_get_db_url", lambda: "")
    monkeypatch.setattr(storage_service, "_DB_HYDRATION_OK", True)
    monkeypatch.setattr(storage_service, "DATA_DIR", str(data_dir))

    # Redirect service-level file paths into tmp_path
    monkeypatch.setattr(listed_service, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(listed_service, "DATA_FILE", str(data_dir / "listed_products.json"))
    monkeypatch.setattr(shop_service, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(shop_service, "SHOPS_FILE", str(data_dir / "shops.json"))
    monkeypatch.setattr(title_service, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(title_service, "TITLES_FILE", str(data_dir / "shopee_custom_titles.json"))
    monkeypatch.setattr(title_service, "LISTED_FILE", str(data_dir / "listed_products.json"))
    monkeypatch.setattr(title_service, "CART_FILE", str(data_dir / "cart.json"))
    monkeypatch.setattr(title_service, "CUST_FILE", str(data_dir / "cover_customizations.json"))

    monkeypatch.setattr(image_service, "CDN_CACHE_DB_PATH", str(data_dir / "cdn_cache.json"))
    monkeypatch.setattr(image_service, "CDN_CACHE_PATH", str(covers_dir / "cdn_cache.json"))
    monkeypatch.setattr(image_service, "COLLAGES_DATA_FILE", str(data_dir / "product_collages.json"))
    monkeypatch.setattr(image_service, "_MEM_CACHE", {})
    monkeypatch.setattr(image_service, "_CDN_DB_HYDRATED", True)
    image_service.clear_image_caches()

    monkeypatch.setattr(app_main, "SAVED_COVERS_FILE", str(data_dir / "saved_covers.json"))
    monkeypatch.setattr(app_main, "COVERS_DIR_REAL", os.path.realpath(str(covers_dir)))
    app_main.export_tasks.clear()

    # Seed clean default shops for tests
    shop_service._init_shops()

    return {"data_dir": data_dir, "covers_dir": covers_dir}


@pytest.fixture()
def auth_headers():
    token = auth_service.create_token({"email": auth_service.AUTHORIZED_EMAIL, "role": "owner"})
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def client():
    return TestClient(app_main.app)


# ===========================================================================
# 1. SINGLE SOURCE OF TRUTH (Titles, Prices, Multi-Shop, Cart Refresh)
# ===========================================================================

def test_custom_title_save_and_delete_no_nameerror_and_syncs_all_stores():
    sku = "DC-DSM21-100"
    # Seed listed, cart, and cover_customizations
    storage_service.save_json_store(
        "listed_products.json",
        {
            "shop_1": {sku: {"sku": sku, "name": "Old Name", "shopee_title": "Old Name", "price": 1200}},
            "shop_2": {sku: {"sku": sku, "name": "Shop2 Name", "shopee_title": "Shop2 Name", "price": 1300}},
        },
    )
    storage_service.save_json_store(
        "cart.json",
        {
            "shop_1": [{"sku": sku, "name": "Old Name", "shopee_title": "Old Name", "price": 1200}],
            "shop_2": [{"sku": sku, "name": "Shop2 Name", "shopee_title": "Shop2 Name", "price": 1300}],
        },
    )
    storage_service.save_json_store("cover_customizations.json", {sku: {"shopee_title": "Old Name"}})

    # Save custom title for shop_1 (previously threw NameError: save_json_store not defined!)
    ok = title_service.save_custom_shopee_title(sku, "DONG CHENG เครื่องเจียร 4 นิ้ว DSM21-100 แต่งเอง", source="manual", shop_id="shop_1")
    assert ok is True
    assert title_service.get_custom_shopee_title(sku, shop_id="shop_1") == "DONG CHENG เครื่องเจียร 4 นิ้ว DSM21-100 แต่งเอง"

    # Verify shop_1 stores updated AND shop_2 was NOT overwritten
    listed = storage_service.load_json_store("listed_products.json", {})
    assert listed["shop_1"][sku]["shopee_title"] == "DONG CHENG เครื่องเจียร 4 นิ้ว DSM21-100 แต่งเอง"
    assert listed["shop_1"][sku]["has_custom_seo_title"] is True
    assert listed["shop_2"][sku]["shopee_title"] == "Shop2 Name"

    cart = storage_service.load_json_store("cart.json", {})
    assert cart["shop_1"][0]["shopee_title"] == "DONG CHENG เครื่องเจียร 4 นิ้ว DSM21-100 แต่งเอง"
    assert cart["shop_2"][0]["shopee_title"] == "Shop2 Name"

    # Save a distinct title for shop_2
    assert title_service.save_custom_shopee_title(sku, "BigPower Title Shop 2", source="manual", shop_id="shop_2") is True
    assert title_service.get_custom_shopee_title(sku, shop_id="shop_1") == "DONG CHENG เครื่องเจียร 4 นิ้ว DSM21-100 แต่งเอง"
    assert title_service.get_custom_shopee_title(sku, shop_id="shop_2") == "BigPower Title Shop 2"

    # Delete custom title for shop_1 -> returns recomputed recommended SEO title and resets has_custom_seo_title without touching shop_2
    fallback_title = title_service.delete_custom_shopee_title(sku, shop_id="shop_1")
    assert fallback_title and "DSM21-100" in fallback_title
    assert title_service.get_custom_shopee_title(sku, shop_id="shop_1") is None
    assert title_service.get_custom_shopee_title(sku, shop_id="shop_2") == "BigPower Title Shop 2"
    listed_after = storage_service.load_json_store("listed_products.json", {})
    assert listed_after["shop_1"][sku]["has_custom_seo_title"] is False


def test_listed_price_update_syncs_to_cart_and_dashboard():
    sku = "M011-M0910B"
    listed_service.save_listed_product(
        sku=sku,
        shopee_url="https://shopee.co.th/product/1/100",
        name="MAKITA M0910B",
        brand="MAKITA",
        cost_price=700,
        price=1250,
        shop_id="shop_1",
    )
    storage_service.save_json_store(
        "cart.json",
        {"shop_1": [{"sku": sku, "name": "MAKITA M0910B", "price": 1250, "cost_price": 700}]},
    )

    updated = listed_service.update_listed_product_price(sku, 1390, shop_id="shop_1")
    assert updated is not None
    assert updated["price"] == 1390.0

    # Cart MUST reflect the updated price automatically
    cart = storage_service.load_json_store("cart.json", {})
    assert cart["shop_1"][0]["price"] == 1390.0

    # Clearing variation_name to empty string must be allowed
    listed_service.save_listed_product(
        sku=sku,
        shopee_url="https://shopee.co.th/product/1/100",
        name="MAKITA M0910B",
        brand="MAKITA",
        cost_price=700,
        price=1390,
        variation_name="4 นิ้ว",
        shop_id="shop_1",
    )
    assert listed_service.get_listed_product(sku, shop_id="shop_1")["variation_name"] == "4 นิ้ว"
    listed_service.save_listed_product(
        sku=sku,
        shopee_url="https://shopee.co.th/product/1/100",
        name="MAKITA M0910B",
        brand="MAKITA",
        cost_price=700,
        price=1390,
        variation_name="",
        shop_id="shop_1",
    )
    assert listed_service.get_listed_product(sku, shop_id="shop_1")["variation_name"] == ""


def test_calculate_shop_price_uses_shop_settings_and_zero_cost_guard():
    # Zero or negative cost must return 0 (never ฿42!)
    assert shop_service.calculate_shop_price(0, "shop_1") == 0
    assert shop_service.calculate_shop_price(-50, "shop_1") == 0
    assert shop_service.calculate_shop_price(None, "shop_1") == 0

    shop_service.save_shop({
        "id": "shop_custom",
        "name": "Custom Shop",
        "code": "CUST",
        "brand_display": "CUSTOM",
        "fee_rate": 0.20,
        "profit_margin": 0.10,
        "min_profit": 50.0,
    })
    # Cost 1000 -> target net max(1100, 1050) = 1100 -> 1100 / 0.80 = 1375
    assert shop_service.calculate_shop_price(1000, "shop_custom") == 1375
    # Cost 100 -> target net max(110, 150) = 150 -> 150 / 0.80 = 188
    assert shop_service.calculate_shop_price(100, "shop_custom") == 188


def test_refresh_cart_seo_titles_preserves_manual_edits(client, auth_headers):
    sku_custom = "DC-DSM21-100"
    sku_auto = "M011-M0910B"
    title_service.save_custom_shopee_title(sku_custom, "ชื่อ SEO ที่ผู้ใช้ตั้งเอง ห้ามทับเด็ดขาด", shop_id="shop_1")
    storage_service.save_json_store(
        "cart.json",
        {
            "shop_1": [
                {
                    "sku": sku_custom,
                    "name": "DONG CHENG DSM21-100 เครื่องเจียร 4 นิ้ว",
                    "shopee_title": "ชื่อ SEO ที่ผู้ใช้ตั้งเอง ห้ามทับเด็ดขาด",
                    "has_custom_seo_title": True,
                    "brand": "DONG CHENG",
                },
                {
                    "sku": sku_auto,
                    "name": "MAKITA M0910B เครื่องเจียร 4 นิ้ว",
                    "shopee_title": "MAKITA M0910B เครื่องเจียร 4 นิ้ว",
                    "has_custom_seo_title": False,
                    "brand": "MAKITA",
                },
            ]
        },
    )

    fake_details = {
        sku_custom: {"code": sku_custom, "name": "DSM21-100 เครื่องเจียร 4 นิ้ว", "manufacturer": "DONG CHENG"},
        sku_auto: {"code": sku_auto, "name": "M0910B เครื่องเจียร 4 นิ้ว 540W", "manufacturer": "MAKITA"},
    }

    with patch.object(ktw_service, "get_product_detail", side_effect=lambda s: fake_details.get(s)):
        # Default force=False must preserve user's custom title
        res = client.post("/api/cart/refresh-seo-titles", json={"shop_id": "shop_1"}, headers=auth_headers)
        assert res.status_code == 200
        data = res.json()
        assert data["success"] is True
        assert data["preserved_custom"] >= 1
        assert data["titles"][sku_custom] == "ชื่อ SEO ที่ผู้ใช้ตั้งเอง ห้ามทับเด็ดขาด"
        assert sku_auto in data["titles"]
        assert "(มากีต้า)" in data["titles"][sku_auto]

        cart_after = storage_service.load_json_store("cart.json", {})["shop_1"]
        by_sku = {i["sku"]: i for i in cart_after}
        assert by_sku[sku_custom]["shopee_title"] == "ชื่อ SEO ที่ผู้ใช้ตั้งเอง ห้ามทับเด็ดขาด"
        assert "(มากีต้า)" in by_sku[sku_auto]["shopee_title"]


def test_search_endpoint_scopes_listed_status_by_shop_id(client, auth_headers):
    sku = "M011-M0910B"
    listed_service.save_listed_product(
        sku=sku,
        shopee_url="https://shopee.co.th/product/1/999",
        name="MAKITA M0910B",
        brand="MAKITA",
        cost_price=700,
        price=1250,
        shop_id="shop_1",
    )
    mock_search = {
        "total": 1,
        "page": 0,
        "products": [
            {
                "sku": sku,
                "name": "M0910B เครื่องเจียร 4 นิ้ว",
                "brand": "MAKITA",
                "price": 700,
                "stock": 10,
                "image": "https://shop.ktw.co.th/img.jpg",
            }
        ],
    }
    with patch.object(app_main, "search_products", return_value=mock_search):
        r1 = client.get("/api/search?q=M0910B&shop_id=shop_1", headers=auth_headers)
        assert r1.status_code == 200
        assert r1.json()["products"][0]["is_listed"] is True

        r2 = client.get("/api/search?q=M0910B&shop_id=shop_2", headers=auth_headers)
        assert r2.status_code == 200
        assert r2.json()["products"][0]["is_listed"] is False


# ===========================================================================
# 2. SEO, MODEL EXTRACTION, CATEGORY DETECTION & COVER SPEC DEFAULTS
# ===========================================================================

def test_extract_model_label_real_skus():
    # Note: signature is extract_model_label(name, sku, detail=None) -> (model_str, sub_str)
    assert image_service.extract_model_label("DONG CHENG DSM21-100 เครื่องเจียร 4 นิ้ว", "DC-DSM21-100")[0] == "DSM21-100"
    assert image_service.extract_model_label("POLO PRH-268001 สว่านโรตารี่", "P651-PRH-268001")[0] == "PRH-268001"
    # Must NOT hallucinate fake hyphen into PAG1001B -> PAG1-001B
    assert image_service.extract_model_label("POLO เครื่องเจียร PAG1001B", "P111-PAG1001B")[0] == "PAG1001B"
    assert image_service.extract_model_label("MAKITA M0910B เครื่องเจียร 4 นิ้ว", "M011-M0910B")[0] == "M0910B"
    # Preserve '+' suffix and strip KT-J019- prefix
    assert image_service.extract_model_label("JASIC เครื่องเชื่อม ARC200D+", "KT-J019-ARC200D+")[0] == "ARC200D+"
    # Short code prefix A1-100 preserved
    assert image_service.extract_model_label("A1-100 ปืนเป่าลม", "A1-100")[0] == "A1-100"
    # Must NOT turn "4 ตัว" into "กำลังไฟ 4 ต"
    lbl, sub = image_service.extract_model_label("FORCE ชุดคีมแหวน 4 ตัว", "F011-4041")
    assert "กำลังไฟ 4 ต" not in f"{lbl} {sub}"


def test_build_shopee_seo_title_real_brands_and_guards():
    # 1. DONG CHENG / DONGCHENG -> (ดองเช็ง), no brand duplication
    t_dc = seo_service.build_shopee_seo_title("DONG CHENG", "DONGCHENG DSM21-100 เครื่องเจียร 4 นิ้ว 720W", "DC-DSM21-100")
    assert "(ดองเช็ง)" in t_dc
    assert "DONGCHENG" not in t_dc.replace("DONG CHENG", "")
    assert "DSM21-100" in t_dc
    assert len(t_dc) <= 120

    # 2. POLO TIGER pressure washer MUST NOT trigger welding ("tig" in "tiger")
    t_polo = seo_service.build_shopee_seo_title("POLO", "TIGER เครื่องฉีดน้ำแรงดันสูง 120 บาร์", "P171-TIGER")
    assert "(โปโล)" in t_polo
    for forbidden in ("ตู้เชื่อม", "MMA", "IGBT", "เครื่องเชื่อม"):
        assert forbidden not in t_polo, f"Unexpected welding keyword '{forbidden}' in POLO TIGER title: {t_polo}"
    assert len(t_polo) <= 120

    # 3. JASIC ARC200D+ with description specs and warranty (no duplicate ประกันศูนย์)
    t_jasic = seo_service.build_shopee_seo_title(
        "JASIC",
        "ARC200D+ เครื่องเชื่อมไฟฟ้า 2 ระบบ",
        "KT-J019-ARC200D+",
        warranty="ประกันศูนย์ 2 ปี",
        description="กระแสเชื่อม 20-200 แอมป์ รองรับ Lift TIG อินเวอร์เตอร์ IGBT",
    )
    assert "(เจสิค)" in t_jasic
    assert "ARC200D+" in t_jasic
    assert "20-200 แอมป์" in t_jasic
    assert "Lift TIG" in t_jasic
    assert "ประกันศูนย์ ประกันศูนย์" not in t_jasic
    assert "ประกันศูนย์ 2 ปี" in t_jasic
    assert len(t_jasic) <= 120

    # 4. MAKITA, 3M, BOSCH — STRICT KTW-ONLY WARRANTY RULE!
    # With explicit KTW warranty "1 ปี" -> includes "ประกันศูนย์ 1 ปี"
    t_makita_war = seo_service.build_shopee_seo_title("MAKITA", "M0910B เครื่องเจียร 4 นิ้ว 540W", "M011-M0910B", warranty="1 ปี")
    assert "(มากีต้า)" in t_makita_war and "M0910B" in t_makita_war and "ประกันศูนย์ 1 ปี" in t_makita_war

    # Without KTW warranty (or "-") -> MUST NEVER fabricate "ประกัน" anywhere, uses "ของแท้ 100%"!
    t_makita_nowar = seo_service.build_shopee_seo_title("MAKITA", "M0910B เครื่องเจียร 4 นิ้ว 540W", "M011-M0910B", warranty="-")
    assert "ประกัน" not in t_makita_nowar and "ของแท้ 100%" in t_makita_nowar

    # POLO SARC200 with KTW top-level warrenty='2 ปี' & HTML <br> in amp range
    t_sarc = seo_service.build_recommended_seo_title_from_detail(
        "P191-SARC200",
        detail={
            "code": "P191-SARC200",
            "name": "SARC200 เครื่องเชื่อม(IGBT)",
            "manufacturer": "POLO(WELDING)",
            "warrenty": "2 ปี",
            "description": "เครื่องเชื่อมอินเวิร์ทเตอร์ POLO รุ่น SARC200 กระแสไฟเชื่อม 10 - 160</br> แอมป์</br>",
        },
    )
    assert "ประกันศูนย์ 2 ปี" in t_sarc
    assert "ประกันศูนย์ 1 ปี" not in t_sarc
    assert "10-160 แอมป์" in t_sarc

    # POLO anchor bolts with KTW warrenty='-' MUST NEVER include 'ประกัน'
    t_anchor = seo_service.build_recommended_seo_title_from_detail(
        "P541-0020",
        detail={
            "code": "P541-0020",
            "name": 'PL3/8*75 พุกเหล็ก 3/8" (70 PCS/BOX)',
            "manufacturer": "POLO(FASTENER)",
            "warrenty": "-",
            "description": "พุกเหล็ก POLO รุ่น PL3/8*75 ขนาด 3/8 นิ้ว (70 ชิ้น/กล่อง)",
        },
    )
    assert "ประกัน" not in t_anchor
    assert "ของแท้ 100%" in t_anchor
    assert image_service.clean_warranty("-") == ""
    assert image_service.clean_warranty("") == ""
    assert image_service.clean_warranty("2 ปี") == "ประกันศูนย์ 2 ปี"

    t_3m = seo_service.build_shopee_seo_title("3M", "Temflex 150 เทปพันสายไฟ สีดำ", "3M-T150")
    assert ("(3 เอ็ม)" in t_3m or "(3เอ็ม)" in t_3m) and "ของแท้ 100%" in t_3m and "ประกัน" not in t_3m

    t_bosch = seo_service.build_shopee_seo_title("BOSCH", "GSB 13 RE สว่านกระแทกไฟฟ้า 600W", "B011-GSB13RE")
    assert "(บ๊อช)" in t_bosch and "ประกัน" not in t_bosch and len(t_bosch) <= 120

    # 5. Accessory guard: drill bit must NOT add "สว่านไฟฟ้า"
    t_bit = seo_service.build_shopee_seo_title("NACHI", "ดอกสว่านเจาะเหล็ก 5 มม.", "N011-5MM")
    assert "สว่านไฟฟ้า" not in t_bit


def test_detect_shopee_category_no_false_positives():
    # Ground clamp ("คีมจับสายดิน") MUST NOT be classified as Fertilizer (101179)
    assert str(seo_service.detect_shopee_category("คีมจับสายดิน 300A")) != "101179"
    # Grinder without ์ ("เครื่องเจียร 4 นิ้ว") MUST map to angle grinder (101808)
    assert str(seo_service.detect_shopee_category("DONG CHENG เครื่องเจียร 4 นิ้ว DSM21-100")) == "101808"
    # Red grease ("จารบีสีแดง") MUST NOT be classified as Paint (101190)
    assert str(seo_service.detect_shopee_category("TRANE จารบีสีแดง ทนความร้อน")) != "101190"


def test_clean_brand_name_precedence_and_no_genuine_fallback():
    # KT-J / J0 -> JASIC BEFORE K -> KARCHER
    assert ktw_service.clean_brand_name("", "KT-J019-ARC200D+") == "JASIC"
    assert ktw_service.clean_brand_name("", "DC-DSM21-100") == "DONG CHENG"
    # Unknown brand returns "" (NOT "GENUINE")
    assert ktw_service.clean_brand_name("", "X999-UNKNOWN") == ""


def test_cover_defaults_weight_pill_and_no_hallucinations():
    # 1. Weight in grams must NOT become kg, and unknown brand must NOT become MAKITA
    detail_grams = {
        "code": "X999-400G",
        "name": "คีมตัดสายไฟ 8 นิ้ว",
        "manufacturer": "",
        "description": "น้ำหนัก 400 กรัม รับน้ำหนักได้ 150 กก. ใช้งานทนทาน",
    }
    defaults = image_service.get_auto_cover_defaults("X999-400G", detail_grams, shop_name="MEGATOOL")
    assert defaults.get("brand", "") != "MAKITA"
    pills_joined = " ".join(defaults.get("hero_pills", []))
    assert "400 กก." not in pills_joined
    assert "150 กก." not in pills_joined

    # 2. Regular metal drill bit must NOT be titled "ดอกสว่านเจดีย์"
    detail_bit = {
        "code": "N011-0500",
        "name": "ดอกสว่านเจาะเหล็ก 5 มม.",
        "manufacturer": "NACHI",
        "description": "ดอกสว่านเจาะเหล็กไฮสปีด HSS",
    }
    defaults_bit = image_service.get_auto_cover_defaults("N011-0500", detail_bit, shop_name="MEGATOOL")
    assert "เจดีย์" not in defaults_bit.get("category_title", "")


def test_generate_comparison_card_long_spec_no_infinite_loop_and_2400px(tmp_path):
    out_path = str(tmp_path / "comparison_test.jpg")
    sample_img = _make_sample_pil_image((600, 600))
    items = [
        {
            "sku": "SKU-A1",
            "name": "รุ่น A1",
            "price": 1290,
            "image": "https://shop.ktw.co.th/a1.jpg",
            "specs": {"กำลังไฟ": "ข้อมูลสเปกยาวมากเป็นพิเศษไม่มีช่องว่าง_" + ("X" * 180)},
        },
        {
            "sku": "SKU-A2",
            "name": "รุ่น A2",
            "price": 1590,
            "image": "https://shop.ktw.co.th/a2.jpg",
            "specs": {"กำลังไฟ": "1500W / 220V"},
        },
    ]
    with patch.object(image_service, "fetch_image_safe", return_value=sample_img):
        res_path = image_service.generate_comparison_card(items, out_path, parent_title="ตารางเปรียบเทียบ", shop_name="MEGATOOL")
    assert res_path and os.path.exists(res_path)
    with Image.open(res_path) as im:
        assert im.size == (2400, 2400), f"Expected 2400x2400 Ultra-HD, got {im.size}"


# ===========================================================================
# 3. RENDER 512MB RAM / EPHEMERAL DISK SELF-HEAL & 2400x2400 ULTRA-HD CDN
# ===========================================================================

def test_process_single_image_empty_disk_self_heals_and_never_leaks_onrender(tmp_path, monkeypatch):
    # Point relative covers dir checks into tmp_path via chdir while preserving template/asset lookups?
    # Better: create a unique SKU so we clean up any file written to app/static/covers/ in finally.
    sku = "TEST-HEAL-9001"
    raw_ktw_url = "https://shop.ktw.co.th/medias/test-heal-9001.jpg"
    missing_local_cover = "/static/covers/TEST-HEAL-9001_auto_spec_deadbeef.jpg"
    sample_img = _make_sample_pil_image((900, 900))
    uploaded_sizes = []

    def fake_upload_to_cdn(local_path, **kwargs):
        with Image.open(local_path) as im:
            uploaded_sizes.append(im.size)
        return "https://iili.io/testHealed2400.jpg"

    detail = {
        "code": sku,
        "name": "DSM21-100 เครื่องเจียร 4 นิ้ว 720W",
        "manufacturer": "DONG CHENG",
        "description": "กำลังไฟ 720 วัตต์ ความเร็วรอบ 11800 รอบ/นาที",
    }

    # Ensure cover file does NOT exist on disk (simulates Render restart!)
    disk_cover = os.path.join("app/static/covers", "TEST-HEAL-9001_auto_spec_deadbeef.jpg")
    if os.path.exists(disk_cover):
        os.remove(disk_cover)

    try:
        with patch.object(image_service, "fetch_image_safe", side_effect=lambda *a, **kw: _make_sample_pil_image((900, 900))), \
             patch.object(ktw_service, "get_product_detail", return_value=detail), \
             patch.object(shopee_service, "get_product_detail", return_value=detail), \
             patch.object(shopee_service, "extract_product_images", return_value=[raw_ktw_url]), \
             patch.object(shopee_service, "upload_to_cdn", side_effect=fake_upload_to_cdn):
            idx_res, url = shopee_service._process_single_image(
                raw_img_url=missing_local_cover,
                img_idx=0,
                sku=sku,
                brand="DONG CHENG",
                badge_text="มีสต็อกพร้อมส่งทันที",
                shop_name="MEGATOOL",
                use_template=True,
                template_type="auto_spec",
                item_info={"sku": sku, "all_images": [raw_ktw_url]},
            )

        assert idx_res == 0
        assert url == "https://iili.io/testHealed2400.jpg"
        assert "onrender.com" not in url
        assert uploaded_sizes and uploaded_sizes[0] == (2400, 2400)

        # Now simulate TOTAL CDN failure -> must fall back to raw KTW HTTPS URL, NEVER onrender.com!
        with patch.object(image_service, "fetch_image_safe", side_effect=lambda *a, **kw: _make_sample_pil_image((900, 900))), \
             patch.object(ktw_service, "get_product_detail", return_value=detail), \
             patch.object(shopee_service, "get_product_detail", return_value=detail), \
             patch.object(shopee_service, "extract_product_images", return_value=[raw_ktw_url]), \
             patch.object(shopee_service, "upload_to_cdn", return_value=None):
            _, fallback_url = shopee_service._process_single_image(
                raw_img_url=missing_local_cover,
                img_idx=0,
                sku=sku,
                brand="DONG CHENG",
                badge_text="มีสต็อกพร้อมส่งทันที",
                shop_name="MEGATOOL",
                use_template=True,
                template_type="auto_spec",
                item_info={"sku": sku, "all_images": [raw_ktw_url]},
            )
        assert fallback_url == raw_ktw_url
        assert "onrender.com" not in (fallback_url or "")
        assert not (fallback_url or "").startswith("/static/")
    finally:
        # Clean up any temporary test cover files created in app/static/covers
        for f in Path("app/static/covers").glob("TEST-HEAL-9001*"):
            f.unlink(missing_ok=True)
        for f in Path("app/static/covers").glob("*TEST-HEAL-9001*"):
            f.unlink(missing_ok=True)


def test_prepare_shopee_jpeg_bytes_keeps_2400x2400_under_2mb(tmp_path):
    # Create a high-frequency noisy 2400x2400 image that would exceed 2MB at quality=95
    noisy_bytes = os.urandom(2400 * 2400 * 3)
    img = Image.frombytes("RGB", (2400, 2400), noisy_bytes)
    src_path = str(tmp_path / "noisy_2400.jpg")
    img.save(src_path, "JPEG", quality=98)

    out_bytes = image_service._prepare_shopee_jpeg_bytes(src_path, max_bytes=1_900_000)
    assert len(out_bytes) <= 1_900_000
    with Image.open(io.BytesIO(out_bytes)) as decoded:
        assert decoded.size == (2400, 2400), "Resolution MUST remain 2400x2400 Ultra-HD!"


def test_storage_service_refuses_db_overwrite_when_hydration_failed(monkeypatch):
    monkeypatch.setattr(storage_service, "_get_db_url", lambda: "postgresql://fake-host/db")
    monkeypatch.setattr(storage_service, "_DB_HYDRATION_OK", False)

    connect_called = []
    monkeypatch.setattr(storage_service, "_connect", lambda: connect_called.append(True))

    # Must still write to local disk without touching Neon PostgreSQL
    storage_service.save_json_store("cart.json", {"shop_1": []})
    assert connect_called == [], "Must NEVER overwrite Neon when startup hydration failed!"


def test_cdn_cache_invalidation_removes_entries(isolated_storage):
    image_service._save_cdn_cache_threadsafe("SKU1_cover_abc.jpg", "https://iili.io/abc.jpg")
    image_service._save_cdn_cache_threadsafe("SKU2_cover_xyz.jpg", "https://iili.io/xyz.jpg")
    image_service.flush_cdn_cache_to_db()

    removed = image_service.invalidate_cdn_cache(filenames=["SKU1_cover_abc.jpg"])
    assert removed >= 1
    assert "SKU1_cover_abc.jpg" not in image_service._MEM_CACHE
    assert "SKU2_cover_xyz.jpg" in image_service._MEM_CACHE


# ===========================================================================
# 4. SHOPEE MASS UPLOAD EXCEL OOXML INTEGRITY & IMPORT
# ===========================================================================

def test_export_shopee_batch_end_to_end_ooxml_validation(tmp_path):
    sample_img = _make_sample_pil_image((800, 800))

    fake_details = {
        "TEST-SINGLE-1": {
            "code": "TEST-SINGLE-1",
            "name": "DSM21-100 เครื่องเจียร 4 นิ้ว 720W",
            "manufacturer": "DONG CHENG",
            "price": {"value": 800},
            "stock": {"stockLevel": 15},
            "weight": 2.1,
            "description": "<p>กำลังไฟ 720W\x0b ความเร็วรอบ 11800 rpm\x00</p>",
        },
        "TEST-VAR-1": {
            "code": "TEST-VAR-1",
            "name": "POLO TIGER เครื่องฉีดน้ำ 120 บาร์",
            "manufacturer": "POLO",
            "price": {"value": 2500},
            "stock": {"stockLevel": 8},
            "weight": 12.0,
            "description": "แรงดัน 120 บาร์ 1600 วัตต์",
        },
        "TEST-VAR-2": {
            "code": "TEST-VAR-2",
            "name": "POLO SUPER เครื่องฉีดน้ำ 160 บาร์",
            "manufacturer": "POLO",
            "price": {"value": 5200},
            "stock": {"stockLevel": 4},
            "conversionUnits": [{"conversionGross": 25.0, "conversionLength": 500, "conversionWidth": 400, "conversionHeight": 450}],
            "description": "แรงดัน 160 บาร์ 2200 วัตต์ น้ำหนัก 25 กก.",
        },
        "TEST-ZERO-COST": {
            "code": "TEST-ZERO-COST",
            "name": "สินค้าทดสอบไม่มีต้นทุน",
            "manufacturer": "MAKITA",
            "price": {"value": 0},
            "stock": {"stockLevel": 5},
            "weight": 1.0,
            "description": "ไม่มีราคาทุน",
        },
    }

    fake_images = {
        "TEST-SINGLE-1": ["https://shop.ktw.co.th/s1_1.jpg", "https://shop.ktw.co.th/s1_2.jpg"],
        "TEST-VAR-1": ["https://shop.ktw.co.th/v1_1.jpg"],
        "TEST-VAR-2": ["https://shop.ktw.co.th/v2_1.jpg"],
        "TEST-ZERO-COST": ["https://shop.ktw.co.th/z1.jpg"],
    }

    product_items = [
        {
            "sku": "TEST-SINGLE-1",
            "price": 1290,
            "use_template": True,
            "template_type": "auto_spec",
            "selected_images": fake_images["TEST-SINGLE-1"],
        },
        {
            "sku": "TEST-VAR-1",
            "price": 3890,
            "variation_name": "รุ่นมาตรฐาน",  # Intentional duplicate option name!
            "shopee_url": "https://shopee.co.th/product/123/456/",
            "use_template": True,
            "template_type": "auto_spec",
            "selected_images": fake_images["TEST-VAR-1"],
        },
        {
            "sku": "TEST-VAR-2",
            "price": 7890,
            "variation_name": "รุ่นมาตรฐาน",  # Intentional duplicate option name!
            "shopee_url": "https://shopee.co.th/product/123/456",  # Trailing slash diff must still group!
            "use_template": True,
            "template_type": "auto_spec",
            "selected_images": fake_images["TEST-VAR-2"],
        },
        {
            "sku": "TEST-ZERO-COST",
            # No price and cost=0 -> MUST be skipped with warning, NOT exported at ฿42
            "use_template": False,
            "selected_images": fake_images["TEST-ZERO-COST"],
        },
    ]

    meta_out = {}
    out_fname = "Test_Shopee_Regression_Output.xlsx"
    out_disk_path = None
    try:
        with patch.object(image_service, "fetch_image_safe", side_effect=lambda *a, **kw: _make_sample_pil_image((800, 800))), \
             patch.object(ktw_service, "get_product_detail", side_effect=lambda s: fake_details.get(s)), \
             patch.object(shopee_service, "get_product_detail", side_effect=lambda s: fake_details.get(s)), \
             patch.object(shopee_service, "extract_product_images", side_effect=lambda d: fake_images.get(d.get("code"), [])), \
             patch.object(shopee_service, "upload_to_cdn", side_effect=lambda p, **kw: f"https://iili.io/{Path(p).stem[:16]}.jpg"):
            web_path = shopee_service.export_shopee_batch(
                product_items=product_items,
                output_filename=out_fname,
                shop_name="MEGATOOL",
                export_mode="smart_mixed",
                include_comparison=False,
                shop_id="shop_1",
                meta_out=meta_out,
            )

        assert web_path == f"/static/{out_fname}"
        out_disk_path = os.path.join("app", web_path.lstrip("/"))
        assert os.path.exists(out_disk_path)
        assert any("TEST-ZERO-COST" in w for w in meta_out.get("warnings", []))

        # 1. Raw XML OOXML integrity check (NO ns0:, valid XML, Row 2 hash preserved)
        with zipfile.ZipFile(out_disk_path, "r") as zf:
            sheet2_xml = zf.read("xl/worksheets/sheet2.xml").decode("utf-8")
            ss_xml = zf.read("xl/sharedStrings.xml").decode("utf-8")

        assert "ns0:" not in sheet2_xml, "Found invalid ns0: prefix in sheet2.xml!"
        assert "ns0:" not in ss_xml, "Found invalid ns0: prefix in sharedStrings.xml!"
        assert "onrender.com" not in sheet2_xml.lower()
        assert "onrender.com" not in ss_xml.lower()
        # Must parse cleanly as strict XML 1.0 (control chars \x0b, \x00 stripped!)
        ET.fromstring(sheet2_xml.encode("utf-8"))
        ET.fromstring(ss_xml.encode("utf-8"))

        # 2. Parse OOXML directly (same way Shopee parses Mass Upload — openpyxl fails on Shopee's own template!)
        NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}

        def _parse_ooxml_cells(xlsx_path):
            with zipfile.ZipFile(xlsx_path, "r") as zf:
                ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                shared = []
                for si in ss_root.findall("s:si", NS):
                    shared.append("".join(t.text or "" for t in si.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")))
                sh_root = ET.fromstring(zf.read("xl/worksheets/sheet2.xml"))
                cells = {}
                for row_el in sh_root.findall(".//s:sheetData/s:row", NS):
                    r_num = int(row_el.attrib.get("r", "0"))
                    row_map = {}
                    for c_el in row_el.findall("s:c", NS):
                        ref = c_el.attrib.get("r", "")
                        col = re.sub(r"\d+", "", ref)
                        t_attr = c_el.attrib.get("t", "")
                        v_el = c_el.find("s:v", NS)
                        is_el = c_el.find("s:is", NS)
                        if t_attr == "s" and v_el is not None and v_el.text is not None:
                            idx = int(v_el.text)
                            val = shared[idx] if 0 <= idx < len(shared) else ""
                        elif t_attr == "inlineStr" and is_el is not None:
                            val = "".join(t.text or "" for t in is_el.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t"))
                        elif v_el is not None:
                            val = v_el.text
                        else:
                            val = ""
                        row_map[col] = val
                    cells[r_num] = row_map
                return cells

        orig_cells = _parse_ooxml_cells(shopee_service.TEMPLATE_PATH)
        out_cells = _parse_ooxml_cells(out_disk_path)

        # Verify Row 2 Shopee template hash matches original template byte-for-byte
        assert out_cells.get(2, {}).get("A") == orig_cells.get(2, {}).get("A"), "Row 2 Shopee template hash corrupted!"
        # Verify Rows 1-6 header metadata preserved
        for meta_r in range(1, 7):
            assert meta_r in out_cells

        # Resolve dynamic shipping channel columns from Row 1 of sheet2
        row1 = out_cells.get(1, {})
        col_std_7000 = next((c for c, v in row1.items() if str(v).startswith("channel_id.7000")), None)
        col_bulky_7001 = next((c for c, v in row1.items() if str(v).startswith("channel_id.7001")), None)
        assert col_std_7000 and col_bulky_7001

        # Collect exported rows starting at Row 7
        data_rows = [r for r in sorted(out_cells.keys()) if r >= 7 and (out_cells[r].get("B") or out_cells[r].get("R") or out_cells[r].get("I"))]
        # 1 single + 2 variations = 3 rows (TEST-ZERO-COST skipped!)
        assert len(data_rows) == 3

        var_option_names = []
        bulky_checked = False
        normal_checked = False
        for r in data_rows:
            rmap = out_cells[r]
            title = str(rmap.get("B") or "")
            desc = str(rmap.get("C") or "")
            price = float(rmap.get("P") or 0)
            stock = int(float(rmap.get("Q") or 0))
            weight = float(rmap.get("AE") or 0)
            sku_val = str(rmap.get("R") or rmap.get("I") or "")

            assert 0 < len(title) <= 120
            assert len(desc) <= 3000
            assert "\x0b" not in desc and "\x00" not in desc
            assert price > 0 and price != 42
            assert stock >= 0
            assert weight > 0

            # Check ALL image columns (M, V-AD)
            for col in ["M", "V", "W", "X", "Y", "Z", "AA", "AB", "AC", "AD"]:
                val = str(rmap.get(col) or "").strip()
                if val:
                    assert val.startswith("https://"), f"Non-HTTPS image in {col}{r}: {val}"
                    assert "onrender.com" not in val.lower()

            if sku_val in ("TEST-VAR-1", "TEST-VAR-2"):
                opt = str(rmap.get("L") or "").strip()
                assert opt != ""
                var_option_names.append(opt)
                # Mixed-weight variation group (<=20kg + >20kg) MUST enable BOTH Standard (7000) and Bulky (7001)
                # on ALL variation rows so Shopee never rejects with code 333500007 ("models with no valid channels")!
                assert rmap.get(col_std_7000) == "เปิด"
                assert rmap.get(col_bulky_7001) == "เปิด"
                bulky_checked = True
            if sku_val == "TEST-SINGLE-1":
                assert rmap.get(col_std_7000) == "เปิด"
                assert rmap.get(col_bulky_7001) == "ปิด"
                normal_checked = True

        # Duplicate variation option names MUST have been deduplicated!
        assert len(var_option_names) == 2
        assert len(set(var_option_names)) == 2, f"Duplicate option names not deduplicated: {var_option_names}"
        assert bulky_checked and normal_checked
    finally:
        if out_disk_path and os.path.exists(out_disk_path):
            os.remove(out_disk_path)
        for prefix in ("TEST-SINGLE-1", "TEST-VAR-1", "TEST-VAR-2", "TEST-ZERO-COST"):
            for f in Path("app/static/covers").glob(f"*{prefix}*"):
                f.unlink(missing_ok=True)


def test_import_shopee_titles_from_excel_skips_rows_1_to_6_and_reads_all_sheets():
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "คำแนะนำ"
    ws1["A1"] = "Instructions sheet"

    ws2 = wb.create_sheet(title="รูปแบบ")
    # Rows 1-6: Shopee template header/instructions that MUST be skipped
    ws2["A1"] = "ps_product_id"
    ws2["B1"] = "ps_product_name"
    ws2["C1"] = "ps_sku_short"
    ws2["B2"] = "basic_info_template_hash"
    ws2["C2"] = "TEST-META"
    ws2["B3"] = "ชื่อสินค้า"
    ws2["C3"] = "SKU"
    ws2["B4"] = "บังคับ"
    ws2["C4"] = "ไม่บังคับ"
    # Row 7: Real product data
    ws2["B7"] = "MAKITA เครื่องเจียร 4 นิ้ว M0910B (มากีต้า) ประกันศูนย์ 1 ปี"
    ws2["C7"] = "M011-M0910B"

    buf = io.BytesIO()
    wb.save(buf)
    wb.close()

    res = title_service.import_shopee_titles_from_excel(buf.getvalue(), shop_id="shop_1")
    assert res["success"] is True
    assert res["updated_count"] == 1
    assert title_service.get_custom_shopee_title("M011-M0910B", shop_id="shop_1") == "MAKITA เครื่องเจียร 4 นิ้ว M0910B (มากีต้า) ประกันศูนย์ 1 ปี"
    assert title_service.get_custom_shopee_title("TEST-META", shop_id="shop_1") is None
    assert title_service.get_custom_shopee_title("SKU", shop_id="shop_1") is None


# ===========================================================================
# 5. SECURITY, AUTH ENFORCEMENT, PATH TRAVERSAL & SSRF GUARDS
# ===========================================================================

def test_unauthenticated_endpoints_strip_costs_and_block_mutations(client):
    # Mutating & sensitive endpoints MUST return 401 without token
    assert client.get("/api/listed").status_code == 401
    assert client.post("/api/cart", json={"shop_id": "shop_1", "items": []}).status_code == 401
    assert client.request("DELETE", "/api/saved-covers", json={"sku": "X", "url": "/static/covers/a.jpg"}).status_code == 401
    assert client.post("/api/export", json={"items": []}).status_code == 401

    # Public search without auth MUST strip sensitive cost/price fields
    mock_search = {
        "total": 1,
        "page": 0,
        "products": [
            {"sku": "M011-M0910B", "name": "M0910B", "price": 750, "cost_price": 750, "was_price": 1200}
        ],
    }
    with patch.object(app_main, "search_products", return_value=mock_search):
        res = client.get("/api/search?q=M0910B")
        assert res.status_code == 200
        prod = res.json()["products"][0]
        assert prod.get("price") is None
        assert prod.get("cost_price") is None
        assert prod.get("was_price") is None


def test_path_traversal_blocked_on_all_file_endpoints(client, auth_headers):
    # 1. DELETE /api/saved-covers traversal must be rejected
    r_del = client.request(
        "DELETE",
        "/api/saved-covers",
        json={"sku": "M011-M0910B", "url": "/static/covers/../../app/main.py"},
        headers=auth_headers,
    )
    assert r_del.status_code == 400
    assert os.path.exists("app/main.py")

    # 2. Download export traversal must be rejected
    r_dl = client.get("/api/download-export/..%2Fapp%2Fmain.py", headers=auth_headers)
    assert r_dl.status_code in (400, 404)

    # 3. Serve cover traversal must be rejected
    r_cov = client.get("/static/covers/..%2F..%2Fapp%2Fmain.py")
    assert r_cov.status_code in (400, 404)


def test_delete_custom_product_image_rejects_empty_filename():
    # Seed two real collage entries for a SKU
    storage_service.save_json_store(
        "product_collages.json",
        {"SKU-SAFE": ["https://iili.io/keep1.jpg", "https://iili.io/keep2.jpg"]},
    )
    # Trailing slash URL has empty basename -> MUST return False and delete NOTHING!
    assert image_service.delete_custom_product_image("SKU-SAFE", "https://example.com/") is False
    assert image_service.delete_custom_product_image("SKU-SAFE", "") is False

    remaining = image_service.get_custom_product_images("SKU-SAFE")
    assert len(remaining) == 2

    # Exact filename match deletes ONLY the targeted image
    assert image_service.delete_custom_product_image("SKU-SAFE", "https://iili.io/keep1.jpg") is True
    remaining_after = image_service.get_custom_product_images("SKU-SAFE")
    assert remaining_after == ["https://iili.io/keep2.jpg"]


def test_fetch_image_safe_blocks_ssrf_and_arbitrary_local_paths():
    with pytest.raises(ValueError):
        image_service.fetch_image_safe("http://169.254.169.254/latest/meta-data/")
    with pytest.raises(ValueError):
        image_service.fetch_image_safe("http://127.0.0.1:8000/api/listed")
    with pytest.raises(ValueError):
        image_service.fetch_image_safe("app/data/listed_products.json")
    with pytest.raises(ValueError):
        image_service.fetch_image_safe("file:///etc/passwd")


# ===========================================================================
# 6. EXACT-MIRROR MULTI-SHOP CLONE & PER-SHOP SAVED COVERS ISOLATION
# ===========================================================================

def test_exact_template_clone_preserves_price_title_groups_and_isolates_source_shop(client, auth_headers):
    fake_details = {
        "DC-DSM21-100": {
            "code": "DC-DSM21-100",
            "name": "DSM21-100 เครื่องเจียร 4 นิ้ว 720W",
            "manufacturer": "DONG CHENG",
            "price": {"value": 800},
            "stock": {"stockLevel": 50},
        },
        "P171-TIGER": {
            "code": "P171-TIGER",
            "name": "POLO TIGER เครื่องฉีดน้ำ 120 บาร์",
            "manufacturer": "POLO",
            "price": {"value": 2500},
            "stock": {"stockLevel": 12},
        },
        "P171-SUPER": {
            "code": "P171-SUPER",
            "name": "POLO SUPER เครื่องฉีดน้ำ 150 บาร์",
            "manufacturer": "POLO",
            "price": {"value": 3600},
            "stock": {"stockLevel": 8},
        },
    }
    fake_imgs = {
        "DC-DSM21-100": ["https://shop.ktw.co.th/dc_1.jpg", "https://shop.ktw.co.th/dc_2.jpg"],
        "P171-TIGER": ["https://shop.ktw.co.th/tiger_1.jpg", "https://shop.ktw.co.th/tiger_2.jpg"],
        "P171-SUPER": ["https://shop.ktw.co.th/super_1.jpg", "https://shop.ktw.co.th/super_2.jpg"],
    }

    with patch.object(ktw_service, "get_product_detail", side_effect=lambda s: fake_details.get(s)), \
         patch.object(ktw_service, "extract_product_images", side_effect=lambda d: fake_imgs.get(d.get("code"), [])), \
         patch.object(ktw_service, "prefetch_product_details", return_value=None), \
         patch.object(app_main, "get_product_detail", side_effect=lambda s: fake_details.get(s)), \
         patch.object(app_main, "extract_product_images", side_effect=lambda d: fake_imgs.get(d.get("code"), [])):
        # Seed Shop 1 (MEGATOOL) with 1 single + 2 grouped variations
        listed_service.save_listed_product(
            sku="DC-DSM21-100",
            shopee_url="https://shopee.co.th/product/1/100",
            name="DONG CHENG เครื่องเจียร 4 นิ้ว DSM21-100 ชื่อแต่งเองร้านหลัก",
            brand="DONG CHENG",
            price=1490,
            cost_price=800,
            image_url="https://shop.ktw.co.th/dc_1.jpg",
            shop_id="shop_1",
        )
        listed_service.save_listed_product(
            sku="P171-TIGER",
            shopee_url="https://shopee.co.th/product/1/888",
            name="POLO เครื่องฉีดน้ำแรงดันสูง รวมรุ่น TIGER / SUPER",
            brand="POLO",
            price=3890,
            cost_price=2500,
            variation_name="TIGER 120บาร์",
            image_url="https://shop.ktw.co.th/tiger_1.jpg",
            shop_id="shop_1",
        )
        listed_service.save_listed_product(
            sku="P171-SUPER",
            shopee_url="https://shopee.co.th/product/1/888/",
            name="POLO เครื่องฉีดน้ำแรงดันสูง รวมรุ่น TIGER / SUPER",
            brand="POLO",
            price=5890,
            cost_price=3600,
            variation_name="SUPER 150บาร์",
            image_url="https://shop.ktw.co.th/super_1.jpg",
            shop_id="shop_1",
        )
        storage_service.save_json_store(
            "cover_customizations.json",
            {"DC-DSM21-100": {"custom_model": "DSM21-100", "custom_category": "เครื่องเจียรไฟฟ้า 4 นิ้ว", "custom_spec_cards": [{"icon": "⚡", "label": "กำลังไฟ", "val": "720 วัตต์"}]}},
        )
        storage_service.save_json_store(
            "cart.json",
            {"shop_1": [{"sku": "DC-DSM21-100", "price": 1490, "selected_image": "/static/covers/DC-DSM21-100_megatool_auto_spec_aaa_preview.jpg"}]},
        )

        # Snapshot Shop 1 BEFORE clone
        shop1_listed_before = json.dumps(listed_service.get_all_listed(shop_id="shop_1", refresh_stock=False), sort_keys=True)
        shop1_cart_before = json.dumps(storage_service.load_json_store("cart.json", {})["shop_1"], sort_keys=True)

        # Clone ALL 3 items from MEGATOOL -> BigPower Tools in exact_template_only mode + add_to_cart=True
        res = client.post(
            "/api/shops/clone",
            json={
                "skus": ["DC-DSM21-100", "P171-TIGER", "P171-SUPER"],
                "from_shop_id": "shop_1",
                "to_shop_id": "shop_2",
                "clone_mode": "exact_template_only",
                "price_mode": "match_source",
                "add_to_cart": True,
            },
            headers=auth_headers,
        )
        assert res.status_code == 200
        body = res.json()
        assert body["success"] is True
        assert body["cloned_count"] == 3
        assert body["cart_added"] == 3

        # 1. Verify Shop 2 listed items mirror exact price, title, primary KTW photo #1, and group_id
        s2_listed = listed_service.get_all_listed(shop_id="shop_2", refresh_stock=False)
        assert set(s2_listed.keys()) == {"DC-DSM21-100", "P171-TIGER", "P171-SUPER"}
        assert s2_listed["DC-DSM21-100"]["price"] == 1490.0
        assert s2_listed["DC-DSM21-100"]["shopee_title"] == "DONG CHENG เครื่องเจียร 4 นิ้ว DSM21-100 ชื่อแต่งเองร้านหลัก"
        assert s2_listed["DC-DSM21-100"]["image_url"] == "https://shop.ktw.co.th/dc_1.jpg"
        assert s2_listed["DC-DSM21-100"]["group_id"] == ""

        # Variation siblings share the EXACT SAME group_id in shop_2 even though shopee_url is empty!
        assert s2_listed["P171-TIGER"]["price"] == 3890.0
        assert s2_listed["P171-SUPER"]["price"] == 5890.0
        assert s2_listed["P171-TIGER"]["variation_name"] == "TIGER 120บาร์"
        assert s2_listed["P171-SUPER"]["variation_name"] == "SUPER 150บาร์"
        assert s2_listed["P171-TIGER"]["group_id"] != ""
        assert s2_listed["P171-TIGER"]["group_id"] == s2_listed["P171-SUPER"]["group_id"]

        # 2. Verify Shop 2 cart is pre-populated cleanly for 1-Click BigPower Auto-Spec & Export
        cart_all = storage_service.load_json_store("cart.json", {})
        s2_cart = {it["sku"]: it for it in cart_all.get("shop_2", [])}
        assert len(s2_cart) == 3
        assert s2_cart["DC-DSM21-100"]["price"] == 1490.0
        assert s2_cart["DC-DSM21-100"]["selected_image"] == "https://shop.ktw.co.th/dc_1.jpg"
        assert s2_cart["DC-DSM21-100"]["custom_category"] == "เครื่องเจียรไฟฟ้า 4 นิ้ว"
        assert s2_cart["P171-TIGER"]["group_id"] == s2_cart["P171-SUPER"]["group_id"]

        # 3. IRON RULE: Shop 1 (MEGATOOL) data & cart MUST BE 100% UNTOUCHED!
        shop1_listed_after = json.dumps(listed_service.get_all_listed(shop_id="shop_1", refresh_stock=False), sort_keys=True)
        shop1_cart_after = json.dumps(cart_all["shop_1"], sort_keys=True)
        assert shop1_listed_after == shop1_listed_before
        assert shop1_cart_after == shop1_cart_before


def test_saved_covers_and_clear_covers_strictly_isolated_by_shop(client, auth_headers):
    sku = "DC-DSM21-100"
    # Save cover for shop_1 (MEGATOOL)
    r1 = client.post(
        "/api/saved-covers",
        json={"sku": sku, "url": "/static/covers/DC-DSM21-100_megatool_auto_spec_1111_preview.jpg", "cdn_url": "https://iili.io/mega1111.jpg", "shop_id": "shop_1"},
        headers=auth_headers,
    )
    assert r1.status_code == 200

    # Save cover for shop_2 (BigPower Tools)
    r2 = client.post(
        "/api/saved-covers",
        json={"sku": sku, "url": "/static/covers/DC-DSM21-100_bigpowertool_auto_spec_2222_preview.jpg", "cdn_url": "https://iili.io/bigp2222.jpg", "shop_id": "shop_2"},
        headers=auth_headers,
    )
    assert r2.status_code == 200

    # Verify strict gallery isolation per shop
    g1 = client.get(f"/api/saved-covers/{sku}?shop_id=shop_1", headers=auth_headers).json()
    g2 = client.get(f"/api/saved-covers/{sku}?shop_id=shop_2", headers=auth_headers).json()
    assert len(g1["covers"]) == 1 and "megatool" in g1["covers"][0]["url"]
    assert len(g2["covers"]) == 1 and "bigpowertool" in g2["covers"][0]["url"]

    all1 = client.get("/api/saved-covers?shop_id=shop_1", headers=auth_headers).json()["saved_covers"]
    all2 = client.get("/api/saved-covers?shop_id=shop_2", headers=auth_headers).json()["saved_covers"]
    assert sku in all1 and "megatool" in all1[sku][0]["url"]
    assert sku in all2 and "bigpowertool" in all2[sku][0]["url"]

    # Seed both carts and clear edited covers ONLY in shop_2 -> shop_1 cover MUST remain 100% intact!
    storage_service.save_json_store(
        "cart.json",
        {
            "shop_1": [{"sku": sku, "selected_image": "https://iili.io/mega1111.jpg", "cdn_url": "https://iili.io/mega1111.jpg", "all_images": ["https://shop.ktw.co.th/dc_1.jpg"]}],
            "shop_2": [{"sku": sku, "selected_image": "https://iili.io/bigp2222.jpg", "cdn_url": "https://iili.io/bigp2222.jpg", "all_images": ["https://shop.ktw.co.th/dc_1.jpg"]}],
        },
    )
    r_clr = client.post("/api/cart/clear-edited-covers", json={"shop_id": "shop_2", "skus": [sku]}, headers=auth_headers)
    assert r_clr.status_code == 200
    assert r_clr.json()["cleared_covers"] == 1

    # Shop 2 cleared, Shop 1 completely untouched!
    g1_after = client.get(f"/api/saved-covers/{sku}?shop_id=shop_1", headers=auth_headers).json()
    g2_after = client.get(f"/api/saved-covers/{sku}?shop_id=shop_2", headers=auth_headers).json()
    assert len(g1_after["covers"]) == 1 and g1_after["covers"][0]["cdn_url"] == "https://iili.io/mega1111.jpg"
    assert len(g2_after["covers"]) == 0
    cart_after = storage_service.load_json_store("cart.json", {})
    assert cart_after["shop_1"][0]["cdn_url"] == "https://iili.io/mega1111.jpg"
    assert cart_after["shop_2"][0]["selected_image"] == "https://shop.ktw.co.th/dc_1.jpg"


def test_product_assets_persist_across_cart_clear_and_readd_per_shop(client, auth_headers):
    """Clearing cart MUST NEVER erase saved covers, cover customizations, or custom SEO titles.
    Re-adding the SKU later must auto-restore them per shop, and /api/listed + /api/search must surface badges."""
    sku = "M011-PERSIST"
    raw_imgs = ["https://shop.ktw.co.th/p1.jpg", "https://shop.ktw.co.th/p2.jpg", "https://shop.ktw.co.th/p3.jpg"]
    fake_detail = {
        "code": sku,
        "name": "M011-PERSIST เครื่องเจียร 4 นิ้ว",
        "manufacturer": "MAKITA",
        "price": {"value": 950},
        "stock": {"stockLevel": 25},
    }
    custom_seo = "MAKITA เครื่องเจียร 4 นิ้ว M011-PERSIST ชื่อ SEO แต่งเองจำถาวร"
    saved_cov_cdn = "https://iili.io/mega_persist_cov.jpg"

    with patch.object(ktw_service, "get_product_detail", return_value=fake_detail), \
         patch.object(ktw_service, "get_cached_product_detail", return_value=fake_detail), \
         patch.object(ktw_service, "prefetch_product_details", return_value=None), \
         patch.object(app_main, "get_product_detail", return_value=fake_detail), \
         patch.object(app_main, "extract_product_images", return_value=list(raw_imgs)):

        # 1. Save cover, cover customizations (with excluded angle #2), and custom SEO title for shop_1
        assert client.post(
            "/api/saved-covers",
            json={"sku": sku, "url": f"/static/covers/{sku}_megatool_auto_spec_abc_preview.jpg", "cdn_url": saved_cov_cdn, "shop_id": "shop_1"},
            headers=auth_headers,
        ).status_code == 200
        assert client.post(
            "/api/cover-customizations",
            json={
                "sku": sku,
                "shop_id": "shop_1",
                "custom_category": "เครื่องเจียรไฟฟ้า 4 นิ้ว",
                "custom_model": "PERSIST-4",
                "custom_spec_cards": [{"icon": "⚡", "label": "กำลังไฟ", "val": "720W"}],
                "excluded_indices": [2],
                "unframed_images": ["https://shop.ktw.co.th/p2.jpg"],
                "shopee_title": custom_seo,
            },
            headers=auth_headers,
        ).status_code == 200
        listed_service.save_listed_product(
            sku=sku, shopee_url="https://shopee.co.th/product/1/999",
            name=custom_seo, brand="MAKITA", price=1590, cost_price=950,
            image_url=raw_imgs[0], shop_id="shop_1",
        )
        listed_service.save_listed_product(
            sku=sku, shopee_url="https://shopee.co.th/product/2/999",
            name="BigPower Title", brand="MAKITA", price=1590, cost_price=950,
            image_url=raw_imgs[0], shop_id="shop_2",
        )

        # 2. Clear shop_1 cart completely
        assert client.post("/api/cart", json={"shop_id": "shop_1", "items": []}, headers=auth_headers).status_code == 200

        # 3. Re-add SKU to shop_1 cart with raw KTW photo & recommended title (simulating fresh add from catalog)
        rec_title = seo_service.build_recommended_seo_title_from_detail(sku, detail=fake_detail, brand="MAKITA", raw_name=fake_detail["name"])
        assert client.post(
            "/api/cart",
            json={
                "shop_id": "shop_1",
                "items": [{
                    "sku": sku,
                    "name": fake_detail["name"],
                    "ktw_name": fake_detail["name"],
                    "brand": "MAKITA",
                    "price": 1590,
                    "cost_price": 950,
                    "shopee_title": rec_title,
                    "recommended_seo_title": rec_title,
                    "image": raw_imgs[0],
                    "selected_image": raw_imgs[0],
                    "all_images": raw_imgs,
                    "selected_images": raw_imgs,
                }],
            },
            headers=auth_headers,
        ).status_code == 200

        # Custom SEO title MUST NOT have been silently deleted by POST /api/cart!
        assert title_service.get_custom_shopee_title(sku, shop_id="shop_1") == custom_seo

        # 4. GET /api/cart?shop_id=shop_1 MUST auto-restore saved cover, specs, exclusions, AND custom SEO title!
        c1 = client.get("/api/cart?shop_id=shop_1", headers=auth_headers).json()["items"]
        assert len(c1) == 1
        it1 = c1[0]
        assert it1["selected_image"] == saved_cov_cdn
        assert it1["cdn_url"] == saved_cov_cdn
        assert it1["shopee_title"] == custom_seo
        assert it1["has_custom_seo_title"] is True
        assert it1["custom_category"] == "เครื่องเจียรไฟฟ้า 4 นิ้ว"
        assert it1["excluded_indices"] == [2]
        assert it1["unframed_images"] == ["https://shop.ktw.co.th/p2.jpg"]
        assert "https://shop.ktw.co.th/p3.jpg" not in it1["selected_images"]

        # 5. Add same SKU to shop_2 cart -> MUST restore specs/exclusions but NEVER pull shop_1's red cover!
        assert client.post(
            "/api/cart",
            json={
                "shop_id": "shop_2",
                "items": [{
                    "sku": sku, "name": fake_detail["name"], "brand": "MAKITA", "price": 1590, "cost_price": 950,
                    "image": raw_imgs[0], "selected_image": raw_imgs[0], "all_images": raw_imgs, "selected_images": raw_imgs,
                }],
            },
            headers=auth_headers,
        ).status_code == 200
        c2 = client.get("/api/cart?shop_id=shop_2", headers=auth_headers).json()["items"]
        assert c2[0]["selected_image"] == raw_imgs[0]  # Raw KTW, NOT shop_1 red cover!
        assert c2[0]["custom_category"] == "เครื่องเจียรไฟฟ้า 4 นิ้ว"
        assert c2[0]["excluded_indices"] == [2]

        # 6. GET /api/listed exposes read-only saved_cover_url per shop without altering raw image_url
        l1 = client.get("/api/listed?shop_id=shop_1", headers=auth_headers).json()["items"][0]
        l2 = client.get("/api/listed?shop_id=shop_2", headers=auth_headers).json()["items"][0]
        assert l1["image_url"] == raw_imgs[0]
        assert l1["saved_cover_url"] == saved_cov_cdn
        assert l1["has_saved_cover"] is True
        assert l1["has_cover_customization"] is True
        assert l2["saved_cover_url"] is None
        assert l2["has_saved_cover"] is False
        assert l2["has_cover_customization"] is True


def test_cover_customizations_image_order_fallback_excluded_urls_and_no_legacy_seo_freeze(client, auth_headers):
    """Verify:
    1. GET /api/cover-customizations/{sku} returns image_orders.json fallback and excluded_image_urls.
    2. POST /api/cover-customizations does NOT freeze an untouched recommended SEO title into shopee_custom_titles.json.
    3. listed_service.get_all_listed() never keeps legacy bracketed '[BRAND ...]' recommended_seo_title."""
    sku = "P171-ORDER-TEST"
    raw_imgs = ["https://shop.ktw.co.th/a1.jpg", "https://shop.ktw.co.th/a2.jpg", "https://shop.ktw.co.th/a3.jpg"]
    reordered = ["https://shop.ktw.co.th/a3.jpg", "https://shop.ktw.co.th/a1.jpg", "https://shop.ktw.co.th/a2.jpg"]
    fake_detail = {
        "code": sku,
        "name": "P171-ORDER-TEST เครื่องฉีดน้ำ 120 บาร์",
        "manufacturer": "POLO",
        "price": {"value": 2400},
        "stock": {"stockLevel": 15},
    }

    with patch.object(ktw_service, "get_product_detail", return_value=fake_detail), \
         patch.object(ktw_service, "get_cached_product_detail", return_value=fake_detail), \
         patch.object(app_main, "get_product_detail", return_value=fake_detail), \
         patch.object(app_main, "extract_product_images", return_value=list(raw_imgs)):

        # 1. Seed image_orders.json ONLY (simulating user who reordered images earlier)
        storage_service.save_json_store("image_orders.json", {sku: reordered})
        r_get1 = client.get(f"/api/cover-customizations/{sku}?shop_id=shop_1", headers=auth_headers)
        assert r_get1.status_code == 200
        c1 = r_get1.json()["customizations"]
        assert c1["custom_image_order"] == reordered
        assert c1["has_custom_shopee_title"] is False

        # 2. Save excluded_image_urls + untouched recommended SEO title -> MUST NOT pollute shopee_custom_titles.json!
        rec_v3 = seo_service.build_recommended_seo_title_from_detail(sku, detail=fake_detail, brand="POLO", raw_name=fake_detail["name"])
        r_save = client.post(
            "/api/cover-customizations",
            json={
                "sku": sku,
                "shop_id": "shop_1",
                "shopee_title": rec_v3,
                "custom_image_order": reordered,
                "excluded_indices": [2],
                "excluded_image_urls": ["https://shop.ktw.co.th/a2.jpg"],
                "unframed_images": ["https://shop.ktw.co.th/a1.jpg"],
            },
            headers=auth_headers,
        )
        assert r_save.status_code == 200
        assert title_service.get_custom_shopee_title(sku, shop_id="shop_1") is None

        # Verify GET returns excluded_image_urls, excluded_indices, unframed_images, custom_image_order cleanly
        c2 = client.get(f"/api/cover-customizations/{sku}?shop_id=shop_1", headers=auth_headers).json()["customizations"]
        assert c2["custom_image_order"] == reordered
        assert c2["excluded_indices"] == [2]
        assert c2["excluded_image_urls"] == ["https://shop.ktw.co.th/a2.jpg"]
        assert c2["unframed_images"] == ["https://shop.ktw.co.th/a1.jpg"]
        assert c2["has_custom_shopee_title"] is False
        assert "shopee_title" not in c2  # Stale non-authoritative title not resurrected!

        # 3. Legacy bracketed '[POLO แท้ 100%] ...' cached in listed_products.json must upgrade to SEO v3!
        storage_service.save_json_store(
            "listed_products.json",
            {
                "shop_1": {
                    sku: {
                        "sku": sku,
                        "name": fake_detail["name"],
                        "ktw_name": fake_detail["name"],
                        "brand": "POLO",
                        "price": 3890,
                        "cost_price": 2400,
                        "shopee_url": "https://shopee.co.th/product/1/777",
                        "recommended_seo_title": "[POLO แท้ 100%] เครื่องฉีดน้ำเก่ามาก ยาวกว่าเดิมเยอะมากๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆๆ",
                    }
                },
                "shop_2": {},
            },
        )
        with patch.object(ktw_service, "get_cached_product_detail", return_value=None):
            listed_now = listed_service.get_all_listed(shop_id="shop_1", refresh_stock=False)
            assert not listed_now[sku]["recommended_seo_title"].startswith("[")
            assert not listed_now[sku]["shopee_title"].startswith("[")


def test_standard_frame_placement_never_overlaps_template_text_and_stays_large(client):
    """Verify standard 2400x2400 frame placement trims KTW padding, expands products HUGE
    right up to the template text, guarantees ZERO overlap, and /api/standard-frame-preview blocks SSRF."""
    from PIL import ImageDraw

    # Case 1: Full-bleed dark square macro photo (worst-case overlap)
    im_full = Image.new("RGB", (1000, 1000), (35, 35, 40))
    for is_bp in (False, True):
        nw, nh, px, py = image_service._compute_standard_frame_placement(im_full, 2400, 2, is_bp)
        assert nw >= 1660 and nh >= 1660, f"Full-bleed product shrunk too small: {nw}x{nh}"
        assert py >= 276, f"Full-bleed overlaps top logo (py={py} < 276)"
        assert py + nh <= 1985, f"Full-bleed overlaps 'ของแท้ 100%' (bottom={py + nh} > 1985)"

    # Case 2: Heavily padded KTW photo (product is only 550x550 inside 1000x1000 white canvas)
    # Must trim white margin and expand product silhouette >= 1650px (never tiny double-padded!)
    im_padded = Image.new("RGB", (1000, 1000), (255, 255, 255))
    ImageDraw.Draw(im_padded).rectangle([225, 225, 775, 775], fill=(200, 40, 40))
    nw_p, nh_p, px_p, py_p = image_service._compute_standard_frame_placement(im_padded, 2400, 2, False)
    rendered_box_w = 550 * (nw_p / 1000.0)
    assert rendered_box_w >= 1650, f"Padded KTW photo did not expand enough: {rendered_box_w:.0f}px"

    # Case 3: Wide machine with centered top handle (must stay HUGE, >= 85% frame width!)
    im_wide = Image.new("RGB", (1000, 1000), (255, 255, 255))
    d = ImageDraw.Draw(im_wide)
    d.rectangle([60, 260, 940, 840], fill=(200, 205, 210))
    d.rectangle([280, 110, 720, 260], fill=(40, 40, 45))
    d.rectangle([750, 840, 840, 895], fill=(40, 40, 45))

    for is_bp in (False, True):
        nw, nh, px, py = image_service._compute_standard_frame_placement(im_wide, 2400, 2, is_bp)
        assert nw * 0.88 >= 1850, f"Wide tool shrunk too much: nw={nw} (rendered_w={nw * 0.88:.0f})"
        # Render product-only mask on white canvas and verify 0 dark pixels in logo, 'ของแท้ 100%', & ribbon zones
        test_canvas = Image.new("RGB", (2400, 2400), (255, 255, 255))
        test_canvas.paste(im_wide.resize((nw, nh)), (px, py))
        logo_x0 = 954 if is_bp else 1330
        logo_zone = test_canvas.crop((logo_x0, 80, 2340, 276))
        badge_zone = test_canvas.crop((1578, 1985, 2340, 2145))
        ribbon_zone = test_canvas.crop((1268, 2160, 2340, 2350))
        assert image_service.nonwhite_bbox(logo_zone, threshold=235) is None, f"Overlaps top logo (is_bp={is_bp})"
        assert image_service.nonwhite_bbox(badge_zone, threshold=235) is None, f"Overlaps 'ของแท้ 100%' (is_bp={is_bp})"
        assert image_service.nonwhite_bbox(ribbon_zone, threshold=235) is None, f"Overlaps bottom ribbon (is_bp={is_bp})"

    # Case 4: /api/standard-frame-preview SSRF host guard
    assert client.get("/api/standard-frame-preview?url=http://169.254.169.254/latest/meta-data/").status_code == 400
    assert client.get("/api/standard-frame-preview?url=https://evil.example.com/x.jpg").status_code == 400
    with patch.object(image_service, "fetch_image_safe", return_value=im_padded.copy()):
        r_ok = client.get("/api/standard-frame-preview?url=https://shop.ktw.co.th/test_std_prev.jpg&shop_name=MEGATOOL")
        assert r_ok.status_code == 200
        assert r_ok.headers.get("content-type", "").startswith("image/jpeg")
        assert len(r_ok.content) > 4000
    for f in Path("app/static/covers").glob("stdprev_*.jpg"):
        f.unlink(missing_ok=True)


def test_smart_mixed_manual_group_id_and_per_group_tier_name():
    """Verify cart manual variation grouping via group_id + per-group group_tier_name in smart_mixed mode."""
    fake_details = {
        "S351-30496N": {
            "code": "S351-30496N",
            "sku": "S351-30496N",
            "name": "30-496N-21-109 ตลับเมตร GLOBAL TAPE 5ม.",
            "manufacturer": "STANLEY",
            "price": {"value": 115},
            "stock": {"stockLevel": 300},
            "weight": 0.25,
            "warrenty": "-",
            "description": "ตลับเมตร 5 เมตร",
        },
        "S351-30456N": {
            "code": "S351-30456N",
            "sku": "S351-30456N",
            "name": "30-456N-21-109 ตลับเมตร GLOBAL TAPE 8ม.",
            "manufacturer": "STANLEY",
            "price": {"value": 185},
            "stock": {"stockLevel": 200},
            "weight": 0.35,
            "warrenty": "-",
            "description": "ตลับเมตร 8 เมตร",
        },
        "Z052-0570": {
            "code": "Z052-0570",
            "sku": "Z052-0570",
            "name": "ทำความสะอาดและเคลือบเงา STAINLESS STEEL",
            "manufacturer": "3M",
            "price": {"value": 219},
            "stock": {"stockLevel": 500},
            "weight": 0.6,
            "warrenty": "-",
            "description": "สเปรย์ทำความสะอาดสแตนเลส",
        },
    }
    fake_images = {
        "S351-30496N": ["https://shop.ktw.co.th/media/tape5m.jpg"],
        "S351-30456N": ["https://shop.ktw.co.th/media/tape8m.jpg"],
        "Z052-0570": ["https://shop.ktw.co.th/media/3m_ss.jpg"],
    }

    product_items = [
        {
            "sku": "S351-30496N",
            "price": 229.0,
            "group_id": "manual_grp_tapes",
            "group_parent_title": "STANLEY ตลับเมตร GLOBAL TAPE 5ม. / 8ม. (สแตนเลย์) ของแท้ 100%",
            "group_tier_name": "ความยาว",
            "variation_name": "5 เมตร",
            "use_template": False,
            "selected_images": fake_images["S351-30496N"],
        },
        {
            "sku": "S351-30456N",
            "price": 326.0,
            "group_id": "manual_grp_tapes",
            "group_parent_title": "STANLEY ตลับเมตร GLOBAL TAPE 5ม. / 8ม. (สแตนเลย์) ของแท้ 100%",
            "group_tier_name": "ความยาว",
            "variation_name": "8 เมตร",
            "use_template": False,
            "selected_images": fake_images["S351-30456N"],
        },
        {
            "sku": "Z052-0570",
            "price": 374.0,
            "shopee_title": "3M ทำความสะอาดและเคลือบเงา STAINLESS STEEL (3 เอ็ม) ของแท้ 100%",
            "use_template": False,
            "selected_images": fake_images["Z052-0570"],
        },
    ]

    out_fname = "Test_Shopee_ManualGroup_Output.xlsx"
    out_disk_path = None
    try:
        with patch.object(image_service, "fetch_image_safe", side_effect=lambda *a, **kw: _make_sample_pil_image((800, 800))), \
             patch.object(ktw_service, "get_product_detail", side_effect=lambda s: fake_details.get(s)), \
             patch.object(shopee_service, "get_product_detail", side_effect=lambda s: fake_details.get(s)), \
             patch.object(shopee_service, "extract_product_images", side_effect=lambda d: fake_images.get(d.get("code"), [])), \
             patch.object(shopee_service, "upload_to_cdn", side_effect=lambda p, **kw: f"https://iili.io/{Path(p).stem[:16]}.jpg"):
            web_path = shopee_service.export_shopee_batch(
                product_items=product_items,
                output_filename=out_fname,
                shop_name="MEGATOOL",
                export_mode="smart_mixed",
                include_comparison=False,
                shop_id="shop_1",
            )
            assert web_path == f"/static/{out_fname}"
            out_disk_path = os.path.join("app", web_path.lstrip("/"))
            assert os.path.exists(out_disk_path)

            with zipfile.ZipFile(out_disk_path, "r") as zf:
                sheet2_xml = zf.read("xl/worksheets/sheet2.xml").decode("utf-8")
                assert "ns0:" not in sheet2_xml
                root = ET.fromstring(sheet2_xml)
                ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                shared = []
                if "xl/sharedStrings.xml" in zf.namelist():
                    ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                    for si in ss_root.findall("s:si", ns):
                        shared.append("".join(t.text or "" for t in si.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")))
                rows = {}
                for row_el in root.findall(".//s:sheetData/s:row", ns):
                    r_num = int(row_el.attrib.get("r", "0"))
                    rmap = {}
                    for c_el in row_el.findall("s:c", ns):
                        col = re.sub(r"\d+", "", c_el.attrib.get("r", ""))
                        t_attr = c_el.attrib.get("t", "")
                        v_el = c_el.find("s:v", ns)
                        is_el = c_el.find("s:is", ns)
                        if t_attr == "s" and v_el is not None:
                            idx = int(v_el.text)
                            val = shared[idx] if 0 <= idx < len(shared) else ""
                        elif t_attr == "inlineStr" and is_el is not None:
                            val = "".join(t.text or "" for t in is_el.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t"))
                        elif v_el is not None:
                            val = v_el.text
                        else:
                            val = ""
                        rmap[col] = val
                    rows[r_num] = rmap

            data_rows = [rows[r] for r in sorted(rows.keys()) if r >= 7 and (rows[r].get("B") or rows[r].get("R") or rows[r].get("I"))]
            assert len(data_rows) == 3

            # First 2 rows belong to the merged variation group with custom tier name "ความยาว"
            tape_rows = [r for r in data_rows if r.get("R") in ("S351-30496N", "S351-30456N")]
            assert len(tape_rows) == 2
            assert tape_rows[0].get("J") == tape_rows[1].get("J") and tape_rows[0].get("J"), "Grouped SKUs must share Integration No. (col J)"
            assert tape_rows[0].get("K") == "ความยาว" and tape_rows[1].get("K") == "ความยาว"
            assert {tape_rows[0].get("L"), tape_rows[1].get("L")} == {"5 เมตร", "8 เมตร"}
            assert tape_rows[0].get("B") == "STANLEY ตลับเมตร GLOBAL TAPE 5ม. / 8ม. (สแตนเลย์) ของแท้ 100%"

            # Third row remains an independent single listing
            single_rows = [r for r in data_rows if (r.get("I") == "Z052-0570" or r.get("R") == "Z052-0570")]
            assert len(single_rows) == 1
            assert not single_rows[0].get("K"), "Single item must not have variation tier name"
            assert not single_rows[0].get("L"), "Single item must not have variation option name"
    finally:
        if out_disk_path and os.path.exists(out_disk_path):
            os.remove(out_disk_path)
        for prefix in ("S351-30496N", "S351-30456N", "Z052-0570"):
            for f in Path("app/static/covers").glob(f"*{prefix}*"):
                f.unlink(missing_ok=True)


def test_export_never_emits_uguu_and_guarantees_first_image_cover_fallback():
    """Verify uguu.se (DNS-blocked in Thailand) is strictly rejected and products without custom cover ALWAYS default to 1st product photo."""
    assert shopee_service._is_valid_external_shopee_url("https://h.uguu.se/dead123.jpg") is False
    assert shopee_service._is_valid_external_shopee_url("https://iili.io/valid123.jpg") is True
    assert shopee_service._is_valid_external_shopee_url("https://shop.ktw.co.th/media/p1.jpg") is True

    fake_detail = {
        "code": "A291-0015",
        "sku": "A291-0015",
        "name": "สมอ แปรงลวดทองเหลือง 5 แถว ANKOR(181101)",
        "manufacturer": "ANKOR",
        "price": {"value": 65},
        "stock": {"stockLevel": 500},
        "weight": 0.2,
        "warrenty": "-",
        "description": "แปรงลวดทองเหลือง 5 แถว",
    }
    fake_imgs = [
        "https://shop.ktw.co.th/medias/a291_1.jpg",
        "https://shop.ktw.co.th/medias/a291_2.jpg",
    ]
    # Simulate user NOT picking or customizing any cover AND simulated CDN upload outage (returns None)
    product_items = [
        {
            "sku": "A291-0015",
            "price": 117.0,
            "use_template": True,
        }
    ]
    out_fname = "Test_Shopee_CoverFallback_Output.xlsx"
    out_disk_path = None
    try:
        with patch.object(image_service, "fetch_image_safe", side_effect=lambda *a, **kw: _make_sample_pil_image((800, 800))), \
             patch.object(ktw_service, "get_product_detail", return_value=fake_detail), \
             patch.object(shopee_service, "get_product_detail", return_value=fake_detail), \
             patch.object(shopee_service, "extract_product_images", return_value=fake_imgs), \
             patch.object(shopee_service, "get_cached_cdn_url", return_value=None), \
             patch.object(shopee_service, "upload_to_cdn", return_value=None):
            web_path = shopee_service.export_shopee_batch(
                product_items=product_items,
                output_filename=out_fname,
                shop_name="MEGATOOL",
                export_mode="smart_mixed",
                include_comparison=False,
                shop_id="shop_1",
            )
            out_disk_path = os.path.join("app", web_path.lstrip("/"))
            with zipfile.ZipFile(out_disk_path, "r") as zf:
                sheet2_xml = zf.read("xl/worksheets/sheet2.xml").decode("utf-8")
                ss_xml = zf.read("xl/sharedStrings.xml").decode("utf-8")
                assert "uguu.se" not in sheet2_xml.lower()
                assert "uguu.se" not in ss_xml.lower()
                assert "https://shop.ktw.co.th/medias/a291_1.jpg" in ss_xml
    finally:
        if out_disk_path and os.path.exists(out_disk_path):
            os.remove(out_disk_path)
        for f in Path("app/static/covers").glob("*A291-0015*"):
            f.unlink(missing_ok=True)


def test_upload_to_cdn_3tier_waterfall_on_freeimage_429(tmp_path):
    """When Freeimage.host returns HTTP 429 on Render's shared IP, upload_to_cdn MUST immediately
    fail over to Tier-2 (pomf2.lain.la) -> Tier-3 (pixhost.to) and cache the permanent CDN URL."""
    img_path = tmp_path / "waterfall_test.jpg"
    _make_sample_pil_image((400, 400)).save(img_path, "JPEG", quality=90)

    class _FakeResp:
        def __init__(self, status_code, text="", payload=None):
            self.status_code = status_code
            self.text = text
            self.headers = {}
            self._payload = payload or {}
        def json(self):
            return self._payload

    # 1. Freeimage 429 -> Tier 2 pomf2.lain.la succeeds & gets cached
    image_service._CDN_COOLDOWN_UNTIL = 0.0
    image_service._CDN_FAIL_STREAK = 0
    with patch.object(image_service._IMG_HTTP_SESSION, "post", return_value=_FakeResp(429, "Rate limit")), \
         patch.object(image_service, "_upload_to_pomf2", return_value="https://pomf2.lain.la/f/mock1234.jpg") as m_pomf, \
         patch.object(image_service, "_upload_to_pixhost", return_value=None):
        u = image_service.upload_to_cdn(str(img_path), max_retries=2, force=True, fast_fail=True)
        assert u == "https://pomf2.lain.la/f/mock1234.jpg"
        assert m_pomf.called
        assert image_service.get_cached_cdn_url("waterfall_test.jpg") == "https://pomf2.lain.la/f/mock1234.jpg"

    # 2. Both Freeimage & pomf2 fail -> Tier 3 pixhost.to succeeds & gets cached
    img_path2 = tmp_path / "waterfall_test2.jpg"
    _make_sample_pil_image((400, 400)).save(img_path2, "JPEG", quality=90)
    with patch.object(image_service._IMG_HTTP_SESSION, "post", return_value=_FakeResp(429, "Rate limit")), \
         patch.object(image_service, "_upload_to_pomf2", return_value=None), \
         patch.object(image_service, "_upload_to_pixhost", return_value="https://img3.pixhost.to/images/7859/mock5678.jpg") as m_pix:
        u2 = image_service.upload_to_cdn(str(img_path2), max_retries=2, force=True, fast_fail=True)
        assert u2 == "https://img3.pixhost.to/images/7859/mock5678.jpg"
        assert m_pix.called
        assert image_service.get_cached_cdn_url("waterfall_test2.jpg") == "https://img3.pixhost.to/images/7859/mock5678.jpg"
    image_service._CDN_COOLDOWN_UNTIL = 0.0
    image_service._CDN_FAIL_STREAK = 0


def test_cart_cover_precedence_manual_override_beats_saved_cover(client, auth_headers):
    """Verify exact 3-level cover precedence on GET /api/cart:
    1) Explicit user pick (manual_original_cover=True) ALWAYS wins over saved edited cover.
    2) Otherwise, saved edited cover beats raw Image #1.
    3) Otherwise, Image #1 is default Cover #1."""
    sku_a = "COV-PREC-MANUAL"
    sku_b = "COV-PREC-EDITED"
    sku_c = "COV-PREC-RAW1"

    storage_service.save_json_store(
        "saved_covers.json",
        {
            sku_a: [{"url": "/static/covers/COV-PREC-MANUAL_auto.jpg", "cdn_url": "https://iili.io/editedA.jpg"}],
            sku_b: [{"url": "/static/covers/COV-PREC-EDITED_auto.jpg", "cdn_url": "https://iili.io/editedB.jpg"}],
        },
    )
    storage_service.save_json_store(
        "cart.json",
        {
            "shop_1": [
                {
                    "sku": sku_a,
                    "name": "Product A",
                    "price": 500,
                    "cost_price": 300,
                    "all_images": ["https://shop.ktw.co.th/a1.jpg", "https://shop.ktw.co.th/a2.jpg"],
                    "selected_image": "https://shop.ktw.co.th/a2.jpg",
                    "selected_images": ["https://shop.ktw.co.th/a2.jpg", "https://shop.ktw.co.th/a1.jpg"],
                    "use_template": True,
                    "manual_original_cover": True,
                    "original_cover_url": "https://shop.ktw.co.th/a2.jpg",
                },
                {
                    "sku": sku_b,
                    "name": "Product B",
                    "price": 500,
                    "cost_price": 300,
                    "all_images": ["https://shop.ktw.co.th/b1.jpg", "https://shop.ktw.co.th/b2.jpg"],
                    "selected_image": "https://shop.ktw.co.th/b1.jpg",
                    "selected_images": ["https://shop.ktw.co.th/b1.jpg", "https://shop.ktw.co.th/b2.jpg"],
                    "use_template": True,
                },
                {
                    "sku": sku_c,
                    "name": "Product C",
                    "price": 500,
                    "cost_price": 300,
                    "all_images": ["https://shop.ktw.co.th/c1.jpg", "https://shop.ktw.co.th/c2.jpg"],
                    "selected_image": "",
                    "selected_images": [],
                    "use_template": True,
                },
            ],
            "shop_2": [],
        },
    )

    with patch.object(ktw_service, "get_product_detail", return_value=None), \
         patch.object(ktw_service, "get_cached_product_detail", return_value=None):
        res = client.get("/api/cart?shop_id=shop_1", headers=auth_headers)
        assert res.status_code == 200
        by_sku = {it["sku"]: it for it in res.json()["items"]}
        # 1) Manual user pick (a2.jpg) MUST NOT be overwritten by editedA.jpg!
        assert by_sku[sku_a]["selected_image"] == "https://shop.ktw.co.th/a2.jpg"
        # 2) No manual override + has edited cover -> editedB.jpg wins automatically!
        assert by_sku[sku_b]["selected_image"] == "https://iili.io/editedB.jpg"
        # 3) No edited cover -> Image #1 (c1.jpg) is default!
        assert by_sku[sku_c]["selected_image"] == "https://shop.ktw.co.th/c1.jpg"


def test_prepare_shopee_jpeg_bytes_preserves_2400x2400_under_580kb(tmp_path):
    """Shopee CDN upload optimizer MUST compress realistic 2400x2400 product JPEGs to <=580KB
    for fast Shopee ingestion while NEVER downscaling below full 2400x2400 Ultra-HD pixels."""
    from PIL import Image, ImageDraw
    # Realistic product photo layout: white studio background + colorful centered product + border frame
    im = Image.new("RGB", (2400, 2400), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    draw.rectangle([0, 0, 2399, 2399], outline=(210, 25, 25), width=40)
    draw.rectangle([0, 2100, 2399, 2399], fill=(20, 35, 70))
    for i in range(420, 1960, 16):
        draw.rectangle([i, 420, i + 10, 1960], fill=((i * 5) % 240, (i * 9) % 240, (i * 13) % 240))
    big_path = tmp_path / "hd_2400_product.jpg"
    im.save(big_path, "JPEG", quality=96, subsampling=0)
    raw_size = big_path.stat().st_size
    assert raw_size > 650_000, f"Expected >650KB input fixture, got {raw_size}"

    out_bytes = image_service._prepare_shopee_jpeg_bytes(str(big_path), max_bytes=580_000)
    assert len(out_bytes) <= 580_000, f"Expected <=580KB optimized JPEG, got {len(out_bytes)}"
    assert len(out_bytes) < raw_size
    with Image.open(io.BytesIO(out_bytes)) as out_im:
        assert out_im.size == (2400, 2400), f"Must preserve exact 2400x2400 resolution, got {out_im.size}"
        assert out_im.format == "JPEG"


def test_upload_to_cdn_round_robin_fallback_and_imgbb_tier(tmp_path):
    """When Freeimage is cooling down, upload_to_cdn balances fallback load across pomf2 & pixhost
    so Shopee never gets bottlenecked on a single origin, and uses i.ibb.co when IMGBB_API_KEY is set."""
    import time
    p1 = tmp_path / "rr_1.jpg"
    p2 = tmp_path / "rr_2.jpg"
    p3 = tmp_path / "rr_3.jpg"
    for p in (p1, p2, p3):
        _make_sample_pil_image((400, 400)).save(p, "JPEG", quality=90)

    image_service._CDN_COOLDOWN_UNTIL = time.time() + 60.0
    image_service._POMF2_COOLDOWN_UNTIL = 0.0
    image_service._FALLBACK_RR_COUNTER = 0
    try:
        with patch.dict(os.environ, {"IMGBB_API_KEY": ""}, clear=False), \
             patch.object(image_service, "_upload_to_pomf2", return_value="https://pomf2.lain.la/f/rr_a.jpg") as m_pomf, \
             patch.object(image_service, "_upload_to_pixhost", return_value="https://img3.pixhost.to/images/1/rr_b.jpg") as m_pix:
            u1 = image_service.upload_to_cdn(str(p1), force=True, fast_fail=True)
            u2 = image_service.upload_to_cdn(str(p2), force=True, fast_fail=True)
            assert {u1, u2} == {"https://pomf2.lain.la/f/rr_a.jpg", "https://img3.pixhost.to/images/1/rr_b.jpg"}
            assert m_pomf.call_count == 1
            assert m_pix.call_count == 1

        # With optional IMGBB_API_KEY set -> routes to Cloudflare i.ibb.co before fallback
        with patch.dict(os.environ, {"IMGBB_API_KEY": "fake_key_123"}, clear=False), \
             patch.object(image_service, "_upload_to_imgbb", return_value="https://i.ibb.co/abc123/rr_3.jpg") as m_ibb, \
             patch.object(image_service, "_upload_to_pomf2") as m_pomf2:
            u3 = image_service.upload_to_cdn(str(p3), force=True, fast_fail=True)
            assert u3 == "https://i.ibb.co/abc123/rr_3.jpg"
            assert m_ibb.called
            assert not m_pomf2.called
            assert image_service._is_trusted_permanent_cdn_url(u3) is True
    finally:
        image_service._CDN_COOLDOWN_UNTIL = 0.0
        image_service._POMF2_COOLDOWN_UNTIL = 0.0
        image_service._CDN_FAIL_STREAK = 0


def test_export_prepare_item_endpoint_auth_and_cache_reuse(client, auth_headers):
    """Verify POST /api/export/prepare-item enforces auth and pre-warms exact CDN cache keys
    so Phase 2 export finishes instantly without re-rendering."""
    # Unauthenticated -> 401
    r_unauth = client.post("/api/export/prepare-item", json={"item": {"sku": "PREP-1", "price": 500}})
    assert r_unauth.status_code == 401

    fake_detail = {
        "code": "PREP-1",
        "name": "POLO เครื่องเป่าลม PREP-1",
        "manufacturer": "POLO",
        "price": {"value": 300},
        "stock": {"stockLevel": 10},
    }
    raw_urls = ["https://shop.ktw.co.th/prep1_a.jpg", "https://shop.ktw.co.th/prep1_b.jpg"]
    with patch.object(shopee_service, "get_product_detail", return_value=fake_detail), \
         patch.object(shopee_service, "extract_product_images", return_value=raw_urls), \
         patch.object(shopee_service, "_process_single_image", side_effect=lambda u, idx, *a, **kw: (idx, f"https://iili.io/prep_{idx}.jpg")) as m_proc, \
         patch.object(shopee_service, "flush_cdn_cache_to_db", return_value=None) as m_flush:
        r_ok = client.post(
            "/api/export/prepare-item",
            json={
                "item": {
                    "sku": "PREP-1",
                    "price": 500,
                    "selected_image": raw_urls[0],
                    "selected_images": raw_urls,
                    "use_template": True,
                },
                "shop_id": "shop_1",
            },
            headers=auth_headers,
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["success"] is True
        assert body["sku"] == "PREP-1"
        assert body["prepared_images"] == 2
        assert body["total_images"] == 2
        assert m_proc.call_count == 2
        assert m_flush.called


def test_cloudinary_tier0_signed_upload_and_url_parsing(tmp_path):
    """Verify Cloudinary Tier-0 credentials parsing, SHA-1 signing, and priority routing before Freeimage."""
    import hashlib
    p = tmp_path / "cloud_test.jpg"
    _make_sample_pil_image((400, 400)).save(p, "JPEG", quality=90)

    # 1. Verify CLOUDINARY_URL parsing
    with patch.dict(os.environ, {"CLOUDINARY_CLOUD_NAME": "", "CLOUDINARY_API_KEY": "", "CLOUDINARY_API_SECRET": "", "CLOUDINARY_URL": "cloudinary://mykey123:mysec456@mycloud789"}, clear=False):
        assert image_service._get_cloudinary_credentials() == ("mycloud789", "mykey123", "mysec456")

    # 2. Verify signed upload payload + Tier-0 routing ahead of Freeimage
    captured = {}
    class _MockClResp:
        status_code = 200
        text = "{}"
        def json(self):
            return {"secure_url": "https://res.cloudinary.com/mycloud789/image/upload/v1/megatool_shopee/cloud_test.jpg"}

    def _fake_post(url, data=None, files=None, headers=None, timeout=None):
        captured["url"] = url
        captured["data"] = dict(data or {})
        return _MockClResp()

    with patch.dict(os.environ, {"CLOUDINARY_CLOUD_NAME": "mycloud789", "CLOUDINARY_API_KEY": "mykey123", "CLOUDINARY_API_SECRET": "mysec456"}, clear=False), \
         patch.object(image_service._IMG_HTTP_SESSION, "post", side_effect=_fake_post):
        out = image_service.upload_to_cdn(str(p), force=True, fast_fail=True)
        assert out == "https://res.cloudinary.com/mycloud789/image/upload/v1/megatool_shopee/cloud_test.jpg"
        assert captured["url"] == "https://api.cloudinary.com/v1_1/mycloud789/image/upload"
        ts = captured["data"]["timestamp"]
        expected_sig = hashlib.sha1(f"folder=megatool_shopee&overwrite=true&public_id=cloud_test&timestamp={ts}mysec456".encode("utf-8")).hexdigest()
        assert captured["data"]["signature"] == expected_sig
        assert image_service._is_trusted_permanent_cdn_url(out) is True
        assert shopee_service._is_valid_external_shopee_url(out) is True
        # 3. Verify legacy slow hosts auto-upgrade when Cloudinary is active, while fast CDNs stay instant hits
        assert image_service._is_reusable_cached_cdn_url(out) is True
        assert image_service._is_reusable_cached_cdn_url("https://iili.io/abc123.jpg") is True
        assert image_service._is_reusable_cached_cdn_url("https://img1.pixhost.to/images/123/test.jpg") is False
        assert image_service._is_reusable_cached_cdn_url("https://pomf2.lain.la/f/test.jpg") is False

    with patch.dict(os.environ, {"CLOUDINARY_CLOUD_NAME": "", "CLOUDINARY_API_KEY": "", "CLOUDINARY_API_SECRET": "", "CLOUDINARY_URL": ""}, clear=False):
        assert image_service._is_reusable_cached_cdn_url("https://img1.pixhost.to/images/123/test.jpg") is True
        assert image_service._is_reusable_cached_cdn_url("https://pomf2.lain.la/f/test.jpg") is True








