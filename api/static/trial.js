/* Fixed trial dashboard. No sportsbook account actions. */
TAB_TITLES.home=['Tu prueba, bajo control','NBA · decisiones, registro y resultados'];
TAB_TITLES.picks=['Señales experimentales','Estimaciones en prueba; revisa precio, disponibilidad y condiciones antes de decidir'];
const trialNav=document.createElement('button');trialNav.className='sb-item';trialNav.dataset.tab='home';trialNav.type='button';
trialNav.innerHTML='<span class="sb-item-left">'+iconSvg('home')+'<span>Inicio de la prueba</span></span>';
trialNav.onclick=()=>switchTab('home');document.querySelector('.sb-nav').prepend(trialNav);
document.querySelector('.workspace').insertAdjacentHTML('afterbegin',`
<div class="trial-notice" id="trial-notice" data-section="trial-summary"><div class="trial-notice-main"><span class="trial-notice-text">Consultando el estado de la prueba…</span></div><div class="trial-notice-actions"><button class="btn" type="button" onclick="switchTab('observability')">Abrir Observabilidad</button></div></div>
<section class="tab-panel" id="tab-home">
 <div class="trial-hero"><div><span class="trial-eyebrow">NBA / PRUEBA PROSPECTIVA</span><h1>Decidir con datos.<br>Medir sin cambiar las reglas.</h1><p>Un modelo estable durante 14 días. Registra lo que apuestas y sigue los resultados verificados, con las señales y el dinero claramente separados.</p><div class="trial-actions"><button class="btn primary" onclick="switchTab('picks')">Explorar señales</button><button class="btn" onclick="switchTab('bets')">Mis apuestas</button><button class="btn" onclick="triggerRefresh(false)">${iconSvg('refresh')} Actualizar cuotas</button></div></div><div class="trial-day"><b id="trial-day">— / 14</b><span id="trial-until">Cargando período</span><div class="trial-progress"><div id="trial-progress" style="width:0%"></div></div></div></div>
 <div class="kpi-grid trial-kpis" id="trial-kpis"><div class="trial-empty">Conecta tu API token para ver el seguimiento privado.</div></div>
 <div class="trial-grid">
  <article class="trial-panel"><div class="trial-panel-head"><div><h2>¿Está mejorando al mercado?</h2><p>Se evalúan pronósticos congelados y resultados finales, no rachas.</p></div><span class="pill paper">En evaluación</span></div><div id="trial-evidence" class="trial-empty">Aún no hay resultados verificados de esta prueba.</div><p class="trial-disclosure">Catorce días sirven para observar el comportamiento. No garantizan una muestra suficiente para demostrar rentabilidad.</p><button class="btn" onclick="switchTab('validation')">Abrir evaluación completa</button></article>
  <article class="trial-panel"><div class="trial-panel-head"><div><h2>Cierre de tus registros</h2><p id="trial-auto-status">El cierre automático consulta resultados NBA finales.</p></div><button class="btn" id="check-results" onclick="checkFinalResults()">Consultar ahora</button></div><div id="trial-results" class="trial-empty">Activa cierre automático al registrar una apuesta compatible.</div><p class="trial-disclosure">Actualiza el saldo de este registro local. La casa confirma el pago y sus reglas. Ausencias y casos ambiguos quedan pendientes.</p></article>
 </div><p class="trial-source">Resultados: NBA / ESPN · Cuotas: casas disponibles · Los servicios deben permanecer abiertos para actualizar y liquidar.</p>
</section>`);
const oldTrialSwitch=switchTab;
switchTab=function(tab){oldTrialSwitch(tab);if(tab==='home')loadTrialDashboard()};
document.getElementById('bet-preview').insertAdjacentHTML('afterend','<label class="ledger-ack"><input id="bet-auto" type="checkbox" checked><span>Cerrar este registro automáticamente con el resultado final R8 (acuerdo NBA + ESPN) solo para registros nuevos compatibles. Confirmo que es una apuesta simple del partido completo, incluida la prórroga. Si el jugador no participa o hay ambigüedad, quedará en revisión y no se anulará automáticamente.</span></label>');
const oldPrepareBet=prepareBet;
prepareBet=function(p,quotes){oldPrepareBet(p,quotes);const supported=String(p.market_code||'').startsWith('player_')||['moneyline','spread','total'].includes(p.market_code);document.getElementById('bet-auto').checked=supported;document.getElementById('bet-auto').disabled=!supported};
async function checkFinalResults(){if(!getToken()){openTokenModal();return}const b=document.getElementById('check-results');b.disabled=true;try{await fetchJson('/api/settlement/check',{method:'POST'});toast('Consulta iniciada. Un final nuevo necesita una segunda verificación.');setTimeout(loadTrialDashboard,2500)}catch(e){toast(e.message,'error')}finally{b.disabled=false}}
function renderTrialNotice(trial, summary, errorText){
 const notice=document.getElementById('trial-notice');if(!notice)return;
 const banner=summary&&summary.banner?summary.banner:(window.TrialStatusLogic&&TrialStatusLogic.bannerPresentation?TrialStatusLogic.bannerPresentation(trial):null);
 const paused=summary?!!summary.paused:true;
 notice.classList.toggle('is-paused',paused);
 notice.classList.toggle('is-diagnostic',!!(banner&&banner.isDiagnostic));
 const mainText=errorText||(banner?banner.mainText:'Consultando el estado de la prueba…');
 let detailsHtml='';
 if(banner){
  const reasons=(banner.pauseReasons||[]).join(' · ')||'Sin motivos adicionales registrados';
  detailsHtml='<details class="trial-notice-details" id="trial-notice-details"><summary>Ver detalles de estado</summary><dl class="trial-detail-list">'
   +'<div><dt>Estado legacy</dt><dd>'+esc(banner.legacyText)+'</dd></div>'
   +'<div><dt>Preflight</dt><dd>'+esc(banner.preflightText)+'</dd></div>'
   +'<div><dt>Fingerprint</dt><dd class="mono">'+esc(banner.fingerprintText)+'</dd></div>'
   +'<div><dt>Baseline</dt><dd>'+esc(banner.baselineText)+'</dd></div>'
   +'<div><dt>Motivos de pausa</dt><dd>'+esc(reasons)+'</dd></div>'
   +'</dl></details>';
 }
 notice.innerHTML='<div class="trial-notice-main"><span class="trial-notice-text">'+esc(mainText)+'</span></div><div class="trial-notice-actions">'+detailsHtml+'<button class="btn" type="button" onclick="switchTab(\'observability\')">Abrir Observabilidad</button></div>';
}
async function loadTrialDashboard(){
 try{
  const t=await fetchJson('/api/trial');if(!t)return;
  const summary=TrialStatusLogic.summaryPresentation(t);
  renderTrialNotice(t,summary);
  const experiment=summary.experiment;
  const expState=experiment.experimental_state;
  document.getElementById('trial-day').textContent=summary.dayLabel;
  const untilText=expState==='not_activated'?summary.currentWindowLabel:(t.ends_at?'Hasta '+fmtDate(t.ends_at):'Sin ventana registrada');
  document.getElementById('trial-until').textContent=untilText;
  document.getElementById('trial-progress').style.width=(expState==='open'||(expState==='closed'&&!experiment.legacy_closed)?Math.min(100,(t.day||0)/(t.days||14)*100):0)+'%';
  if(!getToken())return;
  const [r,s]=await Promise.all([fetchJson('/api/trial/report'),fetchJson('/api/settlement')]);
  const bets=r.bets,c=r.calibration;
  document.getElementById('trial-kpis').innerHTML=[['Registradas en esta prueba',bets.total,bets.pending+' pendientes'],['Resultado del registro',moneyCO(bets.profit_cop),bets.settled+' liquidadas'],['ROI de tus apuestas',bets.roi_pct==null?'—':bets.roi_pct.toFixed(1)+'%','Sobre el importe liquidado'],['Pronósticos verificados',c.n,c.match_days+' jornadas · sin recálculos duplicados']].map(([a,b,d])=>'<div class="kpi-card"><span class="kpi-label">'+esc(a)+'</span><span class="kpi-val">'+esc(b)+'</span><span class="kpi-sub">'+esc(d)+'</span></div>').join('');
  const n=v=>v==null?'—':Number(v).toFixed(4);
  document.getElementById('trial-evidence').className='';
  document.getElementById('trial-evidence').innerHTML=[['Brier · modelo / mercado',n(c.brier_model)+' / '+n(c.brier_market)],['Resultados vencidos resueltos',Number(c.coverage_pct||0).toFixed(0)+'%'],['Resultados pendientes',c.unresolved||0],['Estado',c.passed?'Evidencia inicial; requiere revisión':'Muestra insuficiente o sin ventaja demostrada']].map(([a,b])=>'<div class="trial-metric"><span>'+esc(a)+'</span><strong>'+esc(b)+'</strong></div>').join('');
  document.getElementById('trial-auto-status').textContent=(s.enabled?'Consulta cada '+Math.round(s.poll_seconds/60)+' minutos':'Consulta automática desactivada')+' · '+s.pending_auto+' registros nuevos compatibles activados'+(s.historical_auto_excluded?' · '+s.historical_auto_excluded+' históricos excluidos del cierre automático':'');
  const labels={confirmed:'Final confirmado',confirming:'Verificando final',pending:'Esperando final',review:'Revisión necesaria',error:'Consulta pendiente'};
  document.getElementById('trial-results').className=s.games.length?'':'trial-empty';
  document.getElementById('trial-results').innerHTML=s.games.slice(0,4).map(g=>'<div class="trial-check"><span class="trial-dot '+(g.state==='confirmed'?'done':'')+'"></span><div><b>'+esc(g.match_key.replaceAll('_',' '))+'</b><small>'+esc(labels[g.state]||g.state)+' · '+esc(g.reason||'')+'</small><small>'+esc(fmtDate(g.checked_at))+'</small></div></div>').join('')||'No hay partidos pendientes de consulta.';
 }catch(e){document.getElementById('trial-evidence').textContent=e.status===401?'Añade un API token válido para ver tus resultados.':'No se pudo actualizar el seguimiento. Reintenta cuando el servicio esté disponible.';renderTrialNotice(null,null,'No se pudo consultar el estado de la prueba; reintenta cuando el servicio esté disponible.');const n=document.getElementById('trial-notice');if(n)n.classList.add('is-paused');}
}
setInterval(()=>{if(!document.hidden&&state.activeTab==='home')loadTrialDashboard()},30000);
switchTab('home');
