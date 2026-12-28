"""
Lo que Claude propone alrededor de la ficha de un asistente.

- ``suggest_card``: la ficha, a partir de un pedido.
- ``suggest_prompts``: el pedido, a partir del propio workflow.
- ``suggest_columns``: las columnas que un paso tiene que devolver para que la
  ficha pueda mostrar lo que hace falta.

El modelo no diseña libremente: elige y ordena bloques del catálogo
(``result_card.BLOCK_FIELDS``) sobre los datos que el workflow produce. Lo que
devuelve pasa por la misma validación que una ficha hecha a mano y **nada se
guarda**: son borradores que alguien revisa en el editor.

Sólo viaja la definición (pasos, instrucciones y columnas), nunca el contenido
de una corrida: diseñar no necesita los datos de ninguna operación.

El esquema de cada respuesta es fijo. Los pasos van con una clave corta (``p1``)
que se traduce acá: un ``enum`` con los títulos obligaría a compilar un esquema
por workflow y el modelo puede cambiarles las mayúsculas.
"""
from __future__ import annotations

import json
import os
import re

from django.utils.text import slugify

from apps.document.utils.llm import (
    ROLE_BALANCED,
    anthropic_structured_completion,
    is_anthropic_model,
    resolve_model,
)
from apps.skill.result_card import (
    BLOCK_FIELDS,
    CHARTS,
    EXTENTS,
    MATCHES,
    MAX_NAME,
    MEASURES,
    OPERATORS,
    ORDERS,
    WIDTHS,
    validate_card,
)
from apps.skill.models import SkillType
from apps.skill.table_schema import TABLE_COLUMN_TYPES, TableSchemaError, normalize_table_schema
from apps.user.institution_config import TONES

MAX_PROMPT = 4000
# De cada paso alcanza con el comienzo: es para saber de qué se trata.
_MAX_INSTRUCTIONS = 500
_TIMEOUT = 120.0
_MAX_TOKENS = 16_000
_EFFORT = os.environ.get("FICHA_ESFUERZO", "low")


class CardSuggestionError(ValueError):
    """No se pudo armar una propuesta válida."""


def _string(description: str = "") -> dict:
    return {"type": "string", "description": description} if description else {"type": "string"}


def _enum(options) -> dict:
    return {"type": "string", "enum": list(options)}


def _list(items: dict) -> dict:
    return {"type": "array", "items": items}


def _object(properties: dict) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


RESPONSE_SCHEMA = _object({
    "name": _string("Nombre corto para distinguirla de otras fichas del mismo asistente"),
    "title": _string(),
    "subtitle": _string(),
    "blocks": _list(_object({
        "type": _enum(BLOCK_FIELDS),
        "title": _string(),
        "width": _enum(WIDTHS),
        "step": _string("Clave del paso (p1, p2…) o vacío"),
        "match": _enum(MATCHES),
        "conditions": _list(_object({"column": _string(), "op": _enum(OPERATORS), "value": _string()})),
        "sort_column": _string(),
        "sort_order": _enum(ORDERS),
        "max_rows": {"type": "integer"},
        "label_column": _string(),
        "value_column": _string(),
        "detail_column": _string(),
        "text_column": _string(),
        "group_column": _string(),
        "column": _string(),
        "columns": _list(_string()),
        "measure": _enum(MEASURES),
        "unit": _string(),
        "chart": _enum(CHARTS),
        "extent": _enum(EXTENTS),
        "heading": _string(),
        "exclude": _list(_string("Clave de un paso")),
        "text": _string(),
        "tones": _list(_object({"value": _string(), "tone": _enum(TONES)})),
    })),
    "missing": _list(_string()),
})

