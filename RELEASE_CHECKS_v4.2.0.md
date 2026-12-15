# Verificación v4.2.0

Fecha: 2026-12-02, America/Bogota.

- 219 pruebas aprobadas. Una advertencia de deprecación del cliente de pruebas FastAPI/Starlette; sin errores.
- Dependencias verificadas con pip check y scripts JavaScript comprobados con Node.
- Refresh real completado en 192,5 segundos: 15 partidos; cuotas de las cuatro fuentes y cobertura parcial visible.
- Referencia Odds API: 11 créditos consumidos durante la integración; 445 restantes en la última respuesta. GET no consulta al proveedor. Caché y reserva de presupuesto verificadas.
- Laboratorio de props: 150 jugadores, 10.351 observaciones temporales, ocho mercados. Solo R+A superó el criterio de promoción: Brier 0,2484 → 0,2466 sobre 745 observaciones posteriores en 12 jornadas. Mezcla 60% actual, 20,31% Poisson y 19,69% binomial negativa. Las líneas sintéticas no miden rentabilidad.
- Equipos: 310 partidos oficiales; 114 en evaluación posterior. MAE de margen 10,17; MAE total 15,89. Proyecciones en papel, sin stake monetario.
- Prueba de navegador con base temporal: registro de 500 COP a 1,42, liquidación ganada, saldo 30.210, ganancia 210 y ROI 42%. Estos registros no están en la base del usuario.
- Interfaz inspeccionada: comparador, cobertura, tarjetas compactas, laboratorio y registro. Horarios explícitos America/Bogota.
- Credenciales configuradas solo en .env privado. Token de Telegram validado y chat vinculado tras /start del usuario. El paquete distribuible excluye credenciales, datos y logs.
