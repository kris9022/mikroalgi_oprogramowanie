"""
dashboard.py - wykresy na żywo dla program_pomiary.py (ten plik trzymaj w tym samym folderze).
 
JAK TO DZIAŁA
    * Program pomiarowy po każdym pomiarze (domyślnie co 1 s) wywołuje LiveBuffer.add(...).
      Dane lądują w tablicy w pamięci (ostatnie HISTORY_ROWS pomiarów). Nic nie jest czytane
      z CSV, a po zamknięciu programu wszystko znika.
    * dashboard.start(...) uruchamia mały serwer HTTP w osobnym wątku. Otwierasz w przeglądarce
      http://127.0.0.1:8050 i strona co 2 s pobiera świeże dane i rysuje wykresy.
    * Przycisk "Sterowanie" pozwala zmieniać gamerules. Działa tylko z tego komputera
      (z telefonu w sieci widać wykresy, ale nie da się niczym sterować).
    * Przycisk "Pasy" nad każdym wykresem pokazuje na nim, kiedy wybrane gniazdka były włączone
      (np. dozownik NaOH na wykresie pH). Wybór zapisuje dashboard_pasy.json.
    * Kliknięcie kolorowego kwadracika w legendzie wykresu albo na liście "Pasy" zmienia kolor linii lub pasa
      (zapis w dashboard_kolory.json; usunięcie pliku przywraca kolory domyślne).
    * Ołówek ✎ przy nazwie w panelu zmienia wyświetlaną nazwę (zapis w dashboard_nazwy.json obok tego pliku;
      pusta nazwa przywraca domyślną).
    * Każdy wykres to jeden czujnik. Nad wykresem wybierasz jednostkę albo "wszystkie naraz"
      (wtedy każda jednostka ma własną skalę, więc porównujesz kształt przebiegów).
    * Dłuższe okna (np. 24 h) są dla przejrzystości uśredniane w paczki (max ok. 1500 punktów na wykres).
"""
import json
import math
import os
import re
import threading
import warnings
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
 
import numpy as np
 
 
class LiveBuffer:
    """Bufor kołowy w pamięci: kolumna 0 = czas (sekundy epoch), kolejne = kanały pomiarowe."""
 
    def __init__(self, names, rows):
        self.names = list(names)
        self.rows = rows
        self.data = np.full((rows, len(self.names) + 1), np.nan)
        self.head = 0       # gdzie trafi następny wiersz
        self.count = 0      # ile wierszy jest zapisanych (maksymalnie rows)
        self.total = 0      # ile wierszy dodano od startu (do stabilnego łączenia w paczki)
        self.lock = threading.Lock()
 
    def add(self, t, values):
        """Dodaje jeden pomiar. Brak wartości (None lub "") zapisuje jako NaN (przerwa na wykresie)."""
        if len(values) != len(self.names):
            raise ValueError(f"oczekiwano {len(self.names)} wartości, jest {len(values)}")
        row = [t]
        for v in values:
            try:
                row.append(float("nan") if v is None or v == "" else float(v))
            except (TypeError, ValueError):
                row.append(float("nan"))
        with self.lock:
            self.data[self.head] = row
            self.head = (self.head + 1) % self.rows
            self.count = min(self.count + 1, self.rows)
            self.total += 1
 
    def snapshot(self, now, window_s, max_points):
        """Dane z ostatnich window_s sekund (0 = wszystko), zredukowane do max_points punktów."""
        with self.lock:
            if self.count == 0:
                return {"now": now, "t": [], "series": {n: [] for n in self.names}}
            if self.count < self.rows:
                ordered = self.data[:self.count].copy()
            else:
                ordered = np.concatenate((self.data[self.head:], self.data[:self.head]))
            total = self.total
 
        t_all = ordered[:, 0]
        start = 0 if window_s <= 0 else int(np.searchsorted(t_all, now - window_s))
        sel = ordered[start:]
        n = len(sel)
        if n == 0:
            return {"now": now, "t": [], "series": {nm: [] for nm in self.names}}
 
        if n > max_points:
            k = math.ceil(n / max_points)
            abs_start = total - n                # numer pierwszego wiersza od startu programu
            pad_front = abs_start % k            # paczki zaczepione do numeru wiersza: wykres się nie "trzęsie"
            pad_back = (-(pad_front + n)) % k
            padded = np.vstack((np.full((pad_front, sel.shape[1]), np.nan), sel,
                                np.full((pad_back, sel.shape[1]), np.nan)))
            blocks = padded.reshape(-1, k, sel.shape[1])
            with np.errstate(all="ignore"), warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                sel = np.nanmean(blocks, axis=1)
 
        sel = np.round(sel, 4)
        out = sel.astype(object)
        out[np.isnan(sel)] = None
        cols = out.T.tolist()
        return {"now": now, "t": [round(x, 2) for x in sel[:, 0].tolist()],
                "series": {name: cols[i + 1] for i, name in enumerate(self.names)}}
 
 