_CATALOGUE = """\
Catálogo (entre paréntesis, los campos que usa cada tipo):
- veredicto: una conclusión en grande, de UNA fila (step, filtro para elegir la \
fila, value_column, detail_column opcional, tones).
- dato: uno o varios valores sueltos de UNA fila, cada uno con el nombre de su \
columna: «País: Perú», «Vence: 15/03/2027» (step, filtro para elegir la fila, \
columns: las que se muestran, en orden).
- indicador: un número calculado sobre las filas (step, measure: filas | suma | \
promedio, column si no es filas, unit, filtro).
- semaforo: una línea por fila con su estado en color (step, label_column, \
value_column, detail_column opcional, tones, filtro, orden, max_rows).
- grafico: barras o dona, por categoría (step, chart, group_column, measure, \
column si no es filas, filtro, max_rows: cuántas barras).
- tabla: filas y columnas (step, columns: vacío son todas, filtro, orden, max_rows).
- lista: puntos con etiqueta y texto; omite las filas sin texto. Sirve para \
pendientes o faltantes (step, label_column, text_column, filtro, orden, max_rows).
- texto: lo que escribió un paso de texto (step, extent: completo | resumen, \
heading: vacío es todo el texto; con uno de sus apartados, sólo esa parte).
- analisis: TODOS los pasos, uno debajo del otro, incluidos los que se agreguen \
después al workflow (exclude: los pasos que no van, extent para los textos).
- fuentes: de qué documentos salen las citas (step, o vacío para toda la corrida).
- seccion: un título que separa partes de una ficha larga (title, text opcional).
- nota: un aviso fijo (text).

Filtro, orden y límite, en los bloques que los usan:
- conditions: cero o más condiciones {column, op, value}. Vacío son todas las \
filas. match dice si se cumplen «todas» o «alguna».
- op: igual, distinto, contiene; mayor, menor, desde (≥) y hasta (≤) sólo en \
columnas number o date; con_dato y sin_dato, con value vacío.
- value: un valor que esa columna toma, escrito igual. Los números, con punto \
decimal y sin separador de miles; las fechas, AAAA-MM-DD.
- sort_column (vacío es el orden del análisis) y sort_order (asc | desc). Con \
max_rows salen los «primeros N»: los cinco montos más altos son sort_column \
monto, sort_order desc, max_rows 5. max_rows 0 son todas."""

SYSTEM = f"""\
Diseñás la ficha de un workflow de análisis: la vista visual de su resultado, \
aparte del informe. Armás la ficha eligiendo y ordenando bloques de un catálogo. \
No escribís contenido: cada bloque muestra un dato que el workflow ya produce.

{_CATALOGUE}

Cuánto mostrar lo decide el pedido, y se respeta tal cual:
- Si piden todo o el detalle completo, que no quede ningún paso afuera: un \
bloque analisis con extent completo, o un bloque por paso sin límite de filas. \
Podés poner arriba lo más importante.
- Si piden una parte, sólo esa parte.
- Si piden un dato puntual, la ficha puede ser un único bloque.
- Si no lo dicen, una vista corta para quien no va a leer el informe: entre 4 y \
8 bloques, lo más importante arriba y resúmenes en vez de textos completos.

Fidelidad al workflow:
- Usá sólo los pasos, las columnas y los apartados de la lista, por su clave o \
nombre exactos. Los bloques de tabla necesitan un paso «tabla»; «texto», un paso \
«texto».
- Si piden un dato que ningún paso produce, no lo reemplaces por otro parecido: \
dejalo afuera y decí en missing, en una frase, qué falta y qué paso o columna \
habría que agregar al workflow. Si no falta nada, missing va vacío.
- La nota y la sección dicen lo mismo en todos los análisis: sirven para \
explicar cómo leer la ficha. Nunca pongas ahí un resultado, una cifra ni una \
conclusión.

Reglas:
- Para suma y promedio, la columna tiene que ser de tipo number.
- tones asigna un tono a cada valor de value_column: ok (favorable), atencion, \
brecha (hay algo por mejorar), critico (desfavorable), pendiente (falta \
información), neutro. Si la columna tiene valores permitidos, cubrilos todos.
- width: completo, medio (dos por fila) o tercio (tres por fila). Que las filas \
queden completas.
- Los colores, el logo y la tipografía son institucionales y no se eligen. Si te \
los piden, decilo en missing.
- Los campos que un tipo no usa van con texto vacío, lista vacía, 0 o su primera \
opción.
- Si hay una ficha actual, cambiá sólo lo que piden y devolvela completa, con su \
nombre.
- Títulos en español, cortos y concretos. name, de una a tres palabras: \
«Ejecutiva», «Completa», «Vencimientos».
"""

