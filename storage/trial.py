"""One prospective trial, persisted across restarts; no automatic retuning."""
from datetime import datetime,timedelta,timezone
from utils.model_identity import model_fingerprint
import config


class TrialStore:
    def _init_trial_schema(self,conn):
        conn.execute('''CREATE TABLE IF NOT EXISTS trial_run (
          id INTEGER PRIMARY KEY CHECK(id=1), started_at TEXT NOT NULL,
          ends_at TEXT NOT NULL, fingerprint TEXT NOT NULL, policy TEXT NOT NULL)''')

    def start_trial_once(self,now=None):
        now=now or datetime.now(timezone.utc)
        fingerprint=model_fingerprint()
        with self._transaction() as conn:
            conn.execute('INSERT OR IGNORE INTO trial_run VALUES (1,?,?,?,?)',
                         (now.isoformat(),(now+timedelta(days=config.TRIAL_DAYS)).isoformat(),fingerprint,config.MODEL_POLICY))
        return self.trial_status(now)

    def trial_status(self,now=None):
        now=now or datetime.now(timezone.utc)
        conn=self._connect()
        try:row=conn.execute('SELECT * FROM trial_run WHERE id=1').fetchone()
        finally:conn.close()
        if not row:return dict(state='not_started',started_at=None,ends_at=None,day=0,days=config.TRIAL_DAYS,compatible=True)
        same=row['fingerprint']==model_fingerprint()
        end=datetime.fromisoformat(row['ends_at']);start=datetime.fromisoformat(row['started_at'])
        state='changed' if not same else 'finished' if now>=end else 'active'
        return dict(state=state,started_at=row['started_at'],ends_at=row['ends_at'],
                    day=min(config.TRIAL_DAYS,max(1,(now-start).days+1)),days=config.TRIAL_DAYS,
                    compatible=same,policy=row['policy'],experimental=True,
                    message={'active':'Prueba experimental: ventaja aún no demostrada',
                             'changed':'Modelo o parámetros cambiaron; recomendaciones pausadas',
                             'finished':'Prueba terminada: revisa resultados antes de continuar'}[state])
