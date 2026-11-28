const DEFAULT_SERVER = 'https://megatool-yrho.onrender.com';

let state = {
  serverUrl: DEFAULT_SERVER,
  token: '',
  userEmail: '',
  shops: {},
  selectedShopId: 'shop_1',
  fetchedItems: []
};

const $ = (id) => document.getElementById(id);

function showStatus(msg, type = 'info') {
  const el = $('statusBox');
  el.textContent = msg;
  el.className = `status ${type}`;
  el.classList.remove('hidden');
}

async function saveStorage() {
  await chrome.storage.local.set({
    megatool_server: state.serverUrl,
    megatool_token: state.token,
    megatool_email: state.userEmail,
    megatool_shop_id: state.selectedShopId
  });
}

async function loadStorage() {
  const data = await chrome.storage.local.get([
    'megatool_server', 'megatool_token', 'megatool_email', 'megatool_shop_id'
  ]);
  state.serverUrl = (data.megatool_server || DEFAULT_SERVER).replace(/\/+$/, '');
  state.token = data.megatool_token || '';
  state.userEmail = data.megatool_email || 'jackfookbace@gmail.com';
  state.selectedShopId = data.megatool_shop_id || 'shop_1';
  $('serverUrl').value = state.serverUrl;
  $('emailInput').value = state.userEmail;
}

async function loadShops() {
  try {
    const r = await fetch(`${state.serverUrl}/api/shops`, {
      headers: state.token ? { 'Authorization': `Bearer ${state.token}` } : {}
    });
    if (!r.ok) throw new Error('โหลดรายชื่อร้านไม่ได้');
    const j = await r.json();
    state.shops = j.shops || {};
    const sel = $('shopSelect');
    sel.innerHTML = '';
    const entries = Object.entries(state.shops);
    if (entries.length === 0) {
      sel.innerHTML = '<option value="shop_1">MEGATOOL (shop_1)</option><option value="shop_2">BIGPOWER TOOLS (shop_2)</option>';
    } else {
      for (const [sid, shop] of entries) {
        const opt = document.createElement('option');
        opt.value = sid;
        opt.textContent = `${shop.name || sid} (${sid})`;
        if (sid === state.selectedShopId) opt.selected = true;
        sel.appendChild(opt);
      }
    }
  } catch (e) {
    $('shopSelect').innerHTML = '<option value="shop_1">MEGATOOL (shop_1)</option><option value="shop_2">BIGPOWER TOOLS (shop_2)</option>';
  }
}

function updateAuthUI() {
  const loggedIn = Boolean(state.token);
  $('loginForm').classList.toggle('hidden', loggedIn);
  $('loggedInBar').classList.toggle('hidden', !loggedIn);
  $('logoutBtn').classList.toggle('hidden', !loggedIn);
  if (loggedIn) {
    $('loggedInText').textContent = `✓ เชื่อมต่อแล้ว (${state.userEmail}) → ${state.serverUrl}`;
    loadShops();
  }
  updateSyncButton();
}

function updateSyncButton() {
  const checkedCount = document.querySelectorAll('.prod-chk:checked').length;
  $('syncBtn').disabled = !(state.token && checkedCount > 0);
  $('syncBtn').textContent = checkedCount > 0
    ? `🚀 ส่งลิงก์ที่เลือก (${checkedCount} SKU) เข้าเว็บเรา`
    : '🚀 ส่งลิงก์ที่เลือกเข้าเว็บเรา';
}

