// Content Script: Runs inside the user's logged-in https://seller.shopee.co.th tab
// Reads ONLY the user's own live products and returns SKU + live shopee.co.th URLs to popup.js

function getCookie(name) {
  const m = document.cookie.match(new RegExp('(?:^|; )' + name.replace(/[.$?*|{}()[\]\\/+^]/g, '\\$&') + '=([^;]*)'));
  return m ? decodeURIComponent(m[1]) : '';
}

async function detectShopId(cds) {
  const endpoints = [
    `/api/framework/selleraccount/shop_info/?SPC_CDS=${encodeURIComponent(cds)}&SPC_CDS_VER=2`,
    `/api/v2/login/?SPC_CDS=${encodeURIComponent(cds)}&SPC_CDS_VER=2`
  ];
  for (const url of endpoints) {
    try {
      const r = await fetch(url, { credentials: 'include' });
      if (!r.ok) continue;
      const j = await r.json();
      const sid = j?.data?.shop_id || j?.data?.shopid || j?.shop_id || j?.shopid || j?.data?.user?.shop_id;
      if (sid) return String(sid);
    } catch (e) {}
  }
  // Fallback: scan page scripts / links for shopid
  try {
    const html = document.documentElement.innerHTML;
    const m = html.match(/"shop_?id"\s*:\s*(\d{5,12})/i) || html.match(/shopee\.co\.th\/product\/(\d{5,12})\//i);
    if (m) return m[1];
  } catch (e) {}
  return '';
}

function normalizeImageUrl(imgId) {
  if (!imgId) return '';
  if (String(imgId).startsWith('http')) return String(imgId);
  return `https://cf.shopee.co.th/file/${imgId}`;
}

function parsePrice(raw) {
  if (raw == null || raw === '') return 0;
  if (typeof raw === 'number') {
    if (!Number.isFinite(raw) || raw <= 0) return 0;
    return raw >= 100000 ? Math.round((raw / 100000) * 100) / 100 : raw;
  }
  const s = String(raw).replace(/[,฿\s]/g, '');
  const m = s.match(/(\d+(?:\.\d+)?)/);
  if (!m) return 0;
  const n = parseFloat(m[1]);
  return n >= 100000 && !m[1].includes('.') ? Math.round((n / 100000) * 100) / 100 : n;
}

function extractApiPrice(obj, fallbackObj = null) {
  const priorityKeys = [
    'selling_price', 'current_price', 'promo_price', 'discounted_price',
    'normal_price', 'input_normal_price', 'original_price', 'min_price', 'price'
  ];
  const containers = [
    obj?.price_info,
    obj?.price_detail,
    obj,
    fallbackObj?.price_info,
    fallbackObj?.price_detail,
    fallbackObj
  ].filter(x => x && typeof x === 'object');

  for (const box of containers) {
    for (const k of priorityKeys) {
      if (box[k] !== undefined && box[k] !== null && box[k] !== '') {
        const p = parsePrice(box[k]);
        if (p > 0) return p;
      }
    }
    // Deep scan any key containing "price" in case Shopee renamed the field
    for (const [k, v] of Object.entries(box)) {
      if (k.toLowerCase().includes('price') && v !== undefined && v !== null && v !== '') {
        if (typeof v === 'object') {
          for (const pk of priorityKeys) {
            const p2 = parsePrice(v[pk]);
            if (p2 > 0) return p2;
          }
        } else {
          const p = parsePrice(v);
          if (p > 0) return p;
        }
      }
    }
  }
  return 0;
}

async function fetchPricesFromDetailApi(items, cds) {
  // For any item still missing a price (price <= 0), query Seller Centre's own product detail API for exact model prices
  const missingItemIds = Array.from(new Set(
    items.filter(it => !(Number(it.price) > 0) && it.item_id).map(it => it.item_id)
  ));
  if (missingItemIds.length === 0) return;

  for (const itemId of missingItemIds) {
    const endpoints = [
      `/api/v3/product/get_product_info?SPC_CDS=${encodeURIComponent(cds)}&SPC_CDS_VER=2&product_id=${encodeURIComponent(itemId)}`,
      `/api/v3/mpsku/get_mpsku_detail?SPC_CDS=${encodeURIComponent(cds)}&SPC_CDS_VER=2&product_id=${encodeURIComponent(itemId)}`
    ];
    let prodData = null;
    for (const url of endpoints) {
      try {
        const r = await fetch(url, { credentials: 'include' });
        if (!r.ok) continue;
        const j = await r.json();
        const d = j?.data?.product_info || j?.data;
        if (d && (d.model_list || d.models || d.price || d.price_info || d.price_detail)) {
          prodData = d;
          break;
        }
      } catch (e) {}
    }
    if (!prodData) continue;

    const models = Array.isArray(prodData.model_list || prodData.models) ? (prodData.model_list || prodData.models) : [];
    const prodFallbackPrice = extractApiPrice(prodData);
    for (const it of items) {
      if (it.item_id !== itemId || Number(it.price) > 0) continue;
      if (models.length > 0) {
        const matched = models.find(m => String(m.sku || '').trim().toLowerCase() === String(it.sku || '').trim().toLowerCase());
        const mPrice = matched ? extractApiPrice(matched, prodData) : extractApiPrice(models[0], prodData);
        if (mPrice > 0) {
          it.price = mPrice;
          if (matched?.name && !it.variation_name) it.variation_name = String(matched.name).trim();
          continue;
        }
      }
      if (prodFallbackPrice > 0) it.price = prodFallbackPrice;
    }
  }
}

async function fetchViaShopeeApi() {
  const cds = getCookie('SPC_CDS') || '1';
  let shopId = await detectShopId(cds);
  const collected = [];
  const rawProductsCount = { count: 0 };
  const pageSize = 48;

  // Endpoint pattern A: v3 mpsku list (current Shopee Seller Centre TH)
  const listTypes = ['live'];
  for (const listType of listTypes) {
    let page = 1;
    let totalExpected = null;
    while (page <= 30) {
      const url = `/api/v3/mpsku/get_mpsku_list?SPC_CDS=${encodeURIComponent(cds)}&SPC_CDS_VER=2&page_number=${page}&page_size=${pageSize}&list_type=${listType}&need_ads=false`;
      let json = null;
      try {
        const res = await fetch(url, { credentials: 'include' });
        if (!res.ok) break;
        json = await res.json();
      } catch (e) {
        break;
      }

      const list = json?.data?.list || json?.data?.products || [];
      if (!shopId && json?.data?.shop_id) shopId = String(json.data.shop_id);
      if (totalExpected === null) {
        totalExpected = json?.data?.page_info?.total ?? json?.data?.total_count ?? null;
      }
      if (!Array.isArray(list) || list.length === 0) break;

      for (const prod of list) {
        rawProductsCount.count += 1;
        const itemId = String(prod.id || prod.item_id || prod.product_id || '').trim();
        if (!itemId) continue;
        if (!shopId && (prod.shop_id || prod.shopid)) shopId = String(prod.shop_id || prod.shopid);

        const shopeeUrl = shopId
          ? `https://shopee.co.th/product/${shopId}/${itemId}/`
          : `https://seller.shopee.co.th/portal/product/${itemId}`;
        const parentSku = String(prod.parent_sku || prod.sku || '').trim();
        const title = String(prod.name || '').trim();
        const imgUrl = normalizeImageUrl(prod.cover_image || (Array.isArray(prod.images) ? prod.images[0] : ''));
        const models = Array.isArray(prod.model_list || prod.models) ? (prod.model_list || prod.models) : [];

        if (models.length > 0) {
          let addedModel = false;
          for (const m of models) {
            const mSku = String(m.sku || '').trim() || parentSku;
            if (!mSku) continue;
            addedModel = true;
            collected.push({
              sku: mSku,
              parent_sku: parentSku,
              item_id: itemId,
              shop_id: shopId,
              shopee_url: shopeeUrl,
              name: title,
              variation_name: String(m.name || '').trim(),
              price: extractApiPrice(m, prod),
              image_url: imgUrl
            });
          }
          if (!addedModel) {
            collected.push({
              sku: parentSku || `SHOPEE-${itemId}`,
              parent_sku: parentSku,
              item_id: itemId,
              shop_id: shopId,
              shopee_url: shopeeUrl,
              name: title,
              variation_name: '',
              price: extractApiPrice(prod),
              image_url: imgUrl
            });
          }
        } else {
          collected.push({
            sku: parentSku || `SHOPEE-${itemId}`,
            parent_sku: parentSku,
            item_id: itemId,
            shop_id: shopId,
            shopee_url: shopeeUrl,
            name: title,
            variation_name: '',
            price: extractApiPrice(prod),
            image_url: imgUrl
          });
        }
      }

      if (list.length < pageSize) break;
      if (totalExpected !== null && rawProductsCount.count >= totalExpected) break;
      page += 1;
    }
  }

  // Fallback API B: older /api/v3/product/page_product_list if mpsku returned 0
  if (collected.length === 0) {
    let page = 1;
    while (page <= 30) {
      const url = `/api/v3/product/page_product_list?SPC_CDS=${encodeURIComponent(cds)}&SPC_CDS_VER=2&page_number=${page}&page_size=${pageSize}&list_type=live`;
      let json = null;
      try {
        const res = await fetch(url, { credentials: 'include' });
        if (!res.ok) break;
        json = await res.json();
      } catch (e) {
        break;
      }
      const list = json?.data?.list || [];
      if (!Array.isArray(list) || list.length === 0) break;
      for (const prod of list) {
        rawProductsCount.count += 1;
        const itemId = String(prod.id || prod.item_id || '').trim();
        if (!itemId) continue;
        const shopeeUrl = shopId
          ? `https://shopee.co.th/product/${shopId}/${itemId}/`
          : `https://seller.shopee.co.th/portal/product/${itemId}`;
        const parentSku = String(prod.parent_sku || prod.sku || '').trim();
        const title = String(prod.name || '').trim();
        const imgUrl = normalizeImageUrl(prod.cover_image || (Array.isArray(prod.images) ? prod.images[0] : ''));
        const models = Array.isArray(prod.model_list || prod.models) ? (prod.model_list || prod.models) : [];
        if (models.length > 0) {
          for (const m of models) {
            const mSku = String(m.sku || '').trim() || parentSku || `SHOPEE-${itemId}`;
            collected.push({
              sku: mSku,
              parent_sku: parentSku,
              item_id: itemId,
              shop_id: shopId,
              shopee_url: shopeeUrl,
              name: title,
              variation_name: String(m.name || '').trim(),
              price: parsePrice(m.price ?? prod.price),
              image_url: imgUrl
            });
          }
        } else {
          collected.push({
            sku: parentSku || `SHOPEE-${itemId}`,
            parent_sku: parentSku,
            item_id: itemId,
            shop_id: shopId,
            shopee_url: shopeeUrl,
            name: title,
            variation_name: '',
            price: parsePrice(prod.price),
            image_url: imgUrl
          });
        }
      }
      if (list.length < pageSize) break;
      page += 1;
    }
  }

  return { shopId, productCount: rawProductsCount.count, items: collected, source: 'api' };
}

function findFullProductRow(linkEl, itemId) {
  // Climb up until we reach the full row containing BOTH this product AND its ฿ price column (without swallowing other products!)
  let cur = linkEl;
  let best = linkEl.closest('tr, [class*="product-list-row"], [class*="table-row"], .product-list-item, [class*="product-item"]') || linkEl.parentElement;
  for (let depth = 0; depth < 9 && cur && cur.parentElement; depth++) {
    const parent = cur.parentElement;
    if (parent.tagName === 'BODY' || parent.tagName === 'TABLE' || parent.tagName === 'TBODY') break;
    const prodLinks = Array.from(parent.querySelectorAll('a[href*="/portal/product/"]'));
    const uniqueIds = new Set(
      prodLinks.map(el => (el.getAttribute('href') || '').match(/\/portal\/product\/(\d{6,15})/)?.[1]).filter(Boolean)
    );
    if (uniqueIds.size > 1) break;
    best = parent;
    if (/฿\s*[\d,]+/.test(parent.innerText || '')) {
      // Found the row container that includes the price column!
      return parent;
    }
    cur = parent;
  }
  return best;
}

function scrapeVisibleDom(shopIdFallback) {
  const items = [];
  const seenIds = new Set();
  const links = Array.from(document.querySelectorAll('a[href*="/portal/product/"]'));
  for (const a of links) {
    const m = (a.getAttribute('href') || '').match(/\/portal\/product\/(\d{6,15})/);
    if (!m) continue;
    const itemId = m[1];
    if (seenIds.has(itemId)) continue;
    seenIds.add(itemId);
    const row = findFullProductRow(a, itemId);
    const txt = (row?.innerText || a.innerText || '').trim();
    const lines = txt.split('\n').map(x => x.trim()).filter(Boolean);
    const title = (a.innerText || lines[0] || `สินค้า Shopee #${itemId}`).trim();
    const allSkus = Array.from(new Set(
      (txt.match(/(?<![A-Za-z0-9])(?:KT-)?[A-Z]{1,3}\d{2,4}-[A-Za-z0-9\+\-_]+(?![A-Za-z0-9\+])/g) || []).map(s => s.trim())
    ));
    const fallbackSkuMatch = txt.match(/(?:SKU|รหัสสินค้า)\s*[:：]?\s*([A-Za-z0-9\-\_\+]+)/i);
    const skuList = allSkus.length > 0 ? allSkus : [fallbackSkuMatch ? fallbackSkuMatch[1].trim() : `SHOPEE-${itemId}`];
    // Extract all ฿ prices cleanly (from both visible text AND editable <input> price fields)
    const rawPriceTokens = txt.match(/฿\s*[\d,]+(?:\.\d+)?/g) || [];
    let priceList = rawPriceTokens.map(x => parseFloat(x.replace(/[฿,\s]/g, ''))).filter(n => Number.isFinite(n) && n > 0);
    if (priceList.length < skuList.length && row) {
      const inpPrices = Array.from(row.querySelectorAll('input'))
        .map(el => parseFloat(String(el.value || '').replace(/[฿,\s]/g, '')))
        .filter(n => Number.isFinite(n) && n >= 10 && n < 500000);
      if (inpPrices.length > priceList.length) priceList = inpPrices;
    }
    // If multiple SKUs exist, skip a leading range min/max pair if Shopee shows "฿min - ฿max" before per-variation prices
    let effectivePrices = priceList;
    if (skuList.length > 1 && /฿\s*[\d,]+\s*[-–~]\s*฿\s*[\d,]+/.test(txt) && priceList.length >= skuList.length + 2) {
      effectivePrices = priceList.slice(2);
    }
    const imgEl = row?.querySelector('img');
    const cleanDomImg = (imgEl?.src && imgEl.src.startsWith('http')) ? imgEl.src : '';
    const url = shopIdFallback
      ? `https://shopee.co.th/product/${shopIdFallback}/${itemId}/`
      : `https://seller.shopee.co.th/portal/product/${itemId}`;
    skuList.forEach((skuVal, idx) => {
      items.push({
        sku: skuVal,
        parent_sku: skuList[0],
        item_id: itemId,
        shop_id: shopIdFallback || '',
        shopee_url: url,
        name: title,
        variation_name: '',
        price: effectivePrices[idx] || effectivePrices[0] || 0,
        image_url: cleanDomImg
      });
    });
  }
  return { shopId: shopIdFallback || '', productCount: seenIds.size, items, source: 'dom' };
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg?.action === 'FETCH_SHOPEE_PRODUCTS') {
    (async () => {
      try {
        let res = await fetchViaShopeeApi();
        if (!res.items || res.items.length === 0) {
          res = scrapeVisibleDom(res.shopId);
        }
        // Deduplicate by sku + item_id
        const dedupMap = new Map();
        for (const it of res.items) {
          const key = `${it.sku}__${it.item_id}`;
          if (!dedupMap.has(key)) dedupMap.set(key, it);
        }
        const finalItems = Array.from(dedupMap.values());
        // Backfill any missing prices directly from Seller Centre product detail API
        const cds = getCookie('SPC_CDS') || '1';
        await fetchPricesFromDetailApi(finalItems, cds);
        sendResponse({
          ok: true,
          shopId: res.shopId,
          productCount: res.productCount || finalItems.length,
          skuCount: finalItems.length,
          source: res.source,
          items: finalItems
        });
      } catch (err) {
        sendResponse({ ok: false, error: String(err?.message || err) });
      }
    })();
    return true; // keep async channel open
  }
});
