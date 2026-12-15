/* Pregame visibility is evaluated against the clock, independently of refresh. */
(function(root){
 const blocked=new Set(['in','post','live','finished','final','completed','cancelled','canceled']);
 function dayKey(value){const date=new Date(value);if(!Number.isFinite(date.getTime()))return null;
  const parts=new Intl.DateTimeFormat('en-US',{timeZone:'America/Bogota',year:'numeric',month:'2-digit',day:'2-digit'}).formatToParts(date);
  const get=t=>parts.find(p=>p.type===t).value;return get('year')+'-'+get('month')+'-'+get('day');}
 function matches(p,scope='today',now=Date.now()){
  const start=Date.parse(p?.start_time||'');
  if(!Number.isFinite(start)||start<=now||p.is_live||blocked.has(String(p.game_state||p.status||'').toLowerCase()))return false;
  return scope==='all'||dayKey(start)===(scope==='today'?dayKey(now):scope);
 }
 const api=Object.freeze({dayKey,matches});
 if(typeof module==='object'&&module.exports)module.exports=api;else root.PickSchedule=api;
})(typeof window==='undefined'?globalThis:window);
