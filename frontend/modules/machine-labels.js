/*
 * Modul «QR-Schildchen» für den LabManager: Schildchen für Maschinen auswählen, ansehen und drucken.
 * Keine eigene Seite, nur ein Dialog: LabModules.load('machine-labels').then(d => d.open([ids])).
 * Läuft unabhängig vom Inventar-Modul. Der QR-Code führt wie der im QR-Dialog auf die Gäste-App (/?m=<Token>).
 * Namensraum «MLabels», CSS-Präfix «ml-».
 */
const MLabels = (function () {
  'use strict';

  // «sheet» = vorgeschnittener A4-Bogen, sonst einzeln zum Ausschneiden. «off» = localStorage-Schlüssel des Versatzes
  // (je Bogenformat eigener Wert). «qr» = Kantenlänge des QR-Codes in mm, falls nicht die ganze Höhe.
  // l4773: Raster der baugleichen Grösse LP24/63 (labelplanet.co.uk), am echten Bogen noch nicht verifiziert.
  // avery: entspricht TEMPLATES.avery in modules/inventory.js (gemeinsamer Versatz); Korrekturen an beiden Stellen nachführen.
  const TEMPLATES = {
    l4773: { name: 'Klebebogen 63,5 × 33,9 mm (Avery L4773 u. a.)', sheet: true, layout: 'quer', off: 'ml_l4773_off',
             w: 63.5, h: 33.9, cols: 3, rows: 8, left: 7.25, top: 12.9, pitchX: 66, pitchY: 33.9, qr: 29 },
    avery: { name: 'Klebebogen 45,7 × 21,2 mm (Avery L4778, L6009)', sheet: true, layout: 'quer', off: 'inv_label_off',
             w: 45.7, h: 21.2, cols: 4, rows: 12, left: 9.85, top: 21.3, pitchX: 48.2, pitchY: 21.2 },
    quer:  { name: 'Zum Ausschneiden, quer · 60 × 30 mm', sheet: false, layout: 'quer', w: 60, h: 30 },
    hoch:  { name: 'Zum Ausschneiden, hoch · 45 × 62 mm', sheet: false, layout: 'hoch', w: 45, h: 62 },
  };
  const DEFAULT_COLOR = '#21344c';                       // Farbe des SpaceCaptain-Logos, wenn der Bereich keine hat
  // Ohne Smart Plug schaltet der Scan nichts ein, der Gast bestätigt dort nur die Sicherheitshinweise → eigener Text
  const CTA = {
    cta:  { key: 'ml_cta', def: 'Einschalten: hier scannen', label: 'Text bei Maschinen mit Smart Plug (leer = keiner)' },
    cta0: { key: 'ml_cta0', def: 'Vor Benutzung scannen', label: 'Text bei Maschinen ohne Smart Plug (leer = keiner)' },
  };
  const OLD_CTA = 'Scannen & loslegen';                  // früherer Standardtext: gilt nicht als eigene Eingabe
  const POWER = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3.2" stroke-linecap="round"><path d="M12 2.5v9M6.6 6.2a8 8 0 1 0 10.8 0"/></svg>';
  const MAX_COPIES = 50;
  const FONT = 'Arial, Helvetica, sans-serif';

  const LABEL_CSS = `
  .ml-lbl{box-sizing:border-box;background:#fff;color:#111;overflow:hidden;font-family:${FONT};width:var(--lw);height:var(--lh);break-inside:avoid;page-break-inside:avoid;-webkit-print-color-adjust:exact;print-color-adjust:exact}
  .ml-lbl *{box-sizing:border-box}
  .ml-lbl.free{border:.25mm solid #b8bec6;border-radius:2.5mm}
  .ml-lbl.sheet{position:absolute}
  .ml-lbl img{display:block;flex:none;width:var(--qr);height:var(--qr);image-rendering:pixelated}
  .ml-lbl .n{font-weight:700;line-height:1.12;overflow-wrap:anywhere;hyphens:auto}
  .ml-lbl .s{line-height:1.15;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .ml-lbl .cta{font-weight:700;line-height:1.15;white-space:nowrap;display:flex;align-items:center;gap:.25em}
  .ml-lbl .cta svg{flex:none;width:1em;height:1em}
  .ml-lbl.quer .cta svg{width:1.9em;height:1.9em}
  .ml-lbl .t{background:var(--cc);color:var(--ct)}
  .ml-lbl.quer{display:flex;align-items:center;gap:.8mm;padding:1.2mm}
  .ml-lbl.quer .t{flex:1;min-width:0;height:100%;padding:0 1.2mm;border-radius:1.5mm;display:flex;flex-direction:column;justify-content:center;gap:.6mm}
  .ml-lbl.hoch{display:flex;flex-direction:column;align-items:center;text-align:center}
  .ml-lbl.hoch .t{flex:1;min-height:0;width:100%;padding:1mm 2.5mm 0;display:flex;flex-direction:column;justify-content:center;gap:.6mm}
  .ml-lbl.hoch img{margin:1mm 0}
  .ml-lbl.hoch .cta{width:100%;justify-content:center;padding:1mm 1mm 1.9mm;background:var(--cc);color:var(--ct)}
  .ml-sheet{position:relative;width:210mm;height:297mm;background:#fff;overflow:hidden;break-after:page;page-break-after:always}
  .ml-free{display:flex;flex-wrap:wrap;gap:3mm;align-content:flex-start}
  .ml-cal{position:absolute;box-sizing:border-box;border:.2mm solid #000;font:2.6mm Arial,sans-serif;color:#000;padding:.6mm 1mm}
  `;
  const UI_CSS = `
  .ml-cols{display:flex;gap:20px;flex-wrap:wrap}
  .ml-left{flex:1 1 300px;min-width:0}.ml-right{flex:1 1 400px;min-width:0}
  .ml-list{border:1px solid var(--border);border-radius:6px;max-height:300px;overflow-y:auto;margin:8px 0 14px}
  .ml-row{display:flex;align-items:center;gap:10px;padding:7px 10px;border-bottom:1px solid var(--border)}
  .ml-row:last-child{border-bottom:0}
  .ml-row label{flex:1;min-width:0;display:flex;align-items:center;gap:10px;cursor:pointer}
  .ml-row .ml-name{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .ml-row input[type=checkbox]{width:auto;flex:none}
  .ml-row input[type=number]{width:62px;padding:3px 6px;flex:none}
  .ml-prev{max-height:56vh;overflow:hidden auto;background:var(--bg);border:1px solid var(--border);border-radius:6px;padding:12px}
  .ml-dim{color:var(--text-dim);font-size:14px;line-height:1.5}
  `;

  const $ = (id) => document.getElementById('ml-' + id);
  const lsGet = (k, d) => { try { const v = localStorage.getItem(k); return v === null ? d : v; } catch (e) { return d; } };
  const lsSet = (k, v) => { try { localStorage.setItem(k, v); } catch (e) { /* ohne Speicher weiter */ } };

  let machines = [], chosen = new Map();                 // Maschinen-ID → Anzahl
  let tplKey = lsGet('ml_tpl', 'l4773');
  if (!TEMPLATES[tplKey]) tplKey = 'l4773';
  const tpl = () => TEMPLATES[tplKey];
  const ctaStored = (c) => { const v = lsGet(c.key, c.def); return v === OLD_CTA ? c.def : v; };
  const hasPlug = (m) => !!m.plug_id || (!!m.plug_type && m.plug_type !== 'none');

  // ── Schildchen ──────────────────────────────────────────
  const qrSrc = (m) => `${location.origin}/api/qr/url-png?u=${encodeURIComponent(`${location.origin}/?m=${m.qr_token}`)}`;
  function colorOf(m) {
    const c = (cache.locations || []).find(l => l.name === m.location)?.color;
    return /^#[0-9a-f]{6}$/i.test(c || '') ? c : DEFAULT_COLOR;
  }
  // Schwarze oder weisse Schrift auf der Bereichsfarbe, je nachdem was besser lesbar ist (WCAG-Leuchtdichte)
  function textOn(hex) {
    const [r, g, b] = [1, 3, 5].map(i => { const v = parseInt(hex.slice(i, i + 2), 16) / 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.179 ? '#111' : '#fff';
  }
  const ctx = document.createElement('canvas').getContext('2d');
  function widthEm(text, bold) { ctx.font = `${bold ? 'bold ' : ''}100px ${FONT}`; return ctx.measureText(text).width / 100; }
  // «Prusa Mini - Hans» → zwei Zeilen ohne Strich, sonst eine
  const nameParts = (name) => String(name).split(/\s+[-–—]\s+/).map(x => x.trim()).filter(Boolean);
  // Grösste Schrift (mm), bei der alle Zeilen an Wortgrenzen umgebrochen in w × h passen. Wird sie dafür zu klein,
  // dürfen lange Wörter getrennt werden.
  function fitName(parts, w, h, max) {
    const rows = parts.map(p => p.split(/\s+/).map(x => widthEm(x, true))), space = widthEm(' ', true);
    const fits = (fs, split, maxLines) => {
      const line = w * 0.97 / fs;
      let lines = 0;
      for (const words of rows) {
        let cur = 0; lines++;
        for (const x of words) {
          const need = cur ? cur + space + x : x;
          if (need <= line) { cur = need; continue; }
          if (cur) lines++;
          if (x > line && !split) return false;
          const extra = Math.ceil(x * 1.1 / line) - 1;           // 1.1: Trennstriche und ungenaue Trennstellen
          lines += x > line ? extra : 0; cur = x > line ? line : x;
        }
      }
      return lines <= (maxLines || 99) && lines * fs * 1.12 <= h;
    };
    // lieber etwas kleiner, dafür jeder Namensteil auf einer Zeile
    if (parts.length > 1) for (let fs = max; fs >= max * 0.65; fs -= 0.1) if (fits(fs, false, parts.length)) return fs;
    for (let fs = max; fs >= 2.8; fs -= 0.1) if (fits(fs, false)) return fs;
    for (let fs = 2.8; fs > 1.8; fs -= 0.1) if (fits(fs, true)) return fs;
    return 1.8;
  }
  // Quer: Text auf zwei möglichst gleich lange Zeilen verteilt, damit er trotz schmalem Feld gross genug ist
  function splitCta(text) {
    const x = text.split(/\s+/), wide = (l) => Math.max(...l.map(s => widthEm(s, true)));
    let best = [text];
    for (let i = 1; i < x.length; i++) { const l = [x.slice(0, i).join(' '), x.slice(i).join(' ')]; if (wide(l) < wide(best)) best = l; }
    return { lines: best, em: wide(best) };
  }
  const fitLine = (text, w, max, bold) => Math.min(max, w * 0.97 / Math.max(widthEm(text, bold), 0.1));

  function labelHtml(m, t, style) {
    const cc = colorOf(m), plug = hasPlug(m), cta = $(plug ? 'cta' : 'cta0').value.trim();
    let sub = [m.manufacturer, m.model].filter(Boolean).join(' ');
    if (m.name.toLowerCase().includes(sub.toLowerCase())) sub = '';                // steht schon im Namen
    const parts = nameParts(m.name), hoch = t.layout === 'hoch';
    const qr = t.qr || (hoch ? t.w - 8 : t.h - 2.4);
    const w = hoch ? t.w - 5.5 : t.w - qr - 2.4 - 0.8 - 2.4;                 // Breite des Textblocks
    const subFs = sub ? Math.max(1.9, fitLine(sub, w, hoch ? 3 : t.h * 0.115, false)) : 0;
    const two = splitCta(cta), ctaRows = hoch ? 1 : two.lines.length;           // Breite des Symbols: hoch 1.25 em, quer 2.15 em
    const ctaFs = !cta ? 0 : hoch ? Math.min(3.6, (t.w - 4) * 0.97 / (widthEm(cta, true) + (plug ? 1.25 : 0)))
      : Math.min(t.h * 0.125, w * 0.97 / (two.em + (plug ? 2.15 : 0)));
    const h = hoch ? t.h - 2 - qr - 1.5 - (cta ? ctaFs * 1.15 + 3.4 : 0) - (sub ? subFs * 1.15 + 0.6 : 0)
                   : t.h - 3 - (sub ? subFs * 1.15 + 0.6 : 0) - (cta ? ctaFs * 1.15 * ctaRows + 1.2 : 0);
    const name = `<div class="n" style="font-size:${fitName(parts, w, h, hoch ? 5.2 : t.h * 0.2).toFixed(2)}mm">${parts.map(escHtml).join('<br>')}</div>`;
    const subHtml = sub ? `<div class="s" style="font-size:${subFs.toFixed(2)}mm">${escHtml(sub)}</div>` : '';
    const ctaHtml = cta ? `<div class="cta" style="font-size:${ctaFs.toFixed(2)}mm">${plug ? POWER : ''}<span>${(hoch ? [cta] : two.lines).map(escHtml).join('<br>')}</span></div>` : '';
    const img = `<img src="${escHtml(qrSrc(m))}" alt="">`;
    return `<div lang="de" class="ml-lbl ${t.layout} ${t.sheet ? 'sheet' : 'free'}" style="--lw:${t.w}mm;--lh:${t.h}mm;--qr:${qr}mm;--cc:${cc};--ct:${textOn(cc)};${style || ''}">${hoch
      ? `${img}<div class="t">${name}${subHtml}</div>${ctaHtml}`
      : `${img}<div class="t">${name}${subHtml}${ctaHtml}</div>`}</div>`;
  }

  // ── Bogen ───────────────────────────────────────────────
  const num = (id, d) => { const v = parseFloat($(id).value); return isNaN(v) ? d : v; };
  function slotStyle(t, slot) {
    const x = t.left + (slot % t.cols) * t.pitchX + num('offx', 0), y = t.top + Math.floor(slot / t.cols) * t.pitchY + num('offy', 0);
    return `left:${x.toFixed(2)}mm;top:${y.toFixed(2)}mm;`;
  }
  function sheets(items, t) {
    const per = t.cols * t.rows, pages = [];
    let slot = Math.min(Math.max(1, Math.round(num('start', 1))), per) - 1, cur = '';
    for (const m of items) {
      if (slot >= per) { pages.push(cur); cur = ''; slot = 0; }
      cur += labelHtml(m, t, slotStyle(t, slot++));
    }
    pages.push(cur);
    return pages.map(p => `<div class="ml-sheet">${p}</div>`);
  }
  // jede gewählte Maschine so oft wie angegeben, in der Reihenfolge der Liste
  const items = () => machines.flatMap(m => Array(chosen.get(m.id) || 0).fill(m));

  // ── Dialog ──────────────────────────────────────────────
  async function open(ids) {
    if (!document.getElementById('ml-css')) {
      const s = document.createElement('style');
      s.id = 'ml-css'; s.textContent = LABEL_CSS + UI_CSS;
      document.head.appendChild(s);
    }
    const fresh = await GET('/machines');                // frisch laden: ein neu generierter QR-Code muss stimmen
    if (!fresh) return;
    machines = fresh.filter(m => m.qr_token).sort((a, b) => a.name.localeCompare(b.name, 'de'));
    if (!machines.length) { showToast('Noch keine Maschinen vorhanden', 'error'); return; }
    chosen = new Map(machines.filter(m => !ids || ids.includes(m.id)).map(m => [m.id, 1]));
    openModal('QR-Schildchen drucken', `
      <div class="ml-cols">
        <div class="ml-left">
          <div style="display:flex;align-items:center;gap:8px"><span class="form-label" style="margin:0;flex:1">Maschinen</span>
            <button class="btn btn-ghost btn-sm" onclick="MLabels.all(true)">Alle</button>
            <button class="btn btn-ghost btn-sm" onclick="MLabels.all(false)">Keine</button></div>
          <div class="ml-list" id="ml-list"></div>
          <div class="form-group"><label class="form-label" for="ml-tpl">Format</label>
            <select class="form-input" id="ml-tpl" onchange="MLabels.setTemplate()">${Object.entries(TEMPLATES).map(([k, t]) => `<option value="${k}"${k === tplKey ? ' selected' : ''}>${escHtml(t.name)}</option>`).join('')}</select></div>
          ${Object.entries(CTA).map(([id, c]) => `<div class="form-group"><label class="form-label" for="ml-${id}">${c.label}</label>
            <input class="form-input" id="ml-${id}" maxlength="40" value="${escHtml(ctaStored(c))}" oninput="MLabels.changed()"></div>`).join('')}
          <div id="ml-sheetopts">
            <div style="display:flex;gap:10px">
              <div class="form-group" style="flex:1"><label class="form-label" for="ml-start" title="Für angebrochene Bögen: das erste freie Etikett">Beginnen bei Nr.</label><input class="form-input" type="number" id="ml-start" min="1" value="1" onchange="MLabels.changed()"></div>
              <div class="form-group" style="flex:1"><label class="form-label" for="ml-offx">Versatz X (mm)</label><input class="form-input" type="number" step="0.1" id="ml-offx" value="0" onchange="MLabels.changed()"></div>
              <div class="form-group" style="flex:1"><label class="form-label" for="ml-offy">Versatz Y (mm)</label><input class="form-input" type="number" step="0.1" id="ml-offy" value="0" onchange="MLabels.changed()"></div>
            </div>
            <button class="btn btn-ghost btn-sm" onclick="MLabels.calibrate()" title="Raster auf normales Papier drucken und gegen das Licht über einen Etikettenbogen halten">📐 Testbogen</button>
          </div>
        </div>
        <div class="ml-right"><div class="form-label">Vorschau</div><div class="ml-prev" id="ml-prev"></div>
          <div class="ml-dim" style="margin-top:8px">Im Druckdialog: Papier <b>A4</b>, Skalierung <b>100 %</b>, Kopf- und Fusszeilen <b>aus</b>. Danach kurz mit dem Handy scannen, ob der Code gut lesbar ist.</div></div>
      </div>`, print, 'Drucken', null, 'input', 960);
    renderList();
    setTemplate();
  }
  function renderList() {
    $('list').innerHTML = machines.map(m => `<div class="ml-row">
      <label><input type="checkbox" ${chosen.has(m.id) ? 'checked' : ''} onchange="MLabels.toggle(${m.id},this.checked)"><span class="ml-name" title="${escHtml(m.name)}">${escHtml(m.name)}</span></label>
      <input class="form-input" type="number" min="1" max="${MAX_COPIES}" value="${chosen.get(m.id) || 1}" title="Anzahl" aria-label="Anzahl für ${escHtml(m.name)}" onchange="MLabels.copies(${m.id},this.value)">
    </div>`).join('');
  }
  function toggle(id, on) { if (on) chosen.set(id, 1); else chosen.delete(id); renderList(); preview(); }
  function copies(id, v) { chosen.set(id, Math.min(MAX_COPIES, Math.max(1, parseInt(v, 10) || 1))); renderList(); preview(); }
  function all(on) { chosen = new Map(on ? machines.map(m => [m.id, chosen.get(m.id) || 1]) : []); renderList(); preview(); }
  // Format gewechselt: dessen gespeicherten Versatz einsetzen
  function setTemplate() {
    tplKey = $('tpl').value;
    lsSet('ml_tpl', tplKey);
    const t = tpl();
    $('sheetopts').style.display = t.sheet ? '' : 'none';
    if (t.sheet) {
      $('start').value = 1; $('start').max = t.cols * t.rows;
      $('offx').value = lsGet(t.off + 'x', '0'); $('offy').value = lsGet(t.off + 'y', '0');
    }
    preview();
  }
  function changed() {
    const t = tpl();
    for (const [id, c] of Object.entries(CTA)) lsSet(c.key, $(id).value);
    if (t.sheet) { lsSet(t.off + 'x', $('offx').value); lsSet(t.off + 'y', $('offy').value); }
    preview();
  }
  function preview() {
    const t = tpl(), list = items(), box = $('prev'), btn = document.querySelector('#modal-footer .btn-primary');
    btn.textContent = list.length ? `🖨️ ${list.length} Schildchen drucken` : 'Drucken';
    btn.disabled = !list.length;
    if (!list.length) { box.innerHTML = '<div class="ml-dim">Links mindestens eine Maschine wählen.</div>'; return; }
    if (!t.sheet) { box.innerHTML = `<div class="ml-free">${list.map(m => labelHtml(m, t)).join('')}</div>`; return; }
    const sc = Math.max(0.3, Math.min(1, (box.clientWidth - 26) / 793.7));                 // 210 mm = 793.7 px
    const z = Math.min(2, (box.clientWidth - 26) / (t.w * 3.7795));                        // erstes Schildchen vergrössert
    box.innerHTML = `<div style="width:${t.w * z}mm;height:${t.h * z}mm;margin:0 auto 14px;border-radius:6px;overflow:hidden"><div style="position:relative;transform:scale(${z});transform-origin:0 0">${labelHtml(list[0], t, 'left:0;top:0;')}</div></div>` + sheets(list, t).map((p, i, a) => `<div class="ml-dim">Bogen ${i + 1} von ${a.length}</div>
      <div style="width:${210 * sc}mm;height:${297 * sc}mm;overflow:hidden;margin-bottom:12px"><div style="transform:scale(${sc});transform-origin:0 0">${p}</div></div>`).join('');
  }

  // ── Druck in einem unsichtbaren iframe (eigenes @page, der LabManager bleibt unberührt) ──
  function printFrame(body, page) {
    const f = document.createElement('iframe');
    f.style.cssText = 'position:fixed;right:0;bottom:0;width:0;height:0;border:0;visibility:hidden';
    document.body.appendChild(f);
    const d = f.contentDocument;
    d.open();
    d.write(`<!doctype html><html lang="de"><head><meta charset="utf-8"><title>QR-Schildchen</title><style>html,body{margin:0;padding:0;background:#fff}${LABEL_CSS}@page{${page}}</style></head><body>${body}</body></html>`);
    d.close();
    const imgs = [...d.images];
    Promise.all(imgs.map(i => i.complete ? 0 : new Promise(r => { i.onload = i.onerror = r; }))).then(() => {
      if (imgs.some(i => !i.naturalWidth)) { f.remove(); showToast('QR-Codes konnten nicht geladen werden, bitte nochmals versuchen', 'error'); return; }
      f.contentWindow.focus();
      f.contentWindow.print();
      setTimeout(() => f.remove(), 120000);
    });
  }
  function print() {
    const t = tpl(), list = items();
    if (!list.length) return;
    if (t.sheet) printFrame(sheets(list, t).join(''), 'size:A4;margin:0');
    else printFrame(`<div class="ml-free">${list.map(m => labelHtml(m, t)).join('')}</div>`, 'size:A4;margin:10mm');
  }
  function calibrate() {
    const t = tpl();
    printFrame(`<div class="ml-sheet">${Array.from({ length: t.cols * t.rows }, (_, i) => `<div class="ml-cal" style="${slotStyle(t, i)}width:${t.w}mm;height:${t.h}mm"><b>${i + 1}</b><br>${t.w} × ${t.h} mm</div>`).join('')}</div>`, 'size:A4;margin:0');
  }

  LabModules.register('machine-labels', { open });
  return { toggle, copies, all, setTemplate, changed, calibrate };
})();
