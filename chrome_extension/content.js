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

function findFullProductCard(linkEl) {
  // Climb to the HIGHEST ancestor that still contains ONLY this 1 product link
  // (so it includes BOTH the parent header row AND all child variation SKU sub-rows!)
  let cur = linkEl;
  let best = linkEl.closest('tr, [class*="product-list-row"], [class*="product-list-item"], [class*="table-row"]') || linkEl.parentElement;
  for (let depth = 0; depth < 12 && cur && cur.parentElement; depth++) {
    const parent = cur.parentElement;
    if (!parent || parent.tagName === 'BODY' || parent.tagName === 'HTML') break;
    const prodLinks = Array.from(parent.querySelectorAll('a[href*="/portal/product/"]'));
    const uniqueIds = new Set(
      prodLinks.map(el => (el.getAttribute('href') || '').match(/\/portal\/product\/(\d{6,15})/)?.[1]).filter(Boolean)
    );
    if (uniqueIds.size > 1) break;
    // Also stop if parent holds multiple distinct "รหัสสินค้า:" blocks
    const idMatches = (parent.innerText || '').match(/รหัสสินค้า\s*[:：]\s*\d{6,15}/g) || [];
    if (idMatches.length > 1) break;
    best = parent;
    cur = parent;
  }
  return best;
}

function findVariationSubRow(skuNode, cardRoot) {
  // Climb from a text/element node containing "เลข SKU:" up to its variation row containing its own ฿ price
  let cur = skuNode;
  let best = skuNode;
  for (let depth = 0; depth < 8 && cur && cur !== cardRoot; depth++) {
    const txt = cur.innerText || '';
    const skuCount = (txt.match(/เลข\s*SKU\s*[:：]/gi) || []).length;
    if (skuCount > 1) break;
    best = cur;
    if (/฿\s*[\d,]+/.test(txt)) return cur;
    cur = cur.parentElement;
  }
  return best;
}

async function expandAllHiddenSkus() {
  // Auto-click Shopee's "ดู SKU อื่น (X SKU)" / "View More" buttons so collapsed variations appear in DOM
  const btns = Array.from(document.querySelectorAll('button, a, div, span')).filter(el => {
    const t = (el.innerText || '').trim();
    return el.children.length <= 2 && (/^ดู\s*SKU\s*อื่น/i.test(t) || /^View\s*More/i.test(t) || /^แสดงเพิ่ม/i.test(t));
  });
  if (btns.length === 0) return;
  for (const b of btns) {
    try { b.click(); } catch (e) {}
  }
  await new Promise(r => setTimeout(r, 450));
}

