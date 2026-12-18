const MARKET_ES={player_points:"Puntos",player_rebounds:"Rebotes",player_assists:"Asistencias",player_threes:"Triples",player_pra:"PRA",player_pr:"Puntos + Rebotes",player_pa:"Puntos + Asistencias",player_ra:"Rebotes + Asistencias",moneyline:"Ganador",spread:"Hándicap",total:"Total puntos",team_total:"Total del equipo"};
/* v4.2: local price shopping, international verification and model evidence. */
const research={offset:0,total:0,sequence:0,timer:null,poll:null,coverage:null,selection:null};
Object.assign(TAB_TITLES,{
 books:['Cuotas & Casas','Cuatro fuentes de Colombia · contratos idénticos · referencia internacional separada'],
 games:['Ganador & Spread','Elo + fuerza ajustada por rivales · distribución Normal / Student-t · modo papel'],
 lab:['Laboratorio de modelos','Selección automática por mercado · evidencia R8 verificada · sin promesas de rentabilidad']
});
document.querySelector('.workspace').insertAdjacentHTML('beforeend',"\n<section class=\"tab-panel\" id=\"tab-books\">\n <div class=\"research-heading\"><div><span class=\"eyebrow\">PRECIO Y COBERTURA</span><h2>La misma apuesta. Cuatro casas.</h2><p>Compara jugador, mercado, línea y lado idénticos. Una celda vacía indica que no hay una cuota comparable.</p></div><span class=\"pill cyan\" id=\"quote-age\">Sin snapshot</span></div>\n <div id=\"book-coverage\" class=\"book-coverage-grid\"></div>\n <div class=\"reference-panel\"><div><strong>Referencia internacional</strong><p class=\"xs muted\">Pinnacle y otras casas · Betano extranjero no sustituye a Betano Colombia.</p><span id=\"odds-quota\" class=\"xs mono\"></span></div>\n <div class=\"reference-actions\"><button class=\"btn primary\" id=\"reference-refresh\" onclick=\"verifyReference()\">Verificar ML / spread / total · ≤3 créditos</button><select id=\"reference-event\" aria-label=\"Partido para verificar props\"><option value=\"\">Selecciona partido de Odds API</option></select><button class=\"btn\" id=\"reference-props\" onclick=\"verifyReference(true)\">Verificar props del partido · ≤5 créditos</button></div></div>\n <div class=\"research-toolbar\"><input id=\"quote-query\" type=\"search\" placeholder=\"Jugador o partido…\" oninput=\"scheduleQuoteLoad()\" aria-label=\"Buscar cuotas\"><select id=\"quote-market\" onchange=\"loadQuoteBoard(true)\" aria-label=\"Mercado de cuotas\"><option value=\"\">Todos los mercados</option><option value=\"props\">Player props</option><option value=\"games\">Partidos</option></select><span class=\"xs muted mono\" id=\"quote-count\"></span></div>\n <div class=\"card\"><p class=\"xs muted scroll-hint\" style=\"padding:12px 14px 0;margin:0;\">En pantallas estrechas, desliza horizontalmente dentro de la tabla para ver todas las casas y columnas.</p><div class=\"table-wrap quote-table-wrap\" tabindex=\"0\" role=\"region\" aria-label=\"Tabla de cuotas con desplazamiento horizontal\"><table class=\"quote-table\"><thead><tr><th>Partido / Jugador</th><th>Mercado · Línea</th><th>BetPlay</th><th>Rushbet</th><th>Betano CO</th><th>Stake CO</th><th>Mejor precio</th><th>Referencia internacional</th><th>Registro</th></tr></thead><tbody id=\"quote-board-body\"><tr><td colspan=\"8\" class=\"empty\">Cargando comparación…</td></tr></tbody></table></div><div class=\"pager\"><button class=\"btn\" id=\"quote-prev\" onclick=\"pageQuotes(-1)\">Anterior</button><span id=\"quote-page\" class=\"xs mono\"></span><button class=\"btn\" id=\"quote-next\" onclick=\"pageQuotes(1)\">Siguiente</button></div></div>\n</section>\n<section class=\"tab-panel\" id=\"tab-games\"><div class=\"research-heading\"><div><span class=\"eyebrow\">EQUIPOS NBA</span><h2>Ganador, margen y total</h2><p>Elo, fuerza ajustada por rivales y distribuciones de margen. Precios locales reales y proyecciones en papel.</p></div><span class=\"pill paper\">Estudio · 0 COP</span></div><div id=\"game-model-summary\"></div><div class=\"slate-grid\" id=\"game-projections\"><div class=\"empty\">Entrena el laboratorio para generar proyecciones.</div></div></section>\n<section class=\"tab-panel\" id=\"tab-lab\">\n <div class=\"research-heading lab-heading\"><div><span class=\"eyebrow\">SELECCIÓN ESTADÍSTICA POR MERCADO</span><h2>Qué modelo usa hoy y qué evidencia lo respalda.</h2><p>El sistema compara alternativas sobre las mismas oportunidades y resultados R8 verificados, sin pedirte que elijas distribuciones ni pesos. Aquí ves la decisión por mercado, la fecha de los datos y qué falta para el siguiente paso.</p></div><div class=\"lab-actions\"><button class=\"btn primary\" id=\"model-train\" onclick=\"runMarketSelection()\">Ejecutar evaluación</button></div></div>\n <div class=\"research-notice\" id=\"model-job\">Cargando evaluación de selección…</div>\n <div class=\"lab-run-meta\" id=\"lab-run-meta\"></div>\n <div id=\"model-lab-body\" class=\"lab-market-list\"></div>\n <details class=\"card lab-method-details\" id=\"lab-method-details\"><summary>Metodología, política y límites de la evaluación</summary><div id=\"lab-methodology\" class=\"lab-methodology\"></div></details>\n <div class=\"card research-reading\"><h3>Qué sustenta esta comparación</h3><p>La decisión usa Brier pareado como métrica primaria y Log Loss/ECE como seguridad, con bootstrap agrupado por partido y una única consulta al holdout reservado. Un resultado favorable no demuestra rentabilidad ni garantiza que el modelo gane siempre; la promoción operativa es un paso separado y explícito.</p><a href=\"https://jds-online.org/journal/JDS/article/1440/info\" target=\"_blank\" rel=\"noopener\">Modelo NBA de intentos y aciertos</a><a href=\"https://researchportal.bath.ac.uk/en/publications/corrigendum-to-machine-learning-for-sports-betting-should-model-s/\" target=\"_blank\" rel=\"noopener\">Calibración en apuestas NBA · leer corrección</a><a href=\"https://the-odds-api.com/sports-odds-data/bookmaker-apis.html\" target=\"_blank\" rel=\"noopener\">Cobertura oficial de Odds API</a></div>\n</section>\n");
for(const [id,iconName,label] of [['books','wallet','Cuotas & Casas'],['games','basketball','Ganador & Spread'],['lab','flask','Laboratorio modelos']]){
 const button=document.createElement('button');button.className='sb-item';button.dataset.tab=id;button.type='button';
 button.innerHTML='<span class="sb-item-left">'+iconSvg(iconName)+'<span>'+label+'</span></span>';
 button.addEventListener('click',()=>switchTab(id));document.querySelector('.sb-nav').append(button);
}
const priorSwitchTab=switchTab;
switchTab=function(tab){priorSwitchTab(tab);if(tab==='books'){loadCoverage();loadQuoteBoard()}if(tab==='lab')loadMarketSelection();if(tab==='games')loadGameProjections()};
async function copyPredictionId(id){try{await navigator.clipboard.writeText(id);toast('ID del pronóstico copiado.')}catch(_){toast('ID: '+id)}}
function renderPickQuotes(p){
 const row=state.rows.find(r=>r.match_key===p.match_key && r.market===p.market_code && Number(r.line)===Number(p.line) && normPlayer(r)===normPlayer(p));
 if(!row)return '<div class="pick-quote-summary">Cuota capturada · '+esc(p.bookmaker)+' <b>'+fmtOdds(p.odds)+'</b></div>';
 const field=p.side==='under'?'under_odds':'over_odds',qs={};
 for(const q of row.entries){if(q[field])qs[q.bookmaker]=Number(q[field])}
 const best=Math.max(0,...Object.values(qs));
 return '<div class="quote-chips">'+['BetPlay','Rushbet','Betano','Stake'].map(b=>'<span class="quote-chip '+(qs[b]===best?'best':'')+'" title="'+esc(b)+' · misma línea y lado">'+b+'<strong>'+ (qs[b]?fmtOdds(qs[b]):'—')+'</strong></span>').join('')+'</div>';
}
async function loadCoverage(){
 try{
  const data=await fetchJson('/api/nba/books');if(!data)return;research.coverage=data;
  document.getElementById('book-coverage').innerHTML=(data.books||[]).map(b=>'<article class="book-status"><div class="book-status-header"><h3>'+esc(b.bookmaker==='Betano'?'Betano CO':b.bookmaker==='Stake'?'Stake CO':b.bookmaker)+'</h3><span class="status-dot '+(b.status==='available'?'ok':'')+'" title="'+esc(b.status)+'"></span></div><div class="book-stats"><div><strong class="mono">'+b.game_markets.toLocaleString('es-CO')+'</strong><span>líneas de partido</span></div><div><strong class="mono">'+b.player_props.toLocaleString('es-CO')+'</strong><span>player props</span></div></div><p class="book-status-note">'+esc(b.note)+' · '+esc(b.pricing_family)+'</p></article>').join('');
  const q=data.odds_api||{};
  document.getElementById('odds-quota').textContent=q.configured?(q.remaining!=null?'Créditos restantes: '+q.remaining+' · uso diario: '+q.daily_used+'/'+q.daily_limit:'Clave local activa · añade API_TOKEN para ver consumo'):'Configura ODDS_API_KEY en el .env local';
  document.getElementById('quote-age').textContent=data.updated_at?fmtDate(data.updated_at):'Sin snapshot';
 }catch(err){document.getElementById('odds-quota').textContent='No se pudo leer la cobertura'}
}
function scheduleQuoteLoad(){clearTimeout(research.timer);research.timer=setTimeout(()=>loadQuoteBoard(true),220)}
function pageQuotes(dir){research.offset=Math.max(0,research.offset+dir*80);loadQuoteBoard()}
async function loadQuoteBoard(reset=false){
 if(reset)research.offset=0;const sequence=++research.sequence;
 const params=new URLSearchParams({q:document.getElementById('quote-query').value,market:document.getElementById('quote-market').value,offset:String(research.offset),limit:'80'});
 try{
  const data=await fetchJson('/api/nba/quote-board?'+params);if(sequence!==research.sequence)return;
  if(!data){document.getElementById('quote-board-body').innerHTML='<tr><td colspan="9" class="empty">Actualiza las fuentes locales para comparar.</td></tr>';return}
  research.total=data.total;research.boardRows=data.rows;document.getElementById('quote-count').textContent=data.total.toLocaleString('es-CO')+(data.total===1?' contrato comparable':' contratos comparables');
  const select=document.getElementById('reference-event'),chosen=select.value;
  select.innerHTML='<option value="">Selecciona partido de Odds API</option>'+(data.reference_events||[]).map(e=>'<option value="'+esc(e.id)+'">'+esc(e.away_team)+' @ '+esc(e.home_team)+'</option>').join('');select.value=chosen;
  const market=document.getElementById('quote-market'),selected=market.value;
  market.innerHTML='<option value="">Todos los mercados</option><option value="props">Player props</option><option value="games">Partidos</option>'+(data.markets||[]).map(m=>'<option value="'+esc(m)+'">'+esc(MARKET_ES[m]||m)+'</option>').join('');market.value=selected;
  document.getElementById('quote-board-body').innerHTML=data.rows.map((r,ri)=>{
   const subject=r.player||r.selection;
   const cells=['BetPlay','Rushbet','Betano','Stake'].map(b=>{const v=r.books[b];return '<td class="mono '+(r.best_book===b?'best-cell':'')+'">'+(v?fmtOdds(v.odds)+'<small>'+v.age_min+' min</small>':'<span class="muted">—</span>')+'</td>'}).join('');
   const ref=r.reference_fair_odds?'<b class="mono">'+Number(r.reference_fair_odds).toFixed(2)+'</b><small>'+esc(r.reference_source)+' · sin margen</small>':'<span class="muted">Sin referencia exacta</span>';
   return '<tr><td><b>'+esc(subject)+'</b><small>'+esc(r.match_name)+' · '+esc(fmtShortTime(r.start_time))+'</small></td><td>'+esc(MARKET_ES[r.market]||r.market)+'<small>'+esc(r.side==='over'?'Más de':r.side==='under'?'Menos de':'Línea')+' '+esc(r.line??'ML')+'</small></td>'+cells+'<td class="mono cyan"><b>'+fmtOdds(r.best_odds)+'</b><small>'+esc(r.best_book)+'</small></td><td>'+ref+'</td><td><button class="btn" onclick="openQuoteBet('+ri+')">Registrar bet</button></td></tr>';
  }).join('')||'<tr><td colspan="9" class="empty">Sin cuotas vigentes que coincidan con los filtros.</td></tr>';
  document.getElementById('quote-page').textContent=(data.total?research.offset+1:0)+'–'+Math.min(research.offset+80,data.total)+' / '+data.total;
  document.getElementById('quote-prev').disabled=research.offset===0;document.getElementById('quote-next').disabled=research.offset+80>=data.total;
 }catch(err){document.getElementById('quote-board-body').innerHTML='<tr><td colspan="9" class="empty">'+esc(err.message)+'</td></tr>'}
}
async function verifyReference(props=false){
 if(!getToken()){openTokenModal();return}
 const event=props?document.getElementById('reference-event').value:null;
 if(props&&!event){toast('Selecciona un partido de la referencia internacional.');return}
 const button=document.getElementById(props?'reference-props':'reference-refresh');button.disabled=true;
 try{
  const result=await fetchJson('/api/nba/contrast/refresh',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({event_id:event})});
  toast(result.cached?'Referencia leída de caché; sin cargo nuevo.':'Referencia actualizada. Crédito de esta consulta: '+result.quota?.last_cost);
  await Promise.all([loadCoverage(),loadQuoteBoard()]);
 }catch(err){toast('No se pudo verificar: '+err.message,'error')}finally{button.disabled=false}
}
function renderSelectionMethodology(vm) {
  const d = vm.methodologyDetails || {};
  const policy = (research.selection && research.selection.policy) || {};
  const served = vm.servedCatalog || {};
  const safety = Array.isArray(d.safety) ? d.safety.map(x => `<li>${esc(x)}</li>`).join('') : '';
  const promotion = Array.isArray(d.promotion) ? d.promotion.map(x => `<li>${esc(x)}</li>`).join('') : '';
  const markets = Object.entries(served.markets || {}).map(([code, m]) =>
    `<li><b>${esc(m.label)}</b>: ${esc(m.distribution_label)}. Peso base MARKET_STAT_WEIGHTS=${esc(m.base_market_stat_weight)}; ${esc(m.active_weights_status)}</li>`
  ).join('');
  const copy = vm.sourceCopy || {};
  const prior = vm.priorHoldoutConsultations || {};
  const copyLine = copy && copy.kind
    ? '<p><b>Copia evaluada:</b> ' + esc(copy.copy_filename || '—') + ' · tipo ' + esc(copy.kind)
      + ' · creada ' + esc(copy.created_at_utc || '—') + ' UTC · SHA-256 <code>' + esc(copy.sha256 || '—') + '</code>'
      + (copy.integrity_check ? ' · integrity_check=' + esc(copy.integrity_check) : '') + '</p>'
    : '';
  const priorLine = '<p><b>Consultas previas de holdout registradas:</b> ' + esc(prior.previous_consulted_windows ?? 0) + '. '
    + esc(prior.note || '') + '</p>';
  return '<h3>Cómo decide el sistema (política ' + esc(vm.policyVersion || '—') + ')</h3>'
    + copyLine + priorLine
    + '<p><b>Métrica primaria:</b> ' + esc(d.primary || policy.primary_metric || '—') + '</p>'
    + '<p><b>Seguridad:</b></p><ul>' + safety + '</ul>'
    + '<p><b>Dependencia:</b> ' + esc(d.dependence || '—') + '</p>'
    + '<p><b>Comparaciones múltiples:</b> ' + esc(d.multiplicity || '—') + '</p>'
    + '<p><b>Suficiencia:</b> ' + esc(d.sufficiency || '—') + '</p>'
    + '<p><b>Degradación/contradicción:</b> ' + esc(d.degradation || '—') + '</p>'
    + '<p><b>Espacio de probabilidad:</b> ' + esc(d.probabilitySpace || 'conditional_on_no_push') + '. ' + esc(d.pushPolicy || '') + '</p>'
    + '<p><b>Líneas:</b> ' + esc(vm.lineSourceText) + ' ' + esc(d.lineSources || '') + '</p>'
    + '<p><b>Promoción separada (no automática):</b></p><ul>' + promotion + '</ul>'
    + '<h3>Modelo servido por mercado (sin cambios en esta fase)</h3><ul>' + markets + '</ul>'
    + '<p class="xs muted">' + esc((served.markets && Object.values(served.markets)[0] || {}).effective_weight_note || '') + '</p>'
    + '<p><b>Reproducir la evaluación (solo lectura):</b> <code>python tools/market_selection.py --db data/nba_quant_v3.sqlite --output-dir data/market_evaluations</code>. No cambia pesos, modelo servido, active_weights, trial, apuestas ni baseline.</p>';
}
async function loadMarketSelection(){
 try{
  const data=await fetchJson('/api/analytics/market-selection');if(!data)return;research.selection=data;
  const job=data.job||{},button=document.getElementById('model-train');
  button.disabled=!!job.running;button.textContent=job.running?'Evaluando…':'Ejecutar evaluación';
  const vm=MarketSelectionLogic.buildViewModel(data);
  let jobText;
  if(job.running) jobText=job.message||'Evaluando…';
  else if(job.stage==='done') jobText=job.message||'Evaluación terminada.';
  else if(job.error) jobText=(job.message||'No se pudo completar la evaluación.')+' ('+job.error+')';
  else if(vm.hasArtifact) jobText='Evaluación local disponible. Cualquier promoción de modelo sigue siendo un paso separado y explícito.';
  else jobText='Aún no hay evaluación guardada. Pulsa Ejecutar evaluación para comparar mercados sobre datos congelados.';
  document.getElementById('model-job').textContent=jobText;
  const runBits=[esc(vm.metaLine)];
  if(vm.runId) runBits.push('<span class="mono xs">run '+esc(vm.runId)+'</span>');
  if(vm.hasArtifact && !vm.matchesCurrent) runBits.push('<span class="pill paper">Evaluación de otra versión del modelo; vuelve a ejecutar</span>');
  document.getElementById('lab-run-meta').innerHTML=runBits.join(' · ');
  document.getElementById('model-lab-body').innerHTML=MarketSelectionLogic.renderLabHtml(vm);
  document.getElementById('lab-methodology').innerHTML=renderSelectionMethodology(vm);
  clearTimeout(research.poll);if(job.running)research.poll=setTimeout(loadMarketSelection,2000);
 }catch(err){document.getElementById('model-job').textContent='No se pudo cargar la evaluación de selección: '+err.message}
}
async function runMarketSelection(){
 if(!getToken()){openTokenModal();return}
 const button=document.getElementById('model-train');button.disabled=true;button.textContent='Evaluando…';
 try{
  await fetchJson('/api/analytics/market-selection/run',{method:'POST'});
  toast('Evaluación iniciada sobre datos congelados; no modifica pesos ni modelo servido.');
  await loadMarketSelection();
 }catch(err){toast('No se pudo iniciar: '+err.message,'error');button.disabled=false;button.textContent='Ejecutar evaluación'}
}
async function loadGameProjections(){
 try{
  const data=await fetchJson('/api/nba/game-projections');if(!data)return;
  document.getElementById('game-model-summary').innerHTML='<div class="research-notice">'+esc(data.warning)+' · Modelo: '+esc(fmtDate(data.trained_at))+'</div>';
  document.getElementById('game-projections').innerHTML=data.games.filter(g=>PickSchedule.matches(g,"all")).map(g=>'<article class="game-card game-research-card"><div class="gc-top"><span class="pill paper">Proyección en papel</span><span class="xs muted">'+esc(fmtDate(g.start_time))+'</span></div><h3>'+esc(g.away)+' @ '+esc(g.home)+'</h3><div class="team-prob-row"><div><span class="xs muted">'+esc(g.home)+' local</span><strong class="cyan mono" style="display:block">'+g.home_win_prob_pct+'%</strong></div><div style="text-align:right"><span class="xs muted">'+esc(g.away)+' visita</span><strong class="mono" style="display:block">'+g.away_win_prob_pct+'%</strong></div></div><div class="team-prob-bar"><span style="width:'+g.home_win_prob_pct+'%"></span></div><div class="team-estimates"><div><span>Margen esperado local</span><b class="mono">'+(g.expected_home_margin>0?'+':'')+g.expected_home_margin+'</b></div><div><span>Total esperado</span><b class="mono">'+g.expected_total+'</b></div></div><p class="xs muted">80% del margen: ['+g.margin_interval80.join(', ')+'] · Historial '+g.observations_home+'/'+g.observations_away+' partidos</p>'+(g.markets||[]).slice(0,5).map(m=>'<div class="game-market-row"><span>'+esc(m.market==='moneyline'?'Ganador':m.market==='spread'?'Spread':'Total')+' · '+esc(m.selection)+' '+esc(m.line??'')+'<small class="muted" style="display:block">'+esc(m.bookmaker)+'</small></span><span class="mono">'+fmtOdds(m.odds)+' · '+m.prob_pct+'%</span></div>').join('')+'</article>').join('')||'<div class="card empty">No hay proyecciones vigentes. Reevalúa el laboratorio y actualiza las cuotas locales.</div>';
 }catch(err){document.getElementById('game-projections').innerHTML='<div class="card empty">'+esc(err.message)+'</div>'}
}
loadCoverage();
setInterval(()=>{if(state.activeTab==='books'){loadCoverage();loadQuoteBoard()}if(state.activeTab==='games')loadGameProjections()},30000);
