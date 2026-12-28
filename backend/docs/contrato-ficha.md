# Contrato: la ficha de un asistente

La ficha es el resultado visual de un workflow o de una skill rápida, aparte del
informe. Es una plantilla de bloques guardada en el asistente
(`Skill.result_card`), así que cualquier asistente puede tener la suya, de
cualquier institución o sin ninguna.

No genera contenido ni vuelve a llamar al modelo: cada bloque apunta a un paso y
muestra lo que la corrida ya trae. De ahí salen tres consecuencias:

- **Rediseñarla cambia también cómo se ven las corridas anteriores.**
- No es parte de la definición: no crea versión ni cambia la huella
  (`apps/skill/definition.py`).
- La institución pone el estilo (logo y color de su configuración). La plantilla
  no guarda colores, sólo tonos.

Código: `apps/skill/result_card.py` (catálogo y validación),
`apps/skill/result_card_prompt.py` (diseño por pedido). El dibujo es del front
(`lib/ficha.ts`, `components/ficha/`).

## La ficha de CAF

El marco `caf-datbc` conserva su ficha fija en el portal: sus determinaciones se
recalculan con las reglas de la DATBC, y un bloque sólo muestra lo que el
análisis dejó escrito. Una ficha diseñada en un workflow de CAF se ve en la
plataforma, no en el portal.

## Plantilla

```json
{
  "version": 1,
  "title": "Evaluación de salvaguardas",
  "subtitle": "Ficha de la operación",
  "blocks": [
    {
      "type": "semaforo", "title": "Criterios", "width": "completo",
      "step": "Criterios ambientales", "filter": null,
      "label_column": "criterio", "value_column": "resultado", "detail_column": "fundamento",
      "tones": [{"value": "Cumple", "tone": "ok"}, {"value": "No cumple", "tone": "critico"}]
    }
  ]
}
```

Todo bloque lleva `type`, `title` y `width` (`completo`, `medio`, `tercio`).

| `type` | Qué muestra | Claves propias |
|---|---|---|
| `veredicto` | La conclusión, destacada | `step`, `filter`, `value_column`, `detail_column`, `tones` |
| `semaforo` | Una fila por criterio, con su estado | `step`, `filter`, `label_column`, `value_column`, `detail_column`, `tones` |
| `indicador` | Un número | `step`, `filter`, `measure`, `column`, `unit` |
| `grafico` | Barras o dona | `step`, `filter`, `chart`, `group_column`, `measure`, `column` |
| `tabla` | Columnas elegidas de una tabla | `step`, `filter`, `columns`, `max_rows` |
| `lista` | Un punto por fila | `step`, `filter`, `label_column`, `text_column` |
| `texto` | El texto de un paso | `step`, `extent` |
| `fuentes` | Los documentos citados | `step` |
| `nota` | Un texto fijo | `text` |

- `measure`: `filas`, `suma`, `promedio`. `chart`: `barras`, `dona`. `extent`:
  `completo`, `resumen`.
- Tonos: `ok`, `atencion`, `brecha`, `critico`, `pendiente`, `neutro`.
- `step` es el **título** del paso, no su id: guardar un workflow borra y recrea
  los pasos. En una skill rápida es `""`. Si se renombra un paso, la ficha lo
  sigue por posición.

## Endpoints

### `GET /api/skills/{slug}/result-card/`

`{card, sources, can_edit, can_suggest}`. `card` es `null` si no tiene.
`sources` son los pasos con sus columnas: de ahí elige el editor.

### `PUT /api/skills/{slug}/result-card/`

`{"card": {…}}`, o `{"card": null}` para quitarla. **400** con los errores si un
bloque apunta a un paso o a una columna que no existe. Auditoría:
`skill.result_card.changed`.

### `POST /api/skills/{slug}/result-card/suggest/`

`{"prompt": "…", "card": {…}}`; `card` es opcional y sirve para pedir cambios
sobre la actual. Responde `{card, missing}` y **no guarda**: quien edita la
revisa y la guarda con `PUT`. `missing` es lo que se pidió y ningún paso trae.

Al modelo van el pedido, los títulos de los pasos y sus columnas, nunca datos de
corridas. Lo que devuelve pasa por la misma validación que el `PUT`, con un
reintento.

| Código | Cuándo |
|---|---|
| 400 | falta el pedido o la ficha enviada no es válida |
| 403 | sin permiso para editar el asistente |
| 422 | no se pudo armar una ficha válida con ese pedido |
| 502 | falló el proveedor del modelo |

`FICHA_ESFUERZO` (variable de entorno, por defecto `low`) es el esfuerzo del
modelo.

## En otras respuestas

- `Skill.has_result_card`: si tiene ficha.
- Detalle de una corrida: `result_card` (la plantilla **actual** del asistente) y
  `skill_organization_slug`. No van en los listados.
