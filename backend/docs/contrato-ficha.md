# Contrato: la ficha de un asistente

La ficha es el resultado visual de un workflow o de una skill rápida, aparte del
informe. Es una plantilla de bloques guardada en el asistente
(`Skill.result_card`), así que cualquier asistente puede tener la suya, de
cualquier institución o sin ninguna.

Cada bloque apunta a un paso y muestra lo que la corrida ya trae. Cuando un paso
sólo escribe texto no hay estados ni categorías que dibujar: la ficha puede traer
su propia **síntesis**, tablas que se completan leyendo lo que los pasos
escribieron. De ahí salen tres consecuencias:

- **Rediseñarla cambia también cómo se ven las corridas anteriores.** Si usa una
  síntesis, a esas hay que prepararlas una vez (ver «Síntesis»).
- No es parte de la definición: no crea versión ni cambia la huella
  (`apps/skill/definition.py`).
- La institución pone el estilo. De su configuración salen el logo y el color y, si
  tiene plantilla de informe (`report_template`), también el membrete, la tipografía y
  el color de los títulos: `branding.primary_color` manda sobre el de la plantilla. Los
  renglones del membrete van sólo en la ficha del asistente de informe; en las demás
  dicen la institución y el asistente. La ficha no guarda colores, sólo tonos.

Código: `apps/skill/result_card.py` (catálogo y validación),
`apps/skill/card_synthesis.py` (la síntesis de una corrida),
`apps/skill/result_card_prompt.py` (diseño por pedido). El dibujo es del front
(`lib/ficha-vista.ts`, `components/ficha/`), en pantalla y en PDF.

## La ficha de CAF

El marco `caf-datbc` conserva su ficha fija en el portal: sus determinaciones se
recalculan con las reglas de la DATBC, y un bloque sólo muestra lo que el
análisis dejó escrito. Una ficha diseñada en un workflow de CAF se ve en la
plataforma, no en el portal.

## Plantilla

Un asistente puede tener hasta seis fichas: una para decidir, otra con todo el
análisis. Se guardan juntas.

```json
{
  "version": 2,
  "cards": [
    {
      "name": "Ejecutiva",
      "title": "Evaluación de salvaguardas",
      "subtitle": "Ficha de la operación",
      "blocks": [
        {
          "type": "semaforo", "title": "Lo que no cumple", "width": "completo",
          "step": "Criterios ambientales",
          "filter": {"match": "todas", "conditions": [{"column": "resultado", "op": "distinto", "value": "Cumple"}]},
          "sort": {"column": "resultado", "order": "asc"}, "max_rows": 5,
          "label_column": "criterio", "value_column": "resultado", "detail_column": "fundamento",
          "tones": [{"value": "Cumple", "tone": "ok"}, {"value": "No cumple", "tone": "critico"}]
        }
      ]
    }
  ],
  "synthesis": []
}
```

`align` alinea los párrafos de toda la ficha, en pantalla y en el PDF: `izquierda` (lo
que rige sin la clave) o `justificado`. Los títulos y las tablas no cambian.

`name` distingue una ficha de las otras y no se repite. Todo bloque lleva `type`,
`title`, `width` (`completo`, `medio`, `tercio`) e `icon` (uno de `ICONS`, o
vacío).

