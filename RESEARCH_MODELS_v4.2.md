# Fundamento y protocolo de evaluación

## Fuentes primarias consultadas
1. Ho, K.-W. *A Bayesian Negative Binomial-Bernoulli Model with Tensor Decomposition: Application to Jointly Analyzing Shot Attempts and Shot Successes in Basketball Games*. Journal of Data Science. [Artículo y código de los autores](https://jds-online.org/journal/JDS/article/1440/info).
   El trabajo modela conjuntamente intentos y aciertos usando datos de tiros NBA. Respalda estudiar volumen y eficiencia por separado. El bot conserva un modelo de volumen 3PA y eficiencia Beta-Binomial; no implementa la descomposición tensorial completa del artículo ni atribuye a ese trabajo una rentabilidad de props.

2. Walsh y Joshi. *Corrigendum to “Machine learning for sports betting: should model selection be based on accuracy or calibration?”*. [Corrección publicada por los autores](https://researchportal.bath.ac.uk/en/publications/corrigendum-to-machine-learning-for-sports-betting-should-model-s/).
   La corrección describe errores en ingeniería de variables y revisa sustancialmente las rentabilidades originalmente publicadas. Motiva mantener pruebas, separación temporal y evaluación probabilística. Una buena calibración no basta para asegurar que Kelly sea rentable.

3. The Odds API. [Documentación V4](https://the-odds-api.com/liveapi/guides/v4/index.html) y [casas disponibles](https://the-odds-api.com/sports-odds-data/bookmaker-apis.html).
   Se utiliza el endpoint de eventos para props y las cabeceras oficiales de consumo. La lista internacional no incluye las cuatro fuentes colombianas; se mantienen fuentes y etiquetas separadas.

## Protocolo de props
Para cada jugador y partido evaluado, se reconstruyen minutos, tasas, volumen y distribuciones usando solo partidos anteriores. Las líneas sintéticas .5 se derivan del historial anterior. Los pesos candidatos se calculan sobre las primeras jornadas, y se prueban sobre fechas posteriores. Se exige muestra mínima y una mejora Brier cuyo intervalo bootstrap por jornada sea positivo, ajustado por los ocho mercados. El modelo actual conserva al menos 60% de peso.

El resultado permite comparar familias probabilísticas. La validación prospectiva y el CLV de cuotas reales permanecen separados. El laboratorio no transforma un porcentaje de clasificación en una promesa de aciertos de apuestas.

## Resultado inicial con los snapshots del usuario
- 150 jugadores; 10.351 predicciones entre ocho mercados.
- Rebotes + asistencias: Brier actual 0,24844; ensamble 0,24660; log-loss 0,69001 frente a 0,68631; 745 observaciones posteriores al corte en 12 jornadas.
- Pesos R+A: 60% actual, 20,31% Poisson y 19,69% binomial negativa. Intervalo ajustado de mejora Brier: [0,00053; 0,00354].
- En puntos, rebotes, asistencias, triples, PRA, P+R y P+A se conserva el modelo actual según el criterio predefinido.
- Triples: Brier del modelo actual 0,23592 sobre 704 observaciones; el ensamble propuesto no supera el criterio de reemplazo.

## Equipos
310 partidos oficiales válidos. Tras el período inicial, se evalúan modelos con estado estrictamente anterior a cada jornada. El corte final deja 114 partidos para evaluación. Brier Elo 0,24063; ridge + Normal 0,23627; ensamble 0,23793. MAE del margen 10,17 puntos y del total 15,89 puntos.

Estas mediciones no incorporan cuotas históricas de spreads o moneyline. Las proyecciones de partido quedan identificadas como estudio en papel, con intervalos de margen y muestras visibles.
