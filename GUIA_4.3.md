# Prueba prospectiva 4.3

Esta versión es experimental. No hay evidencia suficiente de que supere a las casas. La auditoría original está en AUDITORIA_2026-12-13.md, en la carpeta del proyecto.

El primer inicio abre un período persistente de 14 días. Reiniciar no lo extiende. El modelo permanece fijo; cambiar su código o parámetros pausa las recomendaciones monetarias. Al terminar el período también se pausan; el seguimiento de resultados continúa.

## Uso

1. Abre http://127.0.0.1:8000 y conecta el API token de tu configuración local.
2. Revisa Inicio de la prueba, las señales y sus cuotas actuales. Registrar una apuesta no la envía a ninguna casa.
3. Para apuestas simples de partido completo, incluida prórroga, activa cierre automático. Las apuestas migradas conservan el cierre manual; puedes activarlo individualmente.
4. El sistema consulta cada cinco minutos. Exige dos finales coincidentes, separados por al menos dos minutos, y valida la identidad del partido. Usa NBA y ESPN como respaldo.
5. Ausencias, reglas especiales, errores de fuentes o resultados ambiguos requieren revisión. El saldo es un registro local; los pagos los determina la casa.

El equipo y WSL deben permanecer encendidos y sin suspensión. El arranque local es `./.venv/bin/python run_all.py --api-only`. Telegram no se inicia con ese comando. Los logs están en `logs/`.

## Cambios y límites

- Cuotas de un solo lado no habilitan una recomendación monetaria ni inventan un margen de la casa.
- Se corrigen marcas temporales de cuotas de cierre y se restringe la evaluación a resultados verificables.
- Se deshabilitan combinadas y bonos por rachas; se limita la contribución estadística y la exposición diaria predeterminada al 6%. Esto no garantiza un riesgo bajo ni beneficios.
- La liquidación es transaccional e idempotente; una corrección de resultado requiere revisión, no un segundo abono.
- La muestra disponible no demuestra ventaja. Dos semanas pueden seguir siendo insuficientes. El rendimiento histórico simulado no equivale a ganancias realizables.

Validación: 314 pruebas automatizadas aprobadas, con red externa bloqueada. Comprobación separada de ESPN con un partido real finalizado. La instalación anterior se conserva; la nueva usa una copia SQLite coherente de su historial, sin trasladar credenciales al ZIP de distribución.
