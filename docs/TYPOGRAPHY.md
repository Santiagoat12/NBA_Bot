# Tipografía y acabado visual del dashboard

## Decisión

Se mantiene la paleta oscura editorial, los tokens semánticos y el sprite SVG local.
La familia principal del producto pasa a **Plus Jakarta Sans** (variable, pesos
400–800, subconjunto latin, un único WOFF2 local de 27 KB) para títulos,
navegación, tarjetas, formularios, botones y texto largo.

La fuente monoespaciada local (`Cascadia Mono`, `JetBrains Mono`, `Consolas`) se
reserva para cifras tabulares de tablas, probabilidades/cuotas cuando ya estaban
marcadas con `.mono`, timestamps compactos, IDs y códigos técnicos. Los valores
grandes de KPI y tarjetas usan la familia principal con `font-variant-numeric:
tabular-nums` para conservar alineación sin convertir la interfaz en una consola.

## Comparación realizada con capturas reales

Se compararon dos familias candidatas sobre el dashboard real, cargadas como
WOFF2 locales y con las mismas variables CSS:

1. **Manrope** (latin WOFF2, 24.5 KB): geométrica y neutra; los títulos se ven
   firmes, pero el ancho de la marca fuerza corte en la barra lateral a 236 px y
   el conjunto se percibe más técnico/frío en tarjetas densas.
2. **Plus Jakarta Sans** (latin WOFF2, 27.3 KB): humanista-geométrica, con
   contraformas abiertas y curvas más cálidas; mejora la lectura de párrafos y
   metadatos pequeños sin perder autoridad en títulos ni alineación numérica.

La comparación visual se hizo antes de fijar el CSS final, con capturas de
Observabilidad a escritorio y la vista móvil de 390 px; la opción elegida fue
Plus Jakarta Sans. En la entrega final se adjuntan las rutas de las capturas
antes/después de Observabilidad, tarjeta de pick, tabla densa y móvil.

## Licencia y carga local

- Archivo en el proyecto: `api/static/fonts/plus-jakarta-sans-latin.woff2`
- Licencia: **SIL Open Font License 1.1**, copia íntegra en
  `api/static/fonts/PlusJakartaSans-OFL.txt`.
- Copyright: 2020 The Plus Jakarta Sans Project Authors
  (https://github.com/tokotype/PlusJakartaSans).
- La declaración `@font-face` está en `api/static/theme.css`, usa una ruta local
  `/static/fonts/...` y `font-display: swap`.
- Fallbacks locales:
  `"Plus Jakarta Sans", "Segoe UI Variable Display/Text", "Segoe UI", system-ui, -apple-system, sans-serif`.
- No hay CDN, `@import` remoto ni llamadas a `fonts.googleapis.com` /
  `fonts.gstatic.com`. La aplicación funciona sin red para cargar tipografía.

## Ajustes aplicados

- Tokens de tamaño: `--text-xs` 0.78 rem, `--text-sm` 0.87 rem, `--text-base`
  0.95 rem, `--text-lg` 1.15 rem, `--text-xl` 1.45 rem.
- Alturas de línea: `--leading-tight` 1.22, `--leading-normal` 1.58,
  `--leading-reading` 1.66; ancho de lectura limitado a ~66–74 caracteres en
  párrafos explicativos.
- Navegación, botones, badges, tablas, tarjetas, modales, Observabilidad y
  vistas heredadas subieron sus tamaños mínimos visibles y redujeron el uso de
  mayúsculas/letter-spacing excesivo.
- Se corrigió el español mecánico en Observabilidad (`1 de 2 equipos`, `1
  conflicto`, `0 pendientes`, etc.) y las referencias internas como `R7` quedaron
  en el detalle técnico desplegable, no en la alerta principal.
- El wordmark de la barra lateral permanece en una línea y la navegación mantiene
  el menú colapsable móvil, el foco visible y `prefers-reduced-motion`.