# nazwy i opisy gamerules w okienku "Sterowanie": nazwa -> (grupa, tytuł, opis)
GAMERULE_INFO = {
    "gamerule_target_temp": ("Temperatura", "Temperatura docelowa [°C]", "Termostat sam włącza i wyłącza grzałkę."),
    "gamerule_do_measurements": ("Pomiary", "Pomiary", "Wyłączone = nic nie jest mierzone ani zapisywane."),
    "gamerule_do_terminal_measure": ("Pomiary", "Pomiary w terminalu", "Wypisuje każdy pomiar w oknie programu."),
    "gamerule_measure_interval": ("Pomiary", "Co ile sekund pomiar", "Minimum 1 s."),
    "gamerule_save_interval": ("Pomiary", "Co ile sekund zapis do CSV", "Średnia z tego czasu to jeden wiersz."),
}
PAGE = r'''<!doctype html>
<html lang="pl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Bioreaktor na żywo</title>
<style>
:root{--bg:#fff;--fg:#1d2433;--muted:#667085;--grid:#e5e8ee;--card:#f7f8fa}
@media (prefers-color-scheme:dark){:root{--bg:#10141c;--fg:#e6e9f0;--muted:#98a2b3;--grid:#262c38;--card:#171c26}}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.4 system-ui,sans-serif}
header{position:sticky;top:0;z-index:5;background:var(--bg);border-bottom:1px solid var(--grid);
 padding:10px 16px;display:flex;flex-wrap:wrap;gap:10px 14px;align-items:center}
h1{font-size:16px;margin:0 6px 0 0}
label{color:var(--muted);font-size:13px}
select,button{font:inherit;color:var(--fg);background:var(--card);border:1px solid var(--grid);border-radius:6px;padding:4px 8px}
#status{color:var(--muted);margin-left:auto;font-size:13px}
main{padding:12px 16px;display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(min(100%,520px),1fr))}
.panel{background:var(--card);border:1px solid var(--grid);border-radius:10px;padding:8px 10px;min-width:0}
.head{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:6px;margin:0 0 4px}
.panel h2{font-size:14px;margin:0}
.head select{font-size:12px;padding:2px 6px}
.tools{display:flex;gap:6px;align-items:center;position:relative}
details.bands summary{list-style:none;cursor:pointer;user-select:none;font-size:12px;background:var(--card);border:1px solid var(--grid);border-radius:6px;padding:2px 8px}
details.bands summary::-webkit-details-marker{display:none}
details.bands .pop{position:absolute;right:0;top:100%;margin-top:4px;z-index:8;background:var(--bg);border:1px solid var(--grid);border-radius:8px;padding:6px 10px;min-width:220px;box-shadow:0 2px 8px #0003}
.sw[data-key]{cursor:pointer;outline:1px solid var(--grid)}
.pop label{display:flex;align-items:center;gap:4px;padding:2px 0;color:var(--fg);font-size:13px;white-space:nowrap}
.legend{display:flex;flex-wrap:wrap;gap:2px 12px;color:var(--muted);font-size:12px;margin-bottom:2px;min-height:17px}
.legend b{color:var(--fg);font-weight:600}
.sw{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px;vertical-align:-1px}
canvas{width:100%;height:190px;display:block}
#tip{position:fixed;pointer-events:none;display:none;background:var(--bg);color:var(--fg);border:1px solid var(--grid);
 border-radius:6px;padding:6px 8px;font-size:12px;box-shadow:0 2px 8px #0003;z-index:10;white-space:nowrap}
#ctrl{display:none;flex-basis:100%;box-sizing:border-box;max-height:60vh;overflow-y:auto;overscroll-behavior:contain;background:var(--card);border:1px solid var(--grid);border-radius:10px;padding:10px 12px}
#ctrl h3{font-size:13px;margin:10px 0 4px;color:var(--muted)}
.rules{display:grid;gap:8px;grid-template-columns:repeat(auto-fill,minmax(min(100%,300px),1fr))}
.rule{display:flex;justify-content:space-between;align-items:center;gap:10px;border:1px solid var(--grid);border-radius:8px;padding:8px 10px;background:var(--bg)}
.rule b{display:block}.rule small{display:block;color:var(--muted)}.rule code{font-size:11px;color:var(--muted)}
.rule .act{display:flex;gap:4px;flex-shrink:0}.rule input{width:64px;font:inherit;color:var(--fg);background:var(--card);border:1px solid var(--grid);border-radius:6px;padding:3px 6px}
.edit{border:none!important;background:none!important;padding:0 0 0 6px!important;cursor:pointer;color:var(--muted);font-size:12px}
.rule b input{font:inherit;font-weight:600;width:100%;box-sizing:border-box;color:var(--fg);background:var(--card);border:1px solid var(--grid);border-radius:6px;padding:1px 4px}
button.on{background:#2f9e44;border-color:#2f9e44;color:#fff}
#msg{margin-top:8px;font-size:13px;min-height:18px}
</style></head><body>
<header>
 <h1>Bioreaktor na żywo</h1>
 <label>Zakres <select id="win">
  <option value="300">5 min</option><option value="900">15 min</option>
  <option value="3600" selected>1 godzina</option><option value="21600">6 godzin</option>
  <option value="86400">24 godziny</option><option value="0">od startu programu</option></select></label>
 <label>Wygładzanie <select id="smooth">
  <option value="0">brak (surowy sygnał)</option><option value="10" selected>10 s</option>
  <option value="60">1 min</option><option value="300">5 min</option></select></label>
 <button id="pause">Wstrzymaj</button>
 <button id="ctrlBtn" hidden>Sterowanie ▾</button>
 <span id="status">łączenie…</span>
 <div id="ctrl"><div id="groups"></div><div id="msg"></div></div>
</header>
<main></main><div id="tip"></div>
<script>
const $=s=>document.querySelector(s);
const css=n=>getComputedStyle(document.documentElement).getPropertyValue(n).trim();
let cfg=null,data=null,paused=false,win=3600,smooth=10,hover=null,gap=5;
const panels=[];
 
async function init(){
  cfg=await (await fetch('/config')).json();
  document.title=cfg.title; $('h1').textContent=cfg.title;
  for(const p of cfg.panels){
    const el=document.createElement('section'); el.className='panel';
    el.innerHTML='<div class="head"><h2></h2><div class="tools"></div></div><div class="legend"></div><canvas></canvas>';
    el.querySelector('h2').textContent=p.title;
    $('main').appendChild(el);
    const modes=p.modes||[{label:'',series:p.series}];
    const obj={def:p,el,modes,sel:0,canvas:el.querySelector('canvas'),legend:el.querySelector('.legend')};
    if(modes.length>1) addPicker(obj,el.querySelector('.tools'));
    obj.canvas.addEventListener('mousemove',e=>{hover={panel:obj,x:e.offsetX,cx:e.clientX,cy:e.clientY};draw();});
    obj.canvas.addEventListener('mouseleave',()=>{hover=null;$('#tip').style.display='none';draw();});
    obj.legend.addEventListener('click',e=>{const sw=e.target.closest('.sw[data-key]'); if(sw) pickColor(sw.dataset.key,sw.dataset.color,e);});
    panels.push(obj);
  }
  $('#win').onchange=e=>{win=+e.target.value;refresh(true);};
  $('#smooth').onchange=e=>{smooth=+e.target.value;prepare();draw(true);};
  $('#pause').onclick=e=>{paused=!paused;e.target.textContent=paused?'Wznów':'Wstrzymaj';if(!paused)refresh(true);};
  window.addEventListener('resize',()=>draw());
  loadBands(); setInterval(loadBands,10000);
  document.addEventListener('click',e=>{for(const m of document.querySelectorAll('details.bands[open]')) if(!m.contains(e.target)) m.open=false;});
  initControl();
  await refresh(true); setInterval(()=>refresh(false),2000);
}
 
// ---- pasy: stan gniazdek na wykresach ----
let bandInfo=null;
const colorOf=s=>(bandInfo&&bandInfo.colors&&bandInfo.colors[s.key])||s.color;
const picker=document.createElement('input'); picker.type='color';
picker.style.cssText='position:fixed;left:-100px;top:0;opacity:0;width:1px;height:1px';
document.body.appendChild(picker);
let pickKey=null;
function pickColor(key,current,e){
  if(!bandInfo||!bandInfo.editable) return;
  e.preventDefault(); e.stopPropagation();
  pickKey=key; picker.value=current; picker.click();
}
picker.oninput=()=>{if(pickKey) setColor(pickKey,picker.value,false);};
picker.onchange=()=>{if(pickKey) setColor(pickKey,picker.value,true);};
async function setColor(key,color,persist){
  bandInfo.colors[key]=color;
  const s=bandInfo.sockets.find(x=>x.key===key); if(s) s.color=color;
  for(const i of document.querySelectorAll('.pop i.sw[data-key="'+key+'"]')){i.style.background=color;i.dataset.color=color;}
  applyBands(); draw(true);
  if(persist){try{await fetch('/colors',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({key,color})});}catch(e){}}
}
async function loadBands(){
  try{const r=await fetch('/bands'); if(!r.ok) return; bandInfo=await r.json();}catch(e){return;}
  applyBands();
  if(!document.querySelector('details.bands[open]')) renderBandMenus();
  draw(true);
}
function applyBands(){
  for(const p of panels)
    p.bands=(bandInfo.selected[p.def.title]||[]).map(n=>bandInfo.sockets.find(s=>s.n===n)).filter(Boolean)
      .map(s=>({key:s.key,label:s.title,color:s.color}));
}
function renderBandMenus(){
  for(const p of panels){
    if(!p.menu){
      p.menu=document.createElement('details'); p.menu.className='bands';
      p.menu.innerHTML='<summary></summary><div class="pop"></div>';
      p.el.querySelector('.tools').prepend(p.menu);
    }
    const chosen=new Set(bandInfo.selected[p.def.title]||[]);
    p.menu.querySelector('summary').textContent='Pasy'+(chosen.size?` (${chosen.size})`:'');
    const pop=p.menu.querySelector('.pop'); pop.textContent='';
    for(const s of bandInfo.sockets){
      const l=document.createElement('label'), c=document.createElement('input'), sw=document.createElement('i');
      c.type='checkbox'; c.checked=chosen.has(s.n); c.disabled=!bandInfo.editable; c.onchange=()=>saveBands(p);
      sw.className='sw'; sw.style.background=s.color; sw.dataset.key=s.key; sw.dataset.color=s.color;
      sw.title='Kliknij, aby zmienić kolor'; sw.onclick=e=>pickColor(s.key,s.color,e);
      l.append(c,sw,document.createTextNode(' '+s.title)); pop.appendChild(l);
    }
  }
}
async function saveBands(p){
  const list=[...p.menu.querySelectorAll('.pop input')].map((c,i)=>c.checked?bandInfo.sockets[i].n:null).filter(n=>n!==null);
  bandInfo.selected[p.def.title]=list; applyBands(); draw(true);
  p.menu.querySelector('summary').textContent='Pasy'+(list.length?` (${list.length})`:'');
  try{await fetch('/bands',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({panel:p.def.title,sockets:list})});}catch(e){}
}
 
// ---- sterowanie gamerules ----
const widgets={};
async function initControl(){
  let info;
  try{const r=await fetch('/gamerules'); if(!r.ok) return; info=await r.json();}catch(e){return;}
  const grids={};
  for(const g of info.rules){
    if(!grids[g.group]){
      const h=document.createElement('h3'); h.textContent=g.group;
      grids[g.group]=document.createElement('div'); grids[g.group].className='rules';
      $('#groups').append(h,grids[g.group]);
    }
    const el=document.createElement('div'); el.className='rule';
    el.innerHTML='<div><b><span class="t"></span><button class="edit" title="Zmień nazwę">✎</button></b><small></small><code></code></div><div class="act"></div>';
    el.querySelector('small').textContent=g.desc;
    el.querySelector('code').textContent='/'+g.name;
    const act=el.querySelector('.act'), w={};
    w.titleEl=el.querySelector('.t'); w.titleEl.textContent=g.title; w.def=g.default_title;
    el.querySelector('.edit').onclick=()=>editTitle(g.name);
    const button=(text,fn)=>{const b=document.createElement('button');b.textContent=text;b.onclick=fn;act.appendChild(b);return b;};
    if(typeof g.value==='boolean'){
      w.button=button('',()=>{
        send(g.name,String(!w.value));});
    }else{
      w.input=document.createElement('input'); w.input.inputMode='decimal'; act.appendChild(w.input);
      const ok=()=>{const v=w.input.value.trim().replace(',','.'); if(v){w.input.blur();send(g.name,v);}};
      w.input.onkeydown=e=>{if(e.key==='Enter') ok();};
      button('Ustaw',ok);
      if(g.name==='gamerule_target_temp') button('Wyłącz',()=>send(g.name,'off'));
    }
    widgets[g.name]=w; show(g.name,g.value); grids[g.group].appendChild(el);
  }
  $('#ctrlBtn').hidden=false;
  $('#ctrlBtn').onclick=()=>{const o=$('#ctrl').style.display!=='block';$('#ctrl').style.display=o?'block':'none';
    $('#ctrlBtn').textContent=o?'Sterowanie ▴':'Sterowanie ▾'; if(o) syncControl(); draw();};
  setInterval(()=>{if($('#ctrl').style.display==='block') syncControl();},2000);
}
function show(name,value){
  const w=widgets[name]; if(!w) return; w.value=value;
  if(w.button){w.button.textContent=value?'Włączone':'Wyłączone';w.button.classList.toggle('on',value);}
  else if(document.activeElement!==w.input){w.input.value=value??'';w.input.placeholder=value==null?'off':'';}
}
async function syncControl(){
  try{const r=await fetch('/gamerules'); for(const g of (await r.json()).rules){show(g.name,g.value);const w=widgets[g.name];
    if(w){w.def=g.default_title;if(!w.editing)w.titleEl.textContent=g.title;}}}
  catch(e){$('#msg').textContent='brak połączenia z programem pomiarowym';}
}
function editTitle(name){
  const w=widgets[name]; if(!w||w.editing) return; w.editing=true;
  const inp=document.createElement('input'); inp.value=w.titleEl.textContent; inp.maxLength=60;
  w.titleEl.replaceWith(inp); inp.focus(); inp.select();
  let done=false;
  const finish=async save=>{
    if(done) return; done=true;
    const text=inp.value.trim();
    inp.replaceWith(w.titleEl); w.editing=false;
    if(save&&(text||w.def)!==w.titleEl.textContent){
      w.titleEl.textContent=text||w.def;
      try{await fetch('/names',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({name,title:text===w.def?'':text})});}catch(e){}
    }
    syncControl();
  };
  inp.onkeydown=e=>{if(e.key==='Enter') finish(true); else if(e.key==='Escape') finish(false);};
  inp.onblur=()=>finish(true);
}
async function send(name,value){
  try{
    const r=await fetch('/gamerules',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name,value})});
    const a=await r.json(); $('#msg').textContent=a.messages.filter(m=>!m.includes(' set to ')).join(' · ');
  }catch(e){$('#msg').textContent='nie udało się wysłać komendy';}
  await syncControl();
}
 
// małe okienko nad wykresem; wybór zapamiętuje przeglądarka
function addPicker(p,head){
  const sel=document.createElement('select');
  p.modes.forEach((m,i)=>sel.add(new Option(m.label,i)));
  sel.add(new Option('wszystkie naraz','all'));
  const store='panel:'+p.def.title;
  try{const v=localStorage.getItem(store); if(v!==null&&[...sel.options].some(o=>o.value===v)) sel.value=v;}catch(e){}
  const pick=()=>sel.value==='all'?'all':+sel.value;
  p.sel=pick();
  sel.onchange=()=>{p.sel=pick();try{localStorage.setItem(store,sel.value);}catch(e){} draw(true);};
  head.appendChild(sel);
}
const groups=p=>p.sel==='all'?p.modes:[p.modes[p.sel]];
// wartości serii; "from" + "mul"/"add" = jednostka przeliczana z innego kanału
function values(s){
  const y=data.sm[s.from||s.key]; if(!y) return null;
  if(s.mul==null&&s.add==null) return y;
  return y.map(v=>v==null?null:v*(s.mul??1)+(s.add??0));
}
 
async function refresh(force){
  if(paused&&!force) return;
  const pts=Math.min(1500,Math.max(300,Math.round(panels[0].canvas.clientWidth*1.5)));
  try{
    const r=await fetch(`/data?window=${win}&points=${pts}`);
    if(!r.ok) throw new Error(r.status);
    data=await r.json();
  }catch(e){ $('#status').textContent='brak połączenia z programem pomiarowym'; return; }
  prepare(); draw(true);
}
 
function smoothed(t,y,w){
  if(w<=0) return y;
  const n=t.length,out=new Array(n).fill(null),ps=new Float64Array(n+1),pc=new Int32Array(n+1);
  for(let i=0;i<n;i++){const v=y[i];ps[i+1]=ps[i]+(v==null?0:v);pc[i+1]=pc[i]+(v==null?0:1);}
  let lo=0,hi=0;
  for(let i=0;i<n;i++){
    while(t[lo]<t[i]-w/2) lo++;
    while(hi<n&&t[hi]<=t[i]+w/2) hi++;
    const c=pc[hi]-pc[lo];
    out[i]=(y[i]==null||c===0)?null:(ps[hi]-ps[lo])/c;
  }
  return out;
}
 
function prepare(){
  if(!data) return;
  data.sm={};
  for(const k in data.series) data.sm[k]=smoothed(data.t,data.series[k],smooth);
  const d=[]; for(let i=1;i<data.t.length;i++) d.push(data.t[i]-data.t[i-1]);
  d.sort((a,b)=>a-b);
  gap=d.length?Math.max(5,5*d[Math.floor(d.length/2)]):5;
}
 
function niceTicks(lo,hi,n){
  const raw=(hi-lo)/n,mag=Math.pow(10,Math.floor(Math.log10(raw))),f=raw/mag;
  const step=(f<1.5?1:f<3?2:f<7?5:10)*mag,out=[];
  for(let v=Math.ceil(lo/step)*step;v<=hi+1e-9;v+=step) out.push(+v.toFixed(10));
  return {ticks:out,dec:Math.max(0,Math.ceil(-Math.log10(step)-1e-9))};
}
const pad2=n=>String(n).padStart(2,'0');
function fmtTime(t,sec){const d=new Date(t*1000);return pad2(d.getHours())+':'+pad2(d.getMinutes())+(sec?':'+pad2(d.getSeconds()):'');}
const STEPS=[1,2,5,10,15,30,60,120,300,600,900,1800,3600,7200,10800,21600,43200,86400];
 
function draw(legend){
  if(!data) return;
  const n=data.t.length,now=data.now;
  const xmax=now,xmin=win>0?now-win:(n?data.t[0]:now-60);
  for(const p of panels) drawPanel(p,xmin,xmax,legend);
  const age=n?Math.max(0,now-data.t[n-1]):null;
  $('#status').textContent=n?`ostatni pomiar ${age<90?Math.round(age)+' s':Math.round(age/60)+' min'} temu${paused?' · WSTRZYMANO':''}`:'czekam na pierwszy pomiar…';
}
 
function drawPanel(p,xmin,xmax,legend){
  const c=p.canvas,dpr=window.devicePixelRatio||1,W=c.clientWidth,H=c.clientHeight;
  if(c.width!==Math.round(W*dpr)||c.height!==Math.round(H*dpr)){c.width=Math.round(W*dpr);c.height=Math.round(H*dpr);}
  const g=c.getContext('2d'); g.setTransform(dpr,0,0,dpr,0,0); g.clearRect(0,0,W,H);
  const L=50,R=10,T=6,B=20,pw=W-L-R,ph=H-T-B,t=data.t;
  const fg=css('--fg'),muted=css('--muted'),grid=css('--grid');
  g.font='11px system-ui,sans-serif';
  if(legend) updateLegend(p);
  // każda grupa (jednostka) ma własną skalę
  const single=p.sel!=='all'||p.modes.length===1, lines=[];
  for(const m of groups(p)){
    const ys=m.series.map(values);
    let lo=Infinity,hi=-Infinity;
    for(const y of ys){ if(!y) continue;
      for(let i=0;i<t.length;i++){ if(t[i]<xmin) continue; const v=y[i]; if(v!=null){if(v<lo)lo=v;if(v>hi)hi=v;} } }
    if(!isFinite(lo)) continue;
    if(single){
      lo=Math.min(0,lo); hi=Math.max(0,hi);          // oś Y zawsze obejmuje 0
      if(hi-lo<1e-9) hi=lo+1;                        // same zera: pokaż 0-1
      else{const d=(hi-lo)*0.1; hi+=d; if(lo<0) lo-=d;}  // margines tylko u góry (dół zostaje na 0)
    }else{                                           // porównanie: od minimum do maksimum
      const d=hi-lo<1e-9?0.5:(hi-lo)*0.1; lo-=d; hi+=d;
    }
    const Y=v=>T+(1-(v-lo)/(hi-lo))*ph;
    m.series.forEach((s,j)=>{if(ys[j]) lines.push({s,y:ys[j],Y,lo,hi});});
  }
  if(!lines.length){ g.fillStyle=muted; g.fillText('brak danych w tym zakresie',L+10,T+24); return; }
  const X=v=>L+(v-xmin)/(xmax-xmin)*pw;
 
  // siatka Y (przy porównaniu bez liczb, bo skale są różne)
  g.textAlign='right'; g.textBaseline='middle';
  const hline=y=>{g.strokeStyle=grid;g.lineWidth=1;g.beginPath();g.moveTo(L,y);g.lineTo(L+pw,y);g.stroke();};
  if(single){
    const {lo,hi,Y}=lines[0], nt=niceTicks(lo,hi,4);
    for(const v of nt.ticks){hline(Y(v)); g.fillStyle=muted; g.fillText(v.toFixed(nt.dec),L-6,Y(v));}
  }else{
    for(let i=0;i<=4;i++) hline(T+ph*i/4);
    g.fillStyle=muted; g.fillText('max',L-6,T+6); g.fillText('min',L-6,T+ph-6);
  }
  // oś X
  const span=xmax-xmin; let step=STEPS[STEPS.length-1];
  for(const s of STEPS){ if(span/s<=pw/90){step=s;break;} }
  const off=-new Date(xmin*1000).getTimezoneOffset()*60; g.textAlign='center'; g.textBaseline='top';
  for(let v=Math.ceil((xmin+off)/step)*step-off; v<=xmax; v+=step){
    const x=X(v); g.strokeStyle=grid; g.beginPath(); g.moveTo(x,T); g.lineTo(x,T+ph); g.stroke();
    g.fillStyle=muted; g.fillText(fmtTime(v,step<60),x,T+ph+4);
  }
  g.save(); g.beginPath(); g.rect(L,T,pw,ph); g.clip();
  // pasy (np. światło włączone)
  for(const b of (p.bands||[])){
    const y=data.series[b.key]; if(!y) continue; g.fillStyle=b.color+'30'; let run=null;
    for(let i=0;i<t.length;i++){
      const on=y[i]!=null&&y[i]>0.5, broke=i>0&&t[i]-t[i-1]>gap;
      if(broke&&run!==null){g.fillRect(run,T,Math.max(1,X(t[i-1])-run),ph);run=null;}
      const x0=(i===0||broke)?X(t[i]):X((t[i-1]+t[i])/2);
      if(on&&run===null) run=x0;
      if(!on&&run!==null){g.fillRect(run,T,Math.max(1,x0-run),ph);run=null;}
    }
    if(run!==null) g.fillRect(run,T,Math.max(1,X(t[t.length-1])-run),ph);
  }
  // linie
  g.lineWidth=1.6; g.lineJoin='round';
  for(const {s,y,Y} of lines){
    g.strokeStyle=colorOf(s); g.beginPath(); let pen=false;
    for(let i=0;i<t.length;i++){
      const v=y[i];
      if(v==null||(i>0&&t[i]-t[i-1]>gap)) pen=false;
      if(v==null) continue;
      if(!pen){g.moveTo(X(t[i]),Y(v));pen=true;} else g.lineTo(X(t[i]),Y(v));
    }
    g.stroke();
  }
  g.restore();
  // kursor
  if(hover&&hover.panel===p&&t.length){
    const tx=xmin+(hover.x-L)/pw*(xmax-xmin);
    let a=0,b=t.length-1; while(a<b){const m=(a+b)>>1; if(t[m]<tx)a=m+1; else b=m;}
    if(a>0&&Math.abs(t[a-1]-tx)<Math.abs(t[a]-tx)) a--;
    const x=X(t[a]);
    if(x>=L&&x<=L+pw){
      g.strokeStyle=fg; g.globalAlpha=.4; g.beginPath(); g.moveTo(x,T); g.lineTo(x,T+ph); g.stroke(); g.globalAlpha=1;
      let html='<b>'+fmtTime(t[a],true)+'</b>';
      for(const {s,y} of lines){const v=y[a];
        html+=`<br><span class="sw" style="background:${colorOf(s)}"></span>${s.label}: ${v==null?'–':v.toFixed(s.dec??2)} ${s.unit||''}`;}
      const tip=$('#tip'); tip.innerHTML=html; tip.style.display='block';
      tip.style.left=Math.min(hover.cx+14,innerWidth-tip.offsetWidth-8)+'px'; tip.style.top=(hover.cy+14)+'px';
    } else $('#tip').style.display='none';
  }
}
 
function updateLegend(p){
  const parts=[];
  for(const s of groups(p).flatMap(m=>m.series)){
    const y=values(s)||[]; let v=null; for(let i=y.length-1;i>=0;i--) if(y[i]!=null){v=y[i];break;}
    parts.push(`<span><i class="sw" data-key="${s.key}" data-color="${colorOf(s)}" title="Kliknij, aby zmienić kolor" style="background:${colorOf(s)}"></i>${s.label} <b>${v==null?'–':v.toFixed(s.dec??2)}</b> ${s.unit||''}</span>`);
  }
  for(const b of (p.bands||[])) parts.push(`<span><i class="sw" data-key="${b.key}" data-color="${b.color}" title="Kliknij, aby zmienić kolor" style="background:${b.color}66"></i>${b.label}</span>`);
  p.legend.innerHTML=parts.join('');
}
init();
</script></body></html>
'''
 
 
def start(buffer, panels, host="127.0.0.1", port=8050, title="Bioreaktor na żywo", control=None, sockets=None, default_colors=None):
    """Uruchamia serwer HTTP z wykresami w osobnym wątku. Zwraca serwer albo None, gdy port jest zajęty.
    control = (funkcja zwracająca {gamerule: wartość}, funkcja wykonująca komendę, opcjonalnie {gamerule: opis})
    włącza sterowanie. default_colors = {"socketN": "#rrggbb"} to domyślne kolory pasów, sockets = {numer gniazdka: opis} (kanały "socketN" w buforze) włącza wybór pasów."""
    config_json = json.dumps({"title": title, "panels": panels}).encode("utf-8")
 
    names_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard_nazwy.json")
    names_lock = threading.Lock()
    try:
        with open(names_file, encoding="utf-8") as f:
            names = {str(k): str(v) for k, v in json.load(f).items()}
    except (OSError, ValueError, AttributeError):
        names = {}
 
    def save_names():
        try:
            with open(names_file, "w", encoding="utf-8") as f:
                json.dump(names, f, ensure_ascii=False, indent=1)
        except OSError as e:
            print(f"Dashboard: nie mogę zapisać nazw ({e})")
 
    sockets_info = dict(sockets or {})
    palette = ["#1c7ed6", "#1098ad", "#2f9e44", "#ae3ec9", "#868e96", "#c2255c", "#7048e8", "#5c940d"]
    bands_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard_pasy.json")
    try:
        with open(bands_file, encoding="utf-8") as f:
            saved_bands = {str(k): [int(n) for n in v] for k, v in json.load(f).items()}
    except (OSError, ValueError, AttributeError, TypeError):
        saved_bands = {}
    panel_titles = [p["title"] for p in panels]
 
    default_colors = dict(default_colors or {})
    colors_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard_kolory.json")
    try:
        with open(colors_file, encoding="utf-8") as f:
            colors = {str(k): str(v).lower() for k, v in json.load(f).items() if re.fullmatch(r"#[0-9a-fA-F]{6}", str(v))}
    except (OSError, ValueError, AttributeError):
        colors = {}
    series_keys = {s["key"] for p in panels for m in (p.get("modes") or [{"series": p.get("series", [])}])
                   for s in m["series"]}
 
    def socket_title(number):
        extra = sockets_info.get(number)
        return names.get(f"gamerule_socket{number}") or f"Gniazdko {number}" + (f": {extra}" if extra else "")
 
    def selected_bands(panel):
        chosen = saved_bands.get(panel["title"], panel.get("bands", []))
        return [n for n in chosen if n in sockets_info]
 
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):       # bez wypisywania każdego zapytania w terminalu
            pass
 
        def _send(self, code, ctype, body):
            try:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            except OSError:                 # przeglądarka zamknęła połączenie
                pass
 
        def _json(self, code, data):
            self._send(code, "application/json", json.dumps(data).encode("utf-8"))
 
        def _may_control(self):
            # tylko ten komputer; sprawdzenie Host chroni przed obcymi stronami podszywającymi się pod localhost
            host_name = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            return (control is not None and self.client_address[0] == "127.0.0.1"
                    and host_name in ("127.0.0.1", "localhost"))
 
        def do_POST(self):
            origin = self.headers.get("Origin")
            if (self.path not in ("/gamerules", "/names", "/bands", "/colors") or not self._may_control()
                    or self.headers.get("Content-Type") != "application/json"
                    or (origin and origin != "http://" + self.headers.get("Host"))):
                self._json(403, {"messages": ["sterowanie niedozwolone"]})
                return
            if self.path == "/colors":
                try:
                    length = int(self.headers.get("Content-Length", 0))
                    req = json.loads(self.rfile.read(min(length, 1000)))
                    key, color = str(req["key"]), str(req["color"])
                    socket_key = key.startswith("socket") and key[6:].isdigit() and int(key[6:]) in sockets_info
                    if not (key in series_keys or socket_key) or (color and not re.fullmatch(r"#[0-9a-fA-F]{6}", color)):
                        raise ValueError
                except (ValueError, KeyError, TypeError):
                    self._json(400, {"messages": ["błędny kolor"]})
                    return
                with names_lock:
                    if color:
                        colors[key] = color.lower()
                    else:
                        colors.pop(key, None)
                    try:
                        with open(colors_file, "w", encoding="utf-8") as f:
                            json.dump(colors, f, indent=1)
                    except OSError as e:
                        print(f"Dashboard: nie mogę zapisać kolorów ({e})")
                self._json(200, {"ok": True})
                return
            if self.path == "/bands":
                try:
                    length = int(self.headers.get("Content-Length", 0))
                    req = json.loads(self.rfile.read(min(length, 1000)))
                    panel_name = str(req["panel"])
                    chosen = sorted({int(n) for n in req["sockets"]})
                    if panel_name not in panel_titles or any(n not in sockets_info for n in chosen):
                        raise ValueError
                except (ValueError, KeyError, TypeError):
                    self._json(400, {"messages": ["błędne pasy"]})
                    return
                with names_lock:
                    saved_bands[panel_name] = chosen
                    try:
                        with open(bands_file, "w", encoding="utf-8") as f:
                            json.dump(saved_bands, f, ensure_ascii=False, indent=1)
                    except OSError as e:
                        print(f"Dashboard: nie mogę zapisać pasów ({e})")
                self._json(200, {"ok": True})
                return
            if self.path == "/names":
                try:
                    length = int(self.headers.get("Content-Length", 0))
                    req = json.loads(self.rfile.read(min(length, 1000)))
                    name, new_title = str(req["name"]), str(req["title"]).strip()[:60]
                    if name not in control[0]():
                        raise ValueError
                except (ValueError, KeyError, TypeError):
                    self._json(400, {"messages": ["błędna nazwa"]})
                    return
                with names_lock:
                    if new_title:
                        names[name] = new_title
                    else:
                        names.pop(name, None)
                    save_names()
                self._json(200, {"ok": True})
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(min(length, 1000)))
                name, value = str(req["name"]), str(req["value"]).lower()
                if name not in control[0]() or not re.fullmatch(r"[a-z0-9.]+", value):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                self._json(400, {"messages": ["błędna komenda"]})
                return
            self._json(200, {"messages": control[1](f"/{name} {value}")})
 
        def do_GET(self):
            url = urlparse(self.path)
            if url.path in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", PAGE.encode("utf-8"))
            elif url.path == "/config":
                self._send(200, "application/json", config_json)
            elif url.path == "/bands":
                self._json(200, {
                    "sockets": [{"n": n, "key": f"socket{n}", "title": socket_title(n), "color": colors.get(f"socket{n}") or default_colors.get(f"socket{n}") or palette[(n - 1) % len(palette)]}
                                for n in sorted(sockets_info)],
                    "selected": {p["title"]: selected_bands(p) for p in panels},
                    "colors": colors, "editable": self._may_control()})
            elif url.path == "/gamerules" and self._may_control():
                rules = []
                labels = control[2] if len(control) > 2 else {}
                for name, value in control[0]().items():
                    if name.startswith("gamerule_socket"):
                        number = name[len("gamerule_socket"):]
                        extra = labels.get(name)
                        group, label, desc = ("Gniazdka", f"Gniazdko {number}" + (f": {extra}" if extra else ""),
                                              f"Włącza i wyłącza gniazdko {number}.")
                    else:
                        group, label, desc = GAMERULE_INFO.get(name, ("Inne", name, ""))
                    rules.append({"name": name, "value": value, "group": group, "title": names.get(name) or label,
                                  "default_title": label, "desc": desc})
                self._json(200, {"rules": rules})
            elif url.path == "/data":
                try:
                    q = parse_qs(url.query)
                    window = max(0, int(q.get("window", ["3600"])[0]))
                    points = min(3000, max(50, int(q.get("points", ["1000"])[0])))
                except ValueError:
                    self._send(400, "text/plain", b"zle parametry")
                    return
                import time
                body = json.dumps(buffer.snapshot(time.time(), window, points)).encode("utf-8")
                self._send(200, "application/json", body)
            else:
                self._send(404, "text/plain", b"nie ma takiej strony")
 
    try:
        server = ThreadingHTTPServer((host, port), Handler)
    except OSError as e:
        print(f"Wykresy: nie mogę wystartować na {host}:{port} ({e})")
        return None
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    shown = "127.0.0.1" if host in ("0.0.0.0", "") else host
    print(f"Wykresy na żywo: otwórz w przeglądarce http://{shown}:{port}")
    return server
 