/* Private local bet ledger. This does not submit bets to sportsbooks. */
const ledger={draft:null,bank:null,rows:[],busy:false};
TAB_TITLES.bets=['Mis apuestas','Registro privado · resultados, aciertos y evolución del bank'];
document.querySelector('.workspace').insertAdjacentHTML('beforeend',`
<section class="tab-panel" id="tab-bets">
 <div class="research-heading"><div><span class="eyebrow">TU REGISTRO PRIVADO</span><h2>Mis apuestas</h2><p>Guarda las apuestas que realizas en cada casa y registra sus resultados. Las estadísticas separan ganadas, perdidas, anuladas y pendientes.</p></div><button class="btn" onclick="openBankEditor()">Ajustar saldo disponible</button></div>
 <div id="bet-kpis" class="kpi-grid"></div>
 <div class="research-toolbar"><select id="bet-filter" onchange="loadBetLedger()" aria-label="Filtrar apuestas"><option value="">Todas</option><option value="PENDING">Pendientes</option><option value="WON">Ganadas</option><option value="LOST">Perdidas</option><option value="VOID">Anuladas</option></select><button class="btn" onclick="loadBetLedger()">Actualizar historial</button><span class="xs muted">Últimos 200 registros · importes COP</span></div>
 <div class="card"><div class="table-wrap"><table><thead><tr><th>Fecha / ID</th><th>Apuesta</th><th>Casa</th><th>Cuota</th><th>Monto</th><th>Resultado</th><th>Ganancia</th><th>Liquidación</th></tr></thead><tbody id="bet-history"><tr><td colspan="8" class="empty">Añade tu API_TOKEN para consultar tus apuestas.</td></tr></tbody></table></div></div>
</section>
`);
const ledgerNav=document.createElement('button');ledgerNav.className='sb-item';ledgerNav.dataset.tab='bets';
ledgerNav.innerHTML='<span class="sb-item-left"><span>🎟️</span><span>Mis apuestas</span></span><span class="sb-count mono" id="pending-bets-count">0</span>';
ledgerNav.addEventListener('click',()=>switchTab('bets'));document.querySelectorAll('.sb-nav')[1].append(ledgerNav);
document.body.insertAdjacentHTML('beforeend',`
<div class="ledger-backdrop" id="bet-modal" role="dialog" aria-modal="true" aria-labelledby="bet-modal-title" hidden>
 <form class="ledger-modal" id="bet-form">
 <div class="ledger-modal-head"><div><span class="eyebrow">REGISTRO PRIVADO</span><h2 id="bet-modal-title">Registrar bet</h2></div><button type="button" class="btn" onclick="closeBetModal()" aria-label="Cerrar registro">✕</button></div>
 <p class="ledger-selection" id="bet-selection"></p><p class="xs muted" id="bet-match"></p>
 <div class="ledger-fields"><label>Casa<select id="bet-house" onchange="changeBetHouse()"></select></label><label>Cuota que tomaste<input id="bet-odds" type="number" min="1.001" step=".001" required oninput="updateBetPreview()"></label><label>Monto apostado (COP)<input id="bet-stake" type="number" min="1" step="1" required oninput="updateBetPreview()"></label><label>Notas opcionales<input id="bet-notes" maxlength="1000" placeholder="Ej. apuesta realizada desde el móvil"></label></div>
 <div class="ledger-summary" id="bet-preview"></div>
 <label class="ledger-ack"><input id="bet-override" type="checkbox" onchange="updateBetPreview()"><span>Confirmo el registro manual con el monto, casa y cuota que elegí, aun cuando difieran de la recomendación o los límites sugeridos.</span></label>
 <p class="xs muted">Este botón registra tu apuesta en el historial. La apuesta en la casa la realizas tú.</p>
 <p id="bet-form-error" class="ledger-error" role="alert"></p>
 <div class="ledger-modal-actions"><button type="button" class="btn" onclick="closeBetModal()">Cancelar</button><button type="submit" class="btn primary" id="bet-save">Guardar apuesta</button></div>
 </form>
</div>
<div class="ledger-backdrop" id="settle-modal" role="dialog" aria-modal="true" aria-labelledby="settle-title" hidden>
 <form class="ledger-modal compact" id="settle-form"><div class="ledger-modal-head"><h2 id="settle-title">Liquidar apuesta</h2><button type="button" class="btn" onclick="closeSettleModal()" aria-label="Cerrar liquidación">✕</button></div><p id="settle-selection" class="ledger-selection"></p><label>Resultado final<select id="settle-result"><option value="WON">Ganada</option><option value="LOST">Perdida</option><option value="VOID">Anulada / devolución</option></select></label><p class="xs muted">Confirma el resultado de la casa y la estadística final antes de guardarlo.</p><p id="settle-error" class="ledger-error" role="alert"></p><div class="ledger-modal-actions"><button type="button" class="btn" onclick="closeSettleModal()">Cancelar</button><button type="submit" class="btn primary">Confirmar resultado</button></div></form>
</div>
<div class="ledger-backdrop" id="bank-modal" role="dialog" aria-modal="true" aria-labelledby="bank-title" hidden>
 <form class="ledger-modal compact" id="bank-form"><h2 id="bank-title">Saldo disponible</h2><p class="xs muted">Dinero libre del bank, sin incluir los montos de apuestas pendientes.</p><label>Saldo disponible COP<input id="bank-amount" type="number" min="0" step="1" required></label><p id="bank-error" class="ledger-error"></p><div class="ledger-modal-actions"><button type="button" class="btn" onclick="document.getElementById('bank-modal').hidden=true">Cancelar</button><button type="submit" class="btn primary">Guardar saldo</button></div></form>
</div>
`);
const ledgerSwitch=switchTab;
switchTab=function(tab){ledgerSwitch(tab);if(tab==='bets')loadBetLedger()};
function moneyCO(v){return '$'+Number(v||0).toLocaleString('es-CO',{maximumFractionDigits:0})}
function betDisplay(p){const s=p.side==='over'?'Más de':p.side==='under'?'Menos de':p.selection||'';return (p.player?p.player+' · ':'')+s+' '+(p.line??'')+' '+(MARKET_ES[p.market_code]||p.market||p.market_code||'')}
function prepareBet(p,quotes){
 ledger.draft={p,quotes,operation_id:typeof crypto.randomUUID==='function'?crypto.randomUUID():'bet-'+Date.now()+'-'+Math.random().toString(16).slice(2)};
 document.getElementById('bet-selection').textContent=p.selection_display||betDisplay(p);
 document.getElementById('bet-match').textContent=p.match_name||'NBA';
 document.getElementById('bet-house').innerHTML=['BetPlay','Rushbet','Betano','Stake'].map(b=>'<option value="'+b+'">'+b+(quotes[b]?' · '+fmtOdds(quotes[b]):' · sin cuota capturada')+'</option>').join('');
 document.getElementById('bet-house').value=p.bookmaker||Object.keys(quotes)[0]||'BetPlay';
 document.getElementById('bet-odds').value=quotes[document.getElementById('bet-house').value]||p.odds||'';
 document.getElementById('bet-stake').value=Number(p.payout?.stake_cop||0)>0?p.payout.stake_cop:500;
 document.getElementById('bet-notes').value='';document.getElementById('bet-override').checked=false;
 document.getElementById('bet-form-error').textContent='';document.getElementById('bet-modal').hidden=false;
 updateBetPreview();
}
async function openBetFromPick(index){
 if(!getToken()){openTokenModal();return}
 const p=state.picks[index];if(!p)return;
 try{ledger.bank=await fetchJson('/api/bankroll');const quotes={};
 const row=state.rows.find(r=>r.match_key===p.match_key&&r.market===p.market_code&&Number(r.line)===Number(p.line)&&normPlayer(r)===normPlayer(p));
 for(const q of row?.entries||[]){const price=q[p.side==='under'?'under_odds':'over_odds'];if(price)quotes[q.bookmaker]=Number(price)}
 if(!quotes[p.bookmaker])quotes[p.bookmaker]=Number(p.odds);
 prepareBet(p,quotes)}catch(err){toast('No se pudo abrir el registro: '+err.message,'error')}
}
async function openQuoteBet(index){
 if(!getToken()){openTokenModal();return}
 const r=research.boardRows?.[index];if(!r)return;
 try{ledger.bank=await fetchJson('/api/bankroll');
 const matched=state.picks.find(p=>p.match_key===r.match_key&&p.market_code===r.market&&Number(p.line)===Number(r.line)&&p.side===r.side&&normPlayer(p)===normPlayer(r));
 const p=matched?{...matched}:{match_key:r.match_key,match_name:r.match_name,market_code:r.market,market:MARKET_ES[r.market]||r.market,selection:r.selection,player:r.player,side:r.side||null,line:r.line,bookmaker:r.best_book,odds:r.best_odds,tier:'B',payout:{stake_cop:0},bettable:false};
 p.selection_display=betDisplay(p);
 const quotes=Object.fromEntries(Object.entries(r.books).filter(([b,v])=>v).map(([b,v])=>[b,v.odds]));
 prepareBet(p,quotes)}catch(err){toast('No se pudo abrir: '+err.message,'error')}
}
function changeBetHouse(){const v=ledger.draft?.quotes[document.getElementById('bet-house').value];document.getElementById('bet-odds').value=v||'';updateBetPreview()}
function closeBetModal(){document.getElementById('bet-modal').hidden=true}
function updateBetPreview(){
 if(!ledger.draft)return;
 const p=ledger.draft.p,b=ledger.bank||{},stake=Number(document.getElementById('bet-stake').value),odds=Number(document.getElementById('bet-odds').value),house=document.getElementById('bet-house').value;
 const equity=Number(b.current_cop||0)+Number(b.in_play_cop||0),issues=[];
 const suggested=Number(p.payout?.stake_cop||0);
 if(stake>suggested&&p.prediction_id)issues.push('Monto superior a la sugerencia de '+moneyCO(suggested));
 if(p.prediction_id&&(!p.bettable||p.needs_review))issues.push('El modelo no lo habilita como ejecutable automático');
 if(p.prediction_id&&house!==p.bookmaker)issues.push('Casa diferente a la elegida por el modelo');
 if(stake>equity*Number(b.limits?.max_stake_pct||.02))issues.push('Supera el porcentaje sugerido por apuesta');
 if(Number(b.daily_exposure_cop||0)+stake>equity*Number(b.limits?.max_daily_exposure_pct||.15))issues.push('Supera la exposición diaria sugerida');
 if(!ledger.draft.quotes[house])issues.push('Sin cuota capturada para esta casa y contrato');
 if(p.odds&&Math.abs(odds-p.odds)/p.odds>.15)issues.push('Cuota diferente a la recomendada; revisa la línea');
 const playerKey=normPlayer(p),marketKey=p.market_code||p.market;
 if(playerKey&&Number((b.player_exposure||{})[playerKey]||0)+stake>equity*Number(b.limits?.max_player_exposure_pct??.05))issues.push('Supera la exposición sugerida por jugador');
 if(Number((b.market_exposure||{})[marketKey]||0)+stake>equity*Number(b.limits?.max_market_exposure_pct??.08))issues.push('Supera la exposición sugerida por mercado');
 const hard=!Number.isFinite(stake)||stake<=0||!Number.isFinite(odds)||odds<=1||stake>Number(b.current_cop||0);
 document.getElementById('bet-preview').innerHTML='<div><span>Disponible</span><b>'+moneyCO(b.current_cop)+'</b></div><div><span>Retorno si gana</span><b>'+moneyCO(stake*odds)+'</b></div><div><span>Ganancia si gana</span><b>'+moneyCO(stake*(odds-1))+'</b></div>'+(issues.length?'<p class="ledger-risk">'+issues.map(esc).join(' · ')+'</p>':'')+(stake>Number(b.current_cop||0)?'<p class="ledger-risk">El monto supera el saldo disponible. Ajusta el saldo real antes de registrarlo.</p>':'');
 document.getElementById('bet-save').disabled=hard||(issues.length>0&&!document.getElementById('bet-override').checked)||ledger.busy;
}
document.getElementById('bet-form').addEventListener('submit',async e=>{
 e.preventDefault();if(!ledger.draft||ledger.busy)return;
 const p=ledger.draft.p;ledger.busy=true;updateBetPreview();
 const payload={match_name:p.match_name||'NBA',bookmaker:document.getElementById('bet-house').value,
 market:p.market||p.market_code,market_code:p.market_code,selection:p.selection_display||betDisplay(p),player:p.player||null,side:p.side||null,line:p.line??null,
 odds:Number(document.getElementById('bet-odds').value),stake_cop:Number(document.getElementById('bet-stake').value),tier:p.tier||'B',
 match_key:p.match_key,prediction_id:p.prediction_id||null,operation_id:ledger.draft.operation_id,
 risk_override:document.getElementById('bet-override').checked,user_notes:document.getElementById('bet-notes').value,
 auto_settle:document.getElementById('bet-auto')?.checked||false};
 try{await fetchJson('/api/bets',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});closeBetModal();toast('Apuesta registrada en tu historial.');await Promise.all([loadBetLedger(),loadFinancials()])}
 catch(err){document.getElementById('bet-form-error').textContent=err.message}
 finally{ledger.busy=false;updateBetPreview()}
});
async function loadBetLedger(){
 if(!getToken()){document.getElementById('bet-history').innerHTML='<tr><td colspan="8" class="empty">Añade tu API_TOKEN para ver el historial privado.</td></tr>';return}
 try{
 const filter=document.getElementById('bet-filter').value;
 const [bank,data]=await Promise.all([fetchJson('/api/bankroll'),fetchJson('/api/bets?limit=200&status='+encodeURIComponent(filter))]);
 ledger.bank=bank;ledger.rows=data.bets||[];
 const won=Number(bank.won||0),lost=Number(bank.lost||0),rate=won+lost?won/(won+lost)*100:0;
 document.getElementById('pending-bets-count').textContent=String(bank.pending||0);
 document.getElementById('bet-kpis').innerHTML=[['Saldo disponible',moneyCO(bank.current_cop),'Pendiente: '+moneyCO(bank.in_play_cop)],['Aciertos',rate.toFixed(1)+'%',won+' ganadas · '+lost+' perdidas'],['Ganancia neta',moneyCO(bank.total_profit),'ROI '+Number(bank.roi_pct||0).toFixed(2)+'%'],['Registradas',String(bank.total_bets||0),String(bank.pending||0)+' pendientes']].map(([label,value,sub])=>'<div class="kpi-card"><span class="kpi-label">'+label+'</span><span class="kpi-val mono">'+value+'</span><span class="kpi-sub">'+sub+'</span></div>').join('');
 const names={WON:'Ganada',LOST:'Perdida',VOID:'Anulada',PENDING:'Pendiente'};
 document.getElementById('bet-history').innerHTML=ledger.rows.map(b=>'<tr><td class="mono">#'+b.id+'<small class="muted" style="display:block">'+esc(fmtDate(b.created_at))+'</small></td><td><b>'+esc(b.selection)+'</b><small class="muted" style="display:block">'+esc(b.match_name)+'</small><small class="muted" style="display:block">'+(b.risk_override?'Registro manual confirmado':b.prediction_id?'Vinculada al pronóstico':'Registro sin pronóstico')+'</small></td><td>'+esc(b.bookmaker)+'</td><td class="mono">'+fmtOdds(b.odds)+'</td><td class="mono">'+moneyCO(b.stake_cop)+'</td><td><span class="pill '+(b.status==='WON'?'a':b.status==='LOST'?'blocked':'paper')+'">'+names[b.status]+'</span></td><td class="mono '+(b.profit_cop>0?'green':b.profit_cop<0?'red':'muted')+'">'+moneyCO(b.profit_cop)+'</td><td>'+(b.status==='PENDING'?'<button class="btn" onclick="openSettleModal('+b.id+')">Liquidar</button>':'<span class="xs muted">'+esc(fmtDate(b.settled_at))+'</span>')+'</td></tr>').join('')||'<tr><td colspan="8" class="empty">Todavía no hay apuestas con este filtro. Usa Registrar bet en un pick o una cuota.</td></tr>';
 }catch(err){document.getElementById('bet-history').innerHTML='<tr><td colspan="8" class="empty">'+esc(err.message)+'</td></tr>'}
}
function openSettleModal(id){const b=ledger.rows.find(x=>x.id===id);if(!b)return;ledger.settling=id;document.getElementById('settle-selection').textContent='#'+id+' · '+b.selection+' · '+moneyCO(b.stake_cop);document.getElementById('settle-error').textContent='';document.getElementById('settle-modal').hidden=false}
function closeSettleModal(){document.getElementById('settle-modal').hidden=true}
document.getElementById('settle-form').addEventListener('submit',async e=>{e.preventDefault();const button=e.target.querySelector('[type=submit]');button.disabled=true;try{await fetchJson('/api/bets/'+ledger.settling+'/settle',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({result:document.getElementById('settle-result').value})});closeSettleModal();toast('Resultado guardado.');await Promise.all([loadBetLedger(),loadFinancials()])}catch(err){document.getElementById('settle-error').textContent=err.message}finally{button.disabled=false}});
async function openBankEditor(){if(!getToken()){openTokenModal();return}try{const b=await fetchJson('/api/bankroll');document.getElementById('bank-amount').value=b.current_cop;document.getElementById('bank-error').textContent='';document.getElementById('bank-modal').hidden=false}catch(err){toast(err.message,'error')}}
document.getElementById('bank-form').addEventListener('submit',async e=>{e.preventDefault();try{await fetchJson('/api/bankroll',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({current_cop:Number(document.getElementById('bank-amount').value)})});document.getElementById('bank-modal').hidden=true;await Promise.all([loadBetLedger(),loadFinancials()]);toast('Saldo disponible actualizado.')}catch(err){document.getElementById('bank-error').textContent=err.message}});
document.addEventListener('keydown',e=>{if(e.key==='Escape'){closeBetModal();closeSettleModal();document.getElementById('bank-modal').hidden=true}});