| `type` | Qué muestra | Claves propias |
|---|---|---|
| `recorrido` | Los ítems como puntos de un camino, con su estado; al tocar uno, su detalle | `step`, `filter`, `sort`, `max_rows`, `label_column`, `value_column`, `detail_column`, `missing_column`, `group_column`, `tones` |
| `tarjetas` | Una tarjeta por ítem, con contadores que filtran | las mismas; `value_column` es opcional |
| `matriz` | Un cuadro de colores que cruza dos columnas | `step`, `filter`, `label_column` (filas), `group_column` (columnas), `value_column`, `detail_column`, `tones` |
| `linea` | Hitos en una línea de tiempo | `step`, `filter`, `max_rows`, `label_column`, `date_column`, `value_column`, `detail_column`, `tones` |
| `bandera` | La bandera y el nombre del país, o de los países | `step`, `filter`, `value_column` |
| `avance` | Qué parte del total está en cada estado | `step`, `filter`, `value_column`, `tones` |
| `veredicto` | La conclusión, destacada | `step`, `filter`, `sort`, `value_column`, `detail_column`, `tones` |
| `dato` | Uno o más valores de **una** fila | `step`, `filter`, `sort`, `columns` |
| `indicador` | Un número calculado | `step`, `filter`, `measure`, `column`, `unit` |
| `semaforo` | Una fila por criterio, con su estado | `step`, `filter`, `sort`, `max_rows`, `label_column`, `value_column`, `detail_column`, `tones` |
| `grafico` | Barras o dona | `step`, `filter`, `max_rows`, `chart`, `group_column`, `measure`, `column` |
| `tabla` | Columnas elegidas de una tabla | `step`, `filter`, `sort`, `max_rows`, `columns` |
| `lista` | Un punto por fila | `step`, `filter`, `sort`, `max_rows`, `label_column`, `text_column` |
| `texto` | El texto de un paso, o un apartado | `step`, `heading`, `extent` |
| `analisis` | Todos los pasos, menos los excluidos | `exclude`, `extent` |
| `fuentes` | Los documentos citados | `step` |
| `seccion` | Un título que separa partes | `text` |
| `nota` | Un texto fijo | `text` |

- `measure`: `filas`, `suma`, `promedio`. `chart`: `barras`, `dona`. `extent`:
  `completo`, `resumen`.
- Tonos: `ok`, `atencion`, `brecha`, `critico`, `pendiente`, `neutro`.
- `step` es el **título** del paso, no su id: guardar un workflow borra y recrea
  los pasos. En una skill rápida es `""`. Si se renombra un paso, la ficha lo
  sigue por posición.
- `analisis` guarda lo que **no** va: un paso que se agregue después al workflow
  aparece solo.
- `heading` es un apartado del texto; vacío es todo. Si una corrida no lo trae,
  el bloque lo dice.
- `max_rows` en `0` son todas.
- `date_column` tiene que ser de tipo `date`. Una fila sin fecha completa va aparte,
  con lo que diga: no se supone el día.
- `bandera` sin `step` ni `value_column` muestra el país de la operación, que viene en
  `context_country` del detalle de la corrida (vacío si no tiene). Con una columna, los
  países que nombre. El front reconoce los nombres en español, inglés y portugués; uno
  que no reconoce va escrito, sin bandera.
- `missing_column` es lo que falta para confirmar un ítem. «Nada» o «No aplica» no
  cuentan como faltante.

### Filtro y orden

`filter` es `null` o `{match, conditions}`: `match` es `todas` o `alguna`, y cada
condición es `{column, op, value}`.

| `op` | Vale para |
|---|---|
| `igual`, `distinto` | cualquier columna |
| `contiene` | texto |
| `mayor`, `menor`, `desde`, `hasta` | números (`"1000.5"`) y fechas (`AAAA-MM-DD`) |
| `con_dato`, `sin_dato` | cualquier columna, con `value` vacío |

Una celda que no se puede comparar queda afuera: no se supone de qué lado cae.
`sort` es `null` o `{column, order}` (`asc`, `desc`). Una columna de valores
cerrados se ordena como están declarados, y las celdas vacías van al final.

### Síntesis

`synthesis` son hasta cuatro tablas, `[{name, instructions, columns}]`, con
`columns` como las de `table_schema`. Los bloques las usan como a un paso:
`"step": "<name>"`, así que `name` no puede repetir el título de uno.

- Las completa **una** llamada al modelo al terminar la corrida, que lee sólo lo que
  los pasos escribieron. No es un paso del workflow, no va en el informe y no crea
  versión. Si falla, la corrida termina igual.
- No inventa: lo que el análisis no dice queda vacío. Cada fila lleva el paso del que
  sale y una frase textual, que se guarda sólo si está escrita tal cual en ese paso.