$('loginBtn').addEventListener('click', async () => {
  const server = $('serverUrl').value.trim().replace(/\/+$/, '');
  const email = $('emailInput').value.trim();
  const password = $('passwordInput').value;
  if (!server || !email || !password) {
    showStatus('กรุณากรอก Server URL, อีเมล และรหัสผ่านให้ครบครับ', 'err');
    return;
  }
  $('loginBtn').disabled = true;
  showStatus('กำลังเข้าสู่ระบบ MEGATOOL Hub...', 'info');
  try {
    const r = await fetch(`${server}/api/login`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email, password, remember_me: true })
    });
    const j = await r.json();
    if (!r.ok || !j.token) {
      throw new Error(j.detail || 'อีเมลหรือรหัสผ่านไม่ถูกต้อง');
    }
    state.serverUrl = server;
    state.token = j.token;
    state.userEmail = email;
    await saveStorage();
    updateAuthUI();
    showStatus('เข้าสู่ระบบสำเร็จ! พร้อมดึงรายการสินค้าจาก Shopee แล้วครับ', 'ok');
  } catch (err) {
    showStatus('เข้าสู่ระบบไม่สำเร็จ: ' + err.message, 'err');
  } finally {
    $('loginBtn').disabled = false;
  }
});

$('logoutBtn').addEventListener('click', async () => {
  state.token = '';
  await saveStorage();
  updateAuthUI();
  showStatus('ออกจากระบบแล้ว', 'info');
});

$('shopSelect').addEventListener('change', async (e) => {
  state.selectedShopId = e.target.value;
  await saveStorage();
});

$('fetchBtn').addEventListener('click', async () => {
  $('fetchBtn').disabled = true;
  showStatus('กำลังดึงรายการสินค้าทั้งหมดจากหน้า Shopee Seller Centre...', 'info');
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab?.id || !String(tab.url || '').includes('seller.shopee.co.th')) {
      showStatus('กรุณาเปิดหน้า https://seller.shopee.co.th (สินค้าของฉัน) ในแท็บปัจจุบันก่อนแล้วกดปุ่มนี้อีกครั้งครับ', 'err');
      $('fetchBtn').disabled = false;
      return;
    }

    // Ensure content script is injected even if tab was opened before extension install
    try {
      await chrome.scripting.executeScript({ target: { tabId: tab.id }, files: ['content.js'] });
    } catch (e) {}

    const res = await chrome.tabs.sendMessage(tab.id, { action: 'FETCH_SHOPEE_PRODUCTS' });
    if (!res?.ok) {
      throw new Error(res?.error || 'ไม่สามารถอ่านข้อมูลจากหน้า Shopee ได้');
    }

    state.fetchedItems = res.items || [];
    $('kpiProducts').textContent = String(res.productCount || 0);
    $('kpiSkus').textContent = String(state.fetchedItems.length);
    $('summaryBox').classList.remove('hidden');

    const listEl = $('productList');
    if (state.fetchedItems.length === 0) {
      listEl.innerHTML = '<div style="padding:12px;text-align:center;color:#64748B;">ไม่พบสินค้าที่ขายอยู่ในหน้านี้ กรุณาเปิดเมนู <b>สินค้าของฉัน → ขายอยู่</b> แล้วกดดึงใหม่อีกครั้งครับ</div>';
      showStatus('ไม่พบรายการสินค้า กรุณาเปิดหน้า "สินค้าของฉัน" บน Shopee Seller Centre แล้วลองใหม่ครับ', 'err');
    } else {
      listEl.innerHTML = state.fetchedItems.map((it, idx) => `
        <div class="item">
          <input type="checkbox" class="prod-chk" data-idx="${idx}" checked />
          <div style="min-width:0;flex:1;">
            <div class="item-sku">${it.sku} ${it.price ? `• ฿${Number(it.price).toLocaleString()}` : ''}</div>
            <div class="item-name">${it.name || ''}${it.variation_name ? ` (${it.variation_name})` : ''}</div>
            <a class="item-url" href="${it.shopee_url}" target="_blank">${it.shopee_url}</a>
          </div>
        </div>
      `).join('');

      document.querySelectorAll('.prod-chk').forEach(chk => {
        chk.addEventListener('change', updateSyncButton);
      });
      showStatus(`ดึงสำเร็จ! พบสินค้าขายอยู่บน Shopee ${res.productCount} รายการ (${state.fetchedItems.length} SKU) — กดส่งเข้าเว็บเราได้เลยครับ`, 'ok');
    }
    updateSyncButton();
  } catch (err) {
    showStatus('เกิดข้อผิดพลาด: ' + err.message, 'err');
  } finally {
    $('fetchBtn').disabled = false;
  }
});

