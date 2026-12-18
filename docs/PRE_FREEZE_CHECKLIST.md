# Lista previa al congelamiento (sanitizada)

Checklist operativo para una futura decisión explícita de congelar/rebaseline
y activar un trial prospectivo. **No ejecuta nada en este bloque**: el trial de
staging sigue `closed` / `not_activated`, el baseline 1874 sigue incompatible y
no se sincronizó staging ni se hizo rebaseline ni activación. Sustituye las
rutas/identificadores entre `<>` por los de tu entorno.

## 1. Estado de partida que debe verificarse

- [ ] **Baseline 1874 incompatible:** el baseline congelado 1874 conserva
  fingerprint `4ea88df1f522d7153f8c203cb784747cd3233a91ce1973537ece4fbb07c6a466`;
  staging tiene fingerprint efectivo `a3d944867c46289a80323582392b5eaa5d7001cd73b1c8fd20f60baa89ff433c`
  (tras Fases 13–19) y el checkout con `models/hybrid_engine.py` de cierre B
  tiene un fingerprint nuevo por bytes de `models/` sin cambio de `p_final`
  (`fa23b05f…` con defaults del checkout; no es el fingerprint de staging).
  No asumir compatibilidad: `baseline_compatibility_v1` debe declarar el
  mismatch y no rebaselinearse automáticamente.
- [ ] **Trial no activo:** `trial_run` cerrado sin `experiment_id` activo,
  `trial_history`/`experiment_seed` correspondientes, sin `active_weights`
  aplicados; `/api/trial` responde `closed`/`not_activated` y las
  recomendaciones están pausadas (`$0 COP` de stake operativo permitido).
- [ ] **Preflight fresco:** ejecutar `tools/trial_preflight.py` en solo lectura
  contra la copia/DB de trabajo y obtener un reporte `READY` fresco (no de un
  snapshot viejo) **después** de cualquier sincronización/rebaseline; si falla,
  detenerse y corregir la causa sin activar.
- [ ] **R8 en vivo:** verificar con proveedores en vivo que resultados finales
  pueden confirmarse por acuerdo independiente NBA (`stats.nba.com` V3) + ESPN
  (identidad, horario, marcador y boxscore). Un proveedor faltante deja
  `pending`; un desacuerdo deja `review`; nunca confirmar por tiempo
  transcurrido. Revisar también que el partido/mercado no sea ambiguo.
- [ ] **Fuentes frescas:** confirmar calendario, cuotas locales, estadísticas,
  lesiones/disponibilidad oficial R7 (`availability_both_teams_submitted_v1`:
  ambos equipos con reporte oficial `submitted`, fresco y previo a emisión) y
  las fuentes auxiliares necesarias; un proveedor caído no se rellena con
  señales fabricadas.
- [ ] **Respaldo posterior a Fases 18 y 19:** la copia local de respaldo
  existente es anterior a los cambios de Fases 18 y 19 (código, estáticos,
  tests, documentación, evidencia y checkpoints) y tiene copia externa y prueba
  de restauración pendientes. Actualizar la copia local, trasladar la carpeta
  privada completa fuera del disco a formatear y ejecutar una prueba de
  restauración/hashes **antes** de congelar/formatear o modificar staging.
  No tocar la instalación histórica ni sus respaldos.

## 2. Orden de pasos (solo tras decisión explícita del operador)

1. **Recolectar y archivar resultados del modelo anterior.** Ejecutar la
   recolección/verificación R8 y la reevaluación sobre una copia consistente
   nueva (wrapper existente) para las emisiones del fingerprint anterior
   (staging actual `a3d944…`) y archivar los resultados, artefactos, informes y
   copias fuera de staging. No consultar el holdout para elegir versiones; en
   este bloque el evaluador v3 es exploratorio y no produce confirmación.
   Documentar qué resultados quedan confirmados R8 y cuáles pendientes/en
   revisión.
2. **Fila de fingerprints diagnósticos anteriores (889 filas):** conservarlas
   como evidencia inmutable y **no reincorporarlas** al análisis del modelo
   nuevo. Están distribuidas en `8c506b60…` (73), `f4f4ecb7…` (75),
   `4ea88df1…` (220), `4af5cd96…` (23) y `cb4123eb…` (498); su comparabilidad
   con el vigente es indeterminada (cambios de Fases 13–17 sin replay
   histórico ejecutable, y `8c506`/`f4f4` sin manifiesto/config durable). Si se
   necesita auditarlas, usar `--runtime-root` con la identidad/configuración de
   su runtime de origen y reportarlas como excluidas por fingerprint; nunca
   contarlas como ausencia de datos ni mezclarlas en el trial nuevo.
3. **Bloque explícito de sincronización de staging (solo si se decide):**
   respaldar staging y su `.env` (sin modificarlo), copiar únicamente
   código/estáticos/tests/documentación revisados desde el checkout al staging
   aislado, excluir `.env`, SQLite, evidencia, ledgers, backups y archivos
   privados, y verificar hashes/versión. Detener la API de staging de forma
   segura antes de sincronizar/rebasar; nunca copiar staging sobre la histórica
   ni viceversa. Este bloque **no se ejecutó** en cierre B.
4. **Rebaseline explícito (solo si se decide):** tras archivar lo anterior,
   sincronizar y revisar los cambios de fingerprint, ejecutar el flujo
   explícito de congelación de baseline (`tools/freeze_baseline.py` con
   `--rebaseline` y motivo documentado según su CLI) registrando snapshot,
   fingerprint y manifiesto; nunca rebaseline automático desde API, refresh,
   dashboard o tests. Verificar después que el baseline nuevo es compatible.
   **No ejecutado** en cierre B.
5. **Activación explícita (solo si se decide):** con baseline compatible y
   preflight fresco `READY`, ejecutar el comando administrativo explícito
   `tools/start_prospective_trial.py --activate --preflight <reporte> --reason <motivo>`
   según `docs/PREFLIGHT_ACTIVATION.md`; confirmar `experiment_id`, ventana de
   14 días, política congelada y que ninguna API/refresh/scheduler inicia el
   trial por sí solo. **No ejecutado** en cierre B. Mantener `active_weights`
   sin cambios y no activar schedulers sin revisión operativa
   (`docs/DAILY_RUNBOOK.md`).

## 3. Después del congelamiento

- [ ] Vigilar `trial_status`: cualquier cambio de código/configuración cubierto
  por el fingerprint durante el experimento pausa recomendaciones
  (`state=changed`), no cierra ni reescribe el trial; no “arreglar” el
  fingerprint en caliente ni rebaselinear sin decisión explícita.
- [ ] Mantener inmutables snapshots, evidencia R8, predicciones/observaciones y
  baselines; los cambios de datos/linaje son aditivos e idempotentes.
- [ ] Registrar decisiones, motivo, commit, hashes, preflight y resultados de
  verificación en los checkpoints privados sin borrar decisiones históricas.
- [ ] No afirmar superioridad predictiva ni rentabilidad sin evidencia
  prospectiva suficiente; el holdout confirmatorio sigue deshabilitado hasta
  aprobar la simulación de suficiencia descrita en
  `docs/METODOLOGIA_SELECCION.md`/`docs/REVALUACION_DIAGNOSTICA.md`.