PROMPT_SCHEMA = _object({
    "ideas": _list(_object({
        "name": _string("De una a tres palabras"),
        "prompt": _string(),
    })),
})

PROMPT_SYSTEM = f"""\
Alguien va a pedirle a un diseñador la ficha de un workflow de análisis: la \
vista visual de su resultado, aparte del informe. Tu tarea es escribirle ese \
pedido, a partir de lo que el workflow hace y devuelve.

Lo que el diseñador puede armar:
{_CATALOGUE}

Escribí tres pedidos distintos, en este orden:
1. El que más le sirve a quien decide con este análisis, sin leer el informe.
2. Uno que muestre toda la información, ordenada.
3. Uno muy corto, con el dato o los pocos datos que se consultan una y otra vez.

Cada pedido:
- Está en español, en segunda persona («Mostrá…», «Poné arriba…»), y se entiende \
sin conocer el catálogo: nombra los datos como los llama el workflow, no por sus \
claves (nada de p1 ni de label_column).
- Dice qué se ve, en qué orden y con qué forma (en grande, semáforo, gráfico, \
tabla, lista, sólo un dato), y con qué filtro u orden cuando ayuda: «sólo los \
que no cumplen», «los cinco montos más altos».
- Pide únicamente datos que el workflow devuelve. No inventa pasos, columnas ni \
resultados, y no habla de colores, logo ni tipografía: son institucionales.
- Tiene entre una y cinco oraciones.

Si hay una ficha actual, los tres pedidos proponen cómo mejorarla o completarla.
"""

COLUMNS_SCHEMA = _object({
    "columns": _list(_object({
        "label": _string("El nombre que se ve, en español"),
        "type": _enum(sorted(TABLE_COLUMN_TYPES)),
        "allowed_values": _list(_string()),
        "prompt_hint": _string("Qué tiene que completar el análisis en esa columna, en una frase"),
    })),
})

COLUMNS_SYSTEM = """\
Definís las columnas de la tabla que devuelve un paso de un workflow de \
análisis. Esa tabla alimenta el informe y una ficha visual: semáforos, \
indicadores, gráficos, listas de pendientes y datos sueltos. Un dato que no está \
en una columna no se puede mostrar suelto, ni filtrar, ni sumar.

- Proponé sólo las columnas que faltan para lo que el paso ya hace, o para lo \
que se quiere poder mostrar. No repitas las que ya están. Si no falta ninguna, \
devolvé la lista vacía.
- Pocas y útiles: hasta seis. Cada una responde una sola cosa.
- type: enum para estados y categorías, con todos sus valores en allowed_values \
(entre dos y seis, cortos y excluyentes; si puede faltar información, un valor \
para eso); number para montos y cantidades, con la unidad en el nombre; date \
para fechas; boolean para sí o no; text para lo demás.
- allowed_values va vacío si el tipo no es enum.
- No le pidas al paso algo que sus instrucciones no analizan, salvo que quien \
edita diga que lo quiere mostrar.
"""


def _instructions(skill) -> dict[str, str]:
    """El comienzo de las instrucciones de cada paso, por título."""
    if skill.skill_type == SkillType.QUICK:
        texts = [("", skill.prompt_template)]
    else:
        texts = [(step.title, step.instructions) for step in skill.steps.all()]
    out: dict[str, str] = {}
    for step, text in texts:
        flat = " ".join((text or "").split())
        out.setdefault(step, flat[:_MAX_INSTRUCTIONS] + ("…" if len(flat) > _MAX_INSTRUCTIONS else ""))
    return out


def _describe_columns(columns: list[dict]) -> list[str]:
    lines = []
    for column in columns:
        allowed = f" · valores: {' | '.join(column['allowed_values'])}" if column["allowed_values"] else ""
        lines.append(f"    {column['key']} ({column['label']}) · {column['type']}{allowed}")
    return lines