$('syncBtn').addEventListener('click', async () => {
  if (!state.token) {
    showStatus('กรุณาเข้าสู่ระบบ MEGATOOL Hub ด้านบนก่อนครับ', 'err');
    return;
  }
  const selected = [];
  document.querySelectorAll('.prod-chk:checked').forEach(chk => {
    const it = state.fetchedItems[Number(chk.dataset.idx)];
    if (it) selected.push(it);
  });
  if (selected.length === 0) return;

  const shopId = $('shopSelect').value || state.selectedShopId || 'shop_1';
  const replaceAll = Boolean($('replaceAllChk')?.checked);
  $('syncBtn').disabled = true;
  showStatus(
    replaceAll
      ? `กำลังล้างรายการเก่าและแนบลิงก์ใหม่ ${selected.length} SKU เข้าร้าน ${shopId}...`
      : `กำลังส่ง ${selected.length} SKU พร้อมลิงก์ Shopee เข้าร้าน ${shopId}...`,
    'info'
  );
  try {
    const r = await fetch(`${state.serverUrl}/api/listed/bulk-attach`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${state.token}`
      },
      body: JSON.stringify({
        shop_id: shopId,
        replace_all: replaceAll,
        items: selected.map(it => ({
          sku: it.sku,
          shopee_url: it.shopee_url,
          name: it.name || it.sku,
          price: Number(it.price || 0),
          image_url: it.image_url || '',
          variation_name: it.variation_name || '',
          shop_id: shopId
        }))
      })
    });
    const j = await r.json();
    if (!r.ok || !j.success) {
      throw new Error(j.detail || 'เซิร์ฟเวอร์ตอบกลับผิดพลาด');
    }
    const clearedTxt = replaceAll ? `ล้างของเก่า ${j.cleared_count || 0} รายการ + ` : '';
    showStatus(`🎉 ${clearedTxt}แนบลิงก์ใหม่สำเร็จ ${j.saved_count} รายการ! กดรีเฟรชหน้าเว็บ MEGATOOL Hub เพื่อดูได้เลยครับ`, 'ok');
  } catch (err) {
    showStatus('ส่งข้อมูลไม่สำเร็จ: ' + err.message, 'err');
  } finally {
    updateSyncButton();
  }
});

$('clearOnlyBtn').addEventListener('click', async () => {
  if (!state.token) {
    showStatus('กรุณาเข้าสู่ระบบ MEGATOOL Hub ด้านบนก่อนครับ', 'err');
    return;
  }
  const shopId = $('shopSelect').value || state.selectedShopId || 'shop_1';
  if (!confirm(`ยืนยันล้างรายการ "ขายอยู่บน Shopee" ทั้งหมดของร้าน ${shopId} ออกก่อน?`)) return;
  $('clearOnlyBtn').disabled = true;
  showStatus(`กำลังล้างรายการเก่าของร้าน ${shopId}...`, 'info');
  try {
    const r = await fetch(`${state.serverUrl}/api/listed-all?shop_id=${encodeURIComponent(shopId)}`, {
      method: 'DELETE',
      headers: { 'Authorization': `Bearer ${state.token}` }
    });
    const j = await r.json();
    if (!r.ok || !j.success) throw new Error(j.detail || 'ล้างรายการไม่สำเร็จ');
    showStatus(`🗑️ ล้างรายการเก่าออกแล้ว ${j.removed_count} รายการ! ตอนนี้กดส่งลิงก์ใหม่เข้าเว็บได้เลยครับ`, 'ok');
  } catch (err) {
    showStatus('ล้างรายการไม่สำเร็จ: ' + err.message, 'err');
  } finally {
    $('clearOnlyBtn').disabled = false;
  }
});

$('openWebBtn').addEventListener('click', () => {
  chrome.tabs.create({ url: state.serverUrl });
});

(async () => {
  await loadStorage();
  updateAuthUI();
})();