- Queda en la corrida, en `output_structured.synthesis`:
  `{definition, tables: [{name, table, origins}]}`, con `origins` alineado a las filas
  (`{step, quote}` o `null`).
- `synthesis_state`, en el detalle de una corrida, dice cómo está: `""` (la ficha no
  usa ninguna), `ready`, `missing` (nunca se hizo) o `stale` (se hizo con otra
  definición).

### Fichas de la versión 1

La primera versión guardaba una sola ficha, con filtros de una condición. Se
convierte al leerla (`upgrade_card`), sin migración: las respuestas son siempre
versión 2.

**Un tipo de bloque nuevo, como un cambio de versión, se publica primero en el
front**: el anterior no sabe dibujarlo y se rompe. Y el back anterior rechaza las
claves que no conoce, así que el front manda `icon` y `synthesis` sólo si dicen algo.

## Endpoints

### `GET /api/skills/{slug}/result-card/`

`{card, sources, can_edit, can_suggest}`. `card` son las fichas guardadas, o
`null` si no tiene. `sources` son los pasos con sus columnas y, en los de texto,
los apartados que piden las instrucciones (`headings`): de ahí elige el editor.

### `PUT /api/skills/{slug}/result-card/`

`{"card": {"version": 2, "cards": […], "synthesis": […]}}`, o `{"card": null}` para quitarlas.
**400** con los errores (`cards[0].blocks[2].column: …`) si un bloque apunta a un
paso o a una columna que no existe. Auditoría: `skill.result_card.changed`.

### `POST /api/skills/executions/{id}/synthesis/`

Prepara la síntesis de una corrida terminada, y responde `{synthesis}`.

- Con `{}` usa la definición guardada en el asistente y la guarda en la corrida: es lo
  que hace el botón «Preparar la ficha». La puede pedir quien puede continuar la
  corrida.
- Con `{"synthesis": […]}` prueba un borrador **sin guardar nada**. Es para el editor:
  hay que poder editar el asistente.

**409** si la corrida no terminó o la ficha no usa ninguna; **422** y **502** como en
las sugerencias.

### Sugerencias de la IA

Ninguna guarda: lo que devuelven es un borrador para revisar en el editor.

| Endpoint | Recibe | Responde |
|---|---|---|
| `POST /api/skills/{slug}/result-card/suggest/` | `{prompt, card?, synthesis?}` | `{card, synthesis, missing}` |
| `POST /api/skills/{slug}/result-card/suggest-prompt/` | `{card?, synthesis?}` | `{ideas: [{name, prompt}]}` |
| `POST /api/skills/suggest-columns/` | `{name, title, instructions, columns, need}` | `{columns}` |

- `suggest` arma o cambia **una** ficha; `card` es la que se está editando.
  Propone primero los bloques visuales y, si los pasos sólo escriben texto, la
  síntesis que hace falta para dibujarlos; `synthesis` vuelve entera, con lo que ya
  había. `missing` es lo que se pidió y el análisis no trae. Pasa por la misma validación
  que el `PUT`, con un reintento.
- `suggest-prompt` escribe el pedido a partir del propio workflow.
- `suggest-columns` propone columnas nuevas para un paso que devuelve una tabla,
  con la forma de `table_schema`. Recibe el paso como está en el editor, así que
  sirve para un workflow sin guardar.

Al modelo va sólo la definición: títulos, columnas, apartados y el comienzo de las
instrucciones de cada paso. Nunca los datos de una corrida; la síntesis sí los lee,
porque de eso se trata.

| Código | Cuándo |
|---|---|
| 400 | falta el pedido |
| 403 | no puede editar el asistente o no puede ejecutar asistentes |
| 422 | no se pudo armar una propuesta válida |
| 502 | falló el proveedor del modelo |

`FICHA_ESFUERZO` (variable de entorno, por defecto `low`) es el esfuerzo del
modelo.

## En otras respuestas

- `Skill.has_result_card`: si tiene alguna ficha.
- Detalle de una corrida: `result_card` (las fichas **actuales** del asistente) y
  `skill_organization_slug`, `synthesis_state` y `context_country`. No van en los listados.