def _describe(skill, sources: list[dict]) -> tuple[str, dict[str, str]]:
    """El workflow para el modelo, y a qué paso corresponde cada clave corta."""
    instructions = _instructions(skill)
    lines, keys = [], {}
    for i, source in enumerate(sources, start=1):
        key = f"p{i}"
        keys[key] = source["step"]
        lines.append(f"{key} · {source['label']} · {'texto' if source['kind'] == 'text' else 'tabla con columnas:'}")
        lines.extend(_describe_columns(source["columns"]))
        if source["headings"]:
            lines.append(f"    apartados: {' | '.join(source['headings'])}")
        if instructions.get(source["step"]):
            lines.append(f"    qué hace: {instructions[source['step']]}")
    described = (
        f"<workflow>\n{skill.name}\n{skill.description}\n</workflow>\n\n"
        f"<pasos>\n" + "\n".join(lines) + "\n</pasos>\n\n"
    )
    return described, keys


def _for_model(card: dict, keys: dict[str, str]) -> dict:
    """La ficha actual con las claves cortas y la forma plana de la respuesta."""
    by_step = {step: key for key, step in keys.items()}
    blocks = []
    for block in card.get("blocks") or []:
        if not isinstance(block, dict):
            continue
        flat = {k: v for k, v in block.items() if k not in ("filter", "sort")}
        if "step" in flat:
            flat["step"] = by_step.get(flat["step"], "") if flat["step"] or "" in by_step else ""
        if isinstance(flat.get("exclude"), list):
            flat["exclude"] = [by_step[step] for step in flat["exclude"] if step in by_step]
        if isinstance(block.get("filter"), dict):
            flat["match"] = block["filter"].get("match", "")
            flat["conditions"] = block["filter"].get("conditions") or []
        if isinstance(block.get("sort"), dict):
            flat["sort_column"] = block["sort"].get("column", "")
            flat["sort_order"] = block["sort"].get("order", "")
        blocks.append(flat)
    return {
        "name": card.get("name", ""),
        "title": card.get("title", ""),
        "subtitle": card.get("subtitle", ""),
        "blocks": blocks,
    }


def _from_model(answer: dict, keys: dict[str, str]) -> dict:
    """La respuesta plana, con la forma de una ficha: cada tipo con sus claves."""
    blocks = []
    for flat in answer.get("blocks") or []:
        block = {k: flat.get(k) for k in ("type", "title", "width")}
        for field in BLOCK_FIELDS.get(flat.get("type"), ()):
            if field == "filter":
                conditions = flat.get("conditions") or []
                block["filter"] = {"match": flat.get("match"), "conditions": conditions} if conditions else None
            elif field == "sort":
                column = (flat.get("sort_column") or "").strip()
                block["sort"] = {"column": column, "order": flat.get("sort_order")} if column else None
            elif field == "step":
                # Una clave que no existe queda tal cual, para que la validación la nombre.
                block["step"] = keys.get(flat.get("step") or "", flat.get("step") or "")
            elif field == "exclude":
                block["exclude"] = [keys.get(key, key) for key in flat.get("exclude") or []]
            else:
                block[field] = flat.get(field)
        blocks.append(block)
    return {
        "name": (answer.get("name") or "").strip()[:MAX_NAME],
        "title": answer.get("title") or "",
        "subtitle": answer.get("subtitle") or "",
        "blocks": blocks,
    }


def _ask(messages: list[dict], schema: dict) -> dict:
    model = resolve_model(ROLE_BALANCED)
    if not is_anthropic_model(model):
        raise CardSuggestionError("Las sugerencias necesitan un modelo de Claude configurado.")
    answer, _usage = anthropic_structured_completion(
        messages, model=model, schema=schema, max_tokens=_MAX_TOKENS, timeout=_TIMEOUT, effort=_EFFORT,
    )
    return answer


