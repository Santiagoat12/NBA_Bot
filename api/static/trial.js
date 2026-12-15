/* Fixed trial dashboard. No sportsbook account actions. */
TAB_TITLES.home=['Tu prueba, bajo control','NBA · decisiones, registro y resultados'];
TAB_TITLES.picks=['Señales experimentales','Estimaciones en prueba; revisa precio, disponibilidad y condiciones antes de decidir'];
const trialNav=document.createElement('button');trialNav.className='sb-item';trialNav.dataset.tab='home';
trialNav.innerHTML='<span class="sb-item-left"><span>◉</span><span>Inicio de la prueba</span></span>';
trialNav.onclick=()=>switchTab('home');document.querySelector('.sb-nav').prepend(trialNav);
document.querySelector('.workspace').insertAdjacentHTML('afterbegin',`
<div class="trial-notice" id="trial-notice"><span><strong>Versión experimental 4.3</strong> · Consultando el estado de la prueba…</span><button class="btn" onclick="switchTab('home')">Ver seguimiento</button></div>
<section class="tab-panel" id="tab-home">
 <div class="trial-hero"><div><span class="trial-eyebrow">NBA / PRUEBA PROSPECTIVA</span><h1>Decidir con datos.<br>Medir sin cambiar las reglas.</h1><p>Un modelo estable durante 14 días. Registra lo que apuestas y sigue los resultados verificados, con las señales y el dinero claramente separados.</p><div class="trial-actions"><button class="btn primary" onclick="switchTab('picks')">Explorar señales →</button><button class="btn" onclick="switchTab('bets')">Mis apuestas</button><button class="btn" onclick="triggerRefresh(false)">↻ Actualizar cuotas</button></div></div><div class="trial-day"><b id="trial-day">— / 14</b><span id="trial-until">Cargando período</span><div class="trial-progress"><div id="trial-progress" style="width:0%"></div></div></div></div>
 <div class="kpi-grid trial-kpis" id="trial-kpis"><div class="trial-empty">Conecta tu API token para ver el seguimiento privado.</div></div>
 <div class="trial-grid">
  <article class="trial-panel"><div class="trial-panel-head"><div><h3>¿Está mejorando al mercado?</h3><p>Se evalúan pronósticos congelados y resultados finales, no rachas.</p></div><span class="pill paper">En evaluación</span></div><div id="trial-evidence" class="trial-empty">Aún no hay resultados verificados de esta prueba.</div><p class="trial-disclosure">Catorce días sirven para observar el comportamiento. No garantizan una muestra suficiente para demostrar rentabilidad.</p><button class="btn" onclick="switchTab('validation')">Abrir evaluación completa</button></article>
  <article class="trial-panel"><div class="trial-panel-head"><div><h3>Cierre de tus registros</h3><p id="trial-auto-status">El cierre automático consulta resultados NBA finales.</p></div><button class="btn" id="check-results" onclick="checkFinalResults()">Consultar ahora</button></div><div id="trial-results" class="trial-empty">Activa cierre automático al registrar una apuesta compatible.</div><p class="trial-disclosure">Actualiza el saldo de este registro local. La casa confirma el pago y sus reglas. Ausencias y casos ambiguos quedan pendientes.</p></article>
 </div><p class="trial-source">Resultados: NBA / ESPN · Cuotas: casas disponibles · Los servicios deben permanecer abiertos para actualizar y liquidar.</p>
</section>`);
const oldTrialSwitch=switchTab;
switchTab=function(tab){oldTrialSwitch(tab);if(tab==='home')loadTrialDashboard()};
const originalLedgerLoad=loadBetLedger;
loadBetLedger=async function(){await originalLedgerLoad();
 const tr=document.querySelectorAll('#bet-history tr');
 ledger.rows.forEach((bet,i)=>{const cell=tr[i]?.lastElementChild;if(!cell)return;
  if(bet.status==='PENDING'){
   const wrap=document.createElement('div');wrap.className='auto-controls';
   const button=document.createElement('button');button.className='btn';button.textContent=bet.auto_settle?'Pausar cierre auto':'Activar cierre auto';
   button.onclick=async()=>{button.disabled=true;try{await fetchJson('/api/bets/'+bet.id+'/automation',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:!bet.auto_settle})});await loadBetLedger()}catch(e){toast(e.message,'error');button.disabled=false}};
   wrap.append(button);cell.append(wrap);
  }
  const note=document.createElement('small');note.className='auto-note';note.textContent=bet.settlement_note||(bet.auto_settle?'Esperando resultado final NBA':'Liquidación manual');cell.append(note);
 });
};
document.getElementById('bet-preview').insertAdjacentHTML('afterend','<label class="ledger-ack"><input id="bet-auto" type="checkbox" checked><span>Cerrar este registro automáticamente con el resultado NBA. Confirmo que es una apuesta simple del partido completo, incluida la prórroga. Si el jugador no participa, revisaré las reglas de la casa.</span></label>');
const oldPrepareBet=prepareBet;
prepareBet=function(p,quotes){oldPrepareBet(p,quotes);const supported=String(p.market_code||'').startsWith('player_')||['moneyline','spread','total'].includes(p.market_code);document.getElementById('bet-auto').checked=supported;document.getElementById('bet-auto').disabled=!supported};
async function checkFinalResults(){if(!getToken()){openTokenModal();return}const b=document.getElementById('check-results');b.disabled=true;try{await fetchJson('/api/settlement/check',{method:'POST'});toast('Consulta iniciada. Un final nuevo necesita una segunda verificación.');setTimeout(loadTrialDashboard,2500)}catch(e){toast(e.message,'error')}finally{b.disabled=false}}
async function loadTrialDashboard(){
 try{
  const t=await fetchJson('/api/trial');if(!t)return;
  const messages={active:'Modelo congelado · ventaja aún no demostrada',finished:'Prueba terminada · recomendaciones monetarias pausadas',changed:'Cambió el modelo · recomendaciones pausadas',not_started:'Prueba preparada · pendiente de inicio'};
  const notice=document.getElementById('trial-notice');notice.classList.toggle('is-paused',t.state!=='active');notice.querySelector('span').textContent='Prueba experimental · '+messages[t.state];
  document.getElementById('trial-day').textContent='Día '+t.day+' / '+t.days;document.getElementById('trial-until').textContent=t.ends_at?'Hasta '+fmtDate(t.ends_at):'Comienza al iniciar el servicio';document.getElementById('trial-progress').style.width=Math.min(100,t.day/t.days*100)+'%';
  if(!getToken())return;
  const [r,s]=await Promise.all([fetchJson('/api/trial/report'),fetchJson('/api/settlement')]);
  const bets=r.bets,c=r.calibration;
  document.getElementById('trial-kpis').innerHTML=[['Registradas en esta prueba',bets.total,bets.pending+' pendientes'],['Resultado del registro',moneyCO(bets.profit_cop),bets.settled+' liquidadas'],['ROI de tus apuestas',bets.roi_pct==null?'—':bets.roi_pct.toFixed(1)+'%','Sobre el importe liquidado'],['Pronósticos verificados',c.n,c.match_days+' jornadas · sin recálculos duplicados']].map(([a,b,d])=>'<div class="kpi-card"><span class="kpi-label">'+esc(a)+'</span><span class="kpi-val">'+esc(b)+'</span><span class="kpi-sub">'+esc(d)+'</span></div>').join('');
  const n=v=>v==null?'—':Number(v).toFixed(4);
  document.getElementById('trial-evidence').className='';
  document.getElementById('trial-evidence').innerHTML=[['Brier · modelo / mercado',n(c.brier_model)+' / '+n(c.brier_market)],['Resultados vencidos resueltos',Number(c.coverage_pct||0).toFixed(0)+'%'],['Resultados pendientes',c.unresolved||0],['Estado',c.passed?'Evidencia inicial; requiere revisión':'Muestra insuficiente o sin ventaja demostrada']].map(([a,b])=>'<div class="trial-metric"><span>'+esc(a)+'</span><strong>'+esc(b)+'</strong></div>').join('');
  document.getElementById('trial-auto-status').textContent=(s.enabled?'Consulta cada '+Math.round(s.poll_seconds/60)+' minutos':'Consulta automática desactivada')+' · '+s.pending_auto+' apuestas activadas';
  const labels={confirmed:'Final confirmado',confirming:'Verificando final',pending:'Esperando final',review:'Revisión necesaria',error:'Consulta pendiente'};
  document.getElementById('trial-results').className=s.games.length?'':'trial-empty';
  document.getElementById('trial-results').innerHTML=s.games.slice(0,4).map(g=>'<div class="trial-check"><span class="trial-dot '+(g.state==='confirmed'?'done':'')+'"></span><div><b>'+esc(g.match_key.replaceAll('_',' '))+'</b><small>'+esc(labels[g.state]||g.state)+' · '+esc(g.reason||'')+'</small><small>'+esc(fmtDate(g.checked_at))+'</small></div></div>').join('')||'No hay partidos pendientes de consulta.';
 }catch(e){document.getElementById('trial-evidence').textContent=e.status===401?'Añade un API token válido para ver tus resultados.':'No se pudo actualizar el seguimiento. Reintenta cuando el servicio esté disponible.'}
}
setInterval(()=>{if(!document.hidden&&state.activeTab==='home')loadTrialDashboard();if(!document.hidden&&state.activeTab==='bets')loadBetLedger()},30000);
switchTab('home');
