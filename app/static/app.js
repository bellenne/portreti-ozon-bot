// ---------- Чаты ----------
function initChats() {
  const box = document.getElementById('messages');
  const list = document.getElementById('chat-list');
  if (list) setInterval(refreshList, 8000);
  if (!box) return;
  const chatId = box.dataset.chat;
  let state = null;
  const lastId = () => {
    const items = box.querySelectorAll('[data-id]');
    return items.length ? items[items.length - 1].dataset.id : 0;
  };
  const scrollDown = () => { box.scrollTop = box.scrollHeight; };
  scrollDown();
  box.querySelectorAll('img').forEach(img => img.addEventListener('load', scrollDown, { once: true }));

  async function poll() {
    try {
      const r = await fetch(`/chats/${chatId}/_messages?after=${lastId()}`, { headers: { 'x-requested-with': 'fetch' } });
      if (r.status === 401) return location.reload();
      const html = await r.text();
      const newState = r.headers.get('X-Chat-State');
      if (html.trim()) {
        const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 150;
        box.insertAdjacentHTML('beforeend', html);
        if (nearBottom) scrollDown();
      }
      if (state !== null && newState !== state && !composerBusy()) return location.reload();
      state = newState;
    } catch (e) { /* сеть — попробуем позже */ }
  }
  setInterval(poll, 4000);
  poll();

  function composerBusy() {
    return [...document.querySelectorAll('.composer textarea')].some(t => t.value.trim()) ||
           [...document.querySelectorAll('.composer input[type=file]')].some(f => f.files.length);
  }

  document.querySelectorAll('form.composer').forEach(form => {
    const ta = form.querySelector('textarea');
    const fileInput = form.querySelector('input[type=file]');
    const fileBtn = form.querySelector('.file-btn');
    fileInput.addEventListener('change', () => {
      fileBtn.classList.toggle('has-file', fileInput.files.length > 0);
      fileBtn.title = [...fileInput.files].map(f => f.name).join(', ') || 'Прикрепить файл';
    });
    ta.addEventListener('keydown', e => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) form.requestSubmit(); });
    form.addEventListener('submit', async e => {
      e.preventDefault();
      const btn = form.querySelector('button:not([type=button])');
      btn.disabled = true;
      try {
        const r = await fetch(form.dataset.url, { method: 'POST', body: new FormData(form), headers: { 'x-requested-with': 'fetch' } });
        const data = await r.json().catch(() => ({}));
        if (!r.ok || data.ok === false) alert('Ошибка: ' + (data.error || r.status));
        ta.value = ''; fileInput.value = ''; fileBtn.classList.remove('has-file');
        await poll();
        scrollDown();
      } finally { btn.disabled = false; }
    });
  });
}

async function refreshList() {
  const list = document.getElementById('chat-list');
  if (!list) return;
  const p = new URLSearchParams({ f: list.dataset.f, q: list.dataset.q, active: list.dataset.active });
  try {
    const r = await fetch('/chats/_list?' + p, { headers: { 'x-requested-with': 'fetch' } });
    if (r.ok) { const top = list.scrollTop; list.innerHTML = await r.text(); list.scrollTop = top; }
  } catch (e) { }
}

// ---------- Настройки ----------
function initSettings() {
  document.querySelectorAll('[data-test]').forEach(btn => btn.addEventListener('click', async () => {
    const out = btn.parentElement.querySelector('.test-result');
    out.textContent = 'Проверяю… (сначала сохраните изменения)';
    out.className = 'test-result';
    btn.disabled = true;
    try {
      const r = await fetch(btn.dataset.test, { method: 'POST', headers: { 'x-requested-with': 'fetch' } });
      const d = await r.json();
      out.textContent = (d.ok ? '✓ ' : '✕ ') + d.message;
      out.classList.add(d.ok ? 'ok-text' : 'err');
    } catch (e) { out.textContent = '✕ ' + e; out.classList.add('err'); }
    btn.disabled = false;
  }));

  const table = document.getElementById('fields');
  if (!table) return;
  const tbody = table.querySelector('tbody');
  table.addEventListener('click', e => { if (e.target.matches('[data-del-row]')) e.target.closest('tr').remove(); });
  document.getElementById('add-field').addEventListener('click', () => {
    tbody.insertAdjacentHTML('beforeend', `<tr>
      <td><input name="f_key" pattern="[a-z0-9_]+" required placeholder="size"></td>
      <td><input name="f_label" required placeholder="Размер"></td>
      <td><input name="f_question" placeholder="Какой размер портрета нужен?"></td>
      <td><input type="checkbox" name="f_required"></td>
      <td><button type="button" class="link" data-del-row>✕</button></td></tr>`);
  });
  // чекбоксы «обязательное» отправляют номер строки
  document.getElementById('bot-form').addEventListener('submit', () => {
    tbody.querySelectorAll('tr').forEach((tr, i) => { tr.querySelector('[name=f_required]').value = i; });
  });
}