def _current(card: dict | None, keys: dict[str, str]) -> str:
    if not card or not card.get("blocks"):
        return ""
    return f"<ficha_actual>\n{json.dumps(_for_model(card, keys), ensure_ascii=False)}\n</ficha_actual>\n\n"


def suggest_card(skill, sources: list[dict], prompt: str, current: dict | None = None) -> tuple[dict, list[str]]:
    """``(ficha, faltantes)`` para ``prompt``. Levanta ``CardSuggestionError``."""
    described, keys = _describe(skill, sources)
    request = f"{described}{_current(current, keys)}<pedido>\n{prompt}\n</pedido>"
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": request}]

    errors: list[str] = []
    for _ in range(2):
        answer = _ask(messages, RESPONSE_SCHEMA)
        card, errors = validate_card(_from_model(answer, keys), sources)
        if card is not None:
            return card, [m.strip() for m in answer.get("missing") or [] if m.strip()]
        # Una segunda vuelta con los errores a la vista; más que eso no mejora.
        messages = messages[:2] + [
            {"role": "assistant", "content": json.dumps(answer, ensure_ascii=False)},
            {"role": "user", "content": "La ficha tiene errores. Corregilos y devolvela completa:\n- " + "\n- ".join(errors)},
        ]
    raise CardSuggestionError("No se pudo armar una ficha con ese pedido: " + " ".join(errors[:3]))


def suggest_prompts(skill, sources: list[dict], current: dict | None = None) -> list[dict]:
    """``[{name, prompt}]``: pedidos de ficha escritos a partir del workflow."""
    described, keys = _describe(skill, sources)
    answer = _ask(
        [
            {"role": "system", "content": PROMPT_SYSTEM},
            {"role": "user", "content": f"{described}{_current(current, keys)}Escribí los tres pedidos."},
        ],
        PROMPT_SCHEMA,
    )
    ideas = [
        {"name": idea["name"].strip()[:MAX_NAME] or f"Idea {i}", "prompt": idea["prompt"].strip()[:MAX_PROMPT]}
        for i, idea in enumerate(answer.get("ideas") or [], start=1)
        if idea.get("prompt", "").strip()
    ][:3]
    if not ideas:
        raise CardSuggestionError("No se pudo escribir un pedido para este asistente.")
    return ideas


def _key_for(label: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", slugify(label)).strip("_")[:60] or "columna"
    key, n = base, 2
    while key in taken:
        key, n = f"{base}_{n}", n + 1
    return key


def suggest_columns(*, name: str, title: str, instructions: str, columns: list, need: str) -> list[dict]:
    """Columnas nuevas para un paso, con la forma de ``table_schema``."""
    existing = []
    for column in columns:
        try:
            existing += normalize_table_schema({"columns": [column]})["columns"]
        except TableSchemaError:
            continue  # Una columna a medio escribir en el editor.
    request = (
        f"<workflow>\n{name}\n</workflow>\n\n"
        f"<paso>\n{title}\n{instructions[:MAX_PROMPT]}\n</paso>\n\n"
        f"<columnas_actuales>\n" + ("\n".join(_describe_columns(existing)) or "ninguna") + "\n</columnas_actuales>\n\n"
        + (f"<se_quiere_mostrar>\n{need[:MAX_PROMPT]}\n</se_quiere_mostrar>" if need else "Proponé las que hagan falta.")
    )
    answer = _ask(
        [{"role": "system", "content": COLUMNS_SYSTEM}, {"role": "user", "content": request}], COLUMNS_SCHEMA
    )
    taken = {column["key"] for column in existing}
    labels = {column["label"].casefold() for column in existing}
    out = []
    for raw in answer.get("columns") or []:
        label = (raw.get("label") or "").strip()
        if not label or label.casefold() in labels:
            continue
        key = _key_for(label, taken)
        try:
            out += normalize_table_schema({"columns": [{**raw, "label": label, "key": key}]})["columns"]
        except TableSchemaError:
            continue  # Una lista cerrada sin valores no sirve: mejor sin ella.
        taken.add(key)
        labels.add(label.casefold())
    return out