async function scrapeVisibleDom(shopIdFallback) {
  await expandAllHiddenSkus();
  const items = [];
  const seenIds = new Set();
  const links = Array.from(document.querySelectorAll('a[href*="/portal/product/"]'));

  for (const a of links) {
    const m = (a.getAttribute('href') || '').match(/\/portal\/product\/(\d{6,15})/);
    if (!m) continue;
    const itemId = m[1];
    if (seenIds.has(itemId)) continue;
    seenIds.add(itemId);

    const card = findFullProductCard(a);
    const cardTxt = (card?.innerText || a.innerText || '').trim();
    const lines = cardTxt.split('\n').map(x => x.trim()).filter(Boolean);
    const title = (a.innerText || lines[0] || `สินค้า Shopee #${itemId}`).trim();
    const url = shopIdFallback
      ? `https://shopee.co.th/product/${shopIdFallback}/${itemId}/`
      : `https://seller.shopee.co.th/portal/product/${itemId}`;
    const imgEl = card?.querySelector('img');
    const cleanDomImg = (imgEl?.src && imgEl.src.startsWith('http')) ? imgEl.src : '';

    // 1. Check if this product card has child variation sub-rows ("เลข SKU: ...")
    const subSkuEls = Array.from(card?.querySelectorAll('*') || []).filter(el => {
      if (el.children.length > 0) return false;
      return /เลข\s*SKU\s*[:：]\s*\S+/i.test((el.textContent || '').trim());
    });

    if (subSkuEls.length > 0) {
      const seenSubSkus = new Set();
      for (const skuEl of subSkuEls) {
        const skuMatch = (skuEl.textContent || '').match(/เลข\s*SKU\s*[:：]\s*([A-Za-z0-9\-\_\+\.\/]+)/i);
        if (!skuMatch) continue;
        const subSku = skuMatch[1].trim();
        if (!subSku || seenSubSkus.has(subSku)) continue;
        seenSubSkus.add(subSku);

        const subRow = findVariationSubRow(skuEl.parentElement || skuEl, card);
        const subTxt = (subRow?.innerText || '').trim();
        const subLines = subTxt.split('\n').map(x => x.trim()).filter(Boolean);
        // Variation name is typically the line right before "เลข SKU:"
        let varName = '';
        const skuLineIdx = subLines.findIndex(l => /เลข\s*SKU\s*[:：]/i.test(l));
        if (skuLineIdx > 0) {
          const cand = subLines[skuLineIdx - 1];
          if (cand && !/Standard|เชื่อม|Model ID|฿/i.test(cand)) varName = cand;
        }
        // Exact variation price inside this sub-row
        let subPrice = 0;
        const pMatch = subTxt.match(/฿\s*([\d,]+(?:\.\d+)?)/);
        if (pMatch) {
          subPrice = parseFloat(pMatch[1].replace(/,/g, '')) || 0;
        } else if (subRow) {
          const inp = Array.from(subRow.querySelectorAll('input'))
            .map(el => parseFloat(String(el.value || '').replace(/[฿,\s]/g, '')))
            .find(n => Number.isFinite(n) && n >= 10 && n < 500000);
          if (inp) subPrice = inp;
        }

        items.push({
          sku: subSku,
          parent_sku: subSku,
          item_id: itemId,
          shop_id: shopIdFallback || '',
          shopee_url: url,
          name: title,
          variation_name: varName,
          price: subPrice,
          image_url: cleanDomImg
        });
      }
      continue;
    }

    // 2. Single-SKU product (no child variations): extract Parent SKU (strip PARENT_ prefix) + single price
    const parentSkuMatch = cardTxt.match(/Parent\s*SKU\s*[:：]\s*([A-Za-z0-9\-\_\+\.\/]+)/i);
    let singleSku = '';
    if (parentSkuMatch) {
      singleSku = parentSkuMatch[1].trim().replace(/^PARENT_/i, '');
    } else {
      const ktwMatch = cardTxt.match(/(?<![A-Za-z0-9])(?:KT-)?[A-Z]{1,3}\d{2,4}-[A-Za-z0-9\+\-_]+(?![A-Za-z0-9\+])/);
      singleSku = ktwMatch ? ktwMatch[0].trim() : `SHOPEE-${itemId}`;
    }

    let singlePrice = 0;
    const pMatch = cardTxt.match(/฿\s*([\d,]+(?:\.\d+)?)/);
    if (pMatch) {
      singlePrice = parseFloat(pMatch[1].replace(/,/g, '')) || 0;
    } else if (card) {
      const inp = Array.from(card.querySelectorAll('input'))
        .map(el => parseFloat(String(el.value || '').replace(/[฿,\s]/g, '')))
        .find(n => Number.isFinite(n) && n >= 10 && n < 500000);
      if (inp) singlePrice = inp;
    }

    items.push({
      sku: singleSku,
      parent_sku: singleSku,
      item_id: itemId,
      shop_id: shopIdFallback || '',
      shopee_url: url,
      name: title,
      variation_name: '',
      price: singlePrice,
      image_url: cleanDomImg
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
          res = await scrapeVisibleDom(res.shopId);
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
