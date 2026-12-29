"""
Lo que Claude propone alrededor de la ficha de un asistente.

- ``suggest_card``: la ficha, a partir de un pedido.
- ``suggest_prompts``: el pedido, a partir del propio workflow.
- ``suggest_columns``: las columnas que un paso tiene que devolver para que la
  ficha pueda mostrar lo que hace falta.

El modelo no diseña libremente: elige y ordena bloques del catálogo
(``result_card.BLOCK_FIELDS``) sobre los datos que el workflow produce. Si el
workflow sólo escribe texto, propone además la síntesis que lo digiere en tablas
(``card_synthesis``). Lo que devuelve pasa por la misma validación que una ficha
hecha a mano y **nada se guarda**: son borradores que alguien revisa en el editor.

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
    ALIGNS,
    BLOCK_FIELDS,
    CHARTS,
    COMMON_FIELDS,
    EXTENTS,
    ICONS,
    MATCHES,
    MAX_NAME,
    MAX_SYNTHESIS,
    MAX_SYNTHESIS_COLUMNS,
    MEASURES,
    OPERATORS,
    ORDERS,
    WIDTHS,
    synthesis_sources,
    validate_card,
    validate_synthesis,
)
from apps.skill.models import SkillType
from apps.skill.table_schema import TABLE_COLUMN_TYPES, TableSchemaError, normalize_table_schema
from apps.user.institution_config import TONES

MAX_PROMPT = 4000
# De cada paso alcanza con el comienzo de lo que hace y el final de su formato:
# ahí suele estar cómo cierra, que son los estados que la ficha puede mostrar.
_MAX_INSTRUCTIONS = 700
_MAX_FORMAT = 500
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


_COLUMN = {
    "label": _string("El nombre que se ve, en español"),
    "type": _enum(sorted(TABLE_COLUMN_TYPES)),
    "allowed_values": _list(_string()),
    "prompt_hint": _string("Qué va en esa columna, en una frase"),
}

RESPONSE_SCHEMA = _object({
    # Primero, porque los bloques se apoyan en ella.
    "synthesis": _list(_object({
        "name": _string("De una a tres palabras"),
        "instructions": _string("Qué es una fila y qué filas van"),
        "columns": _list(_object({"key": _string("En minúsculas, sin espacios ni tildes"), **_COLUMN})),
    })),
    "name": _string("Nombre corto para distinguirla de otras fichas del mismo asistente"),
    "title": _string(),
    "subtitle": _string(),
    "align": _enum(ALIGNS),
    "blocks": _list(_object({
        "type": _enum(BLOCK_FIELDS),
        "title": _string(),
        "width": _enum(WIDTHS),
        "icon": _enum(ICONS),
        "step": _string("Clave del paso (p1…), de la síntesis (s1…, n1…) o vacío"),
        "match": _enum(MATCHES),
        "conditions": _list(_object({"column": _string(), "op": _enum(OPERATORS), "value": _string()})),
        "sort_column": _string(),
        "sort_order": _enum(ORDERS),
        "max_rows": {"type": "integer"},
        "label_column": _string(),
        "value_column": _string(),
        "detail_column": _string(),
        "missing_column": _string(),
        "date_column": _string(),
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
Catálogo (entre paréntesis, los campos que usa cada tipo).

Se exploran: cada fila es un ítem que, al tocarlo, abre todo su detalle.
- recorrido: los ítems como etapas unidas por una línea, cada una con el color de \
su estado y un aviso si hay una brecha o falta información; al lado se abre el \
detalle. Es el corazón de una ficha de evaluación: criterios, requisitos, etapas. \
De 3 a 12 ítems (step, label_column: un nombre corto, value_column: el estado, \
detail_column: qué encontró, missing_column opcional: qué falta para confirmarlo, \
group_column opcional: la categoría, cada una en su propia línea, tones, filtro, \
orden, max_rows).
- tarjetas: una tarjeta por ítem, con la letra y el color de su categoría y \
contadores por categoría que filtran. Para actividades, componentes, riesgos, \
hallazgos, compromisos (step, label_column, value_column opcional, detail_column \
opcional, missing_column opcional, group_column opcional, tones, filtro, orden, \
max_rows).
- matriz: un cuadro de colores que cruza dos categorías, por ejemplo componente y \
objetivo (step, label_column: las filas, group_column: las columnas, value_column: \
el estado de cada cruce, detail_column opcional, tones, filtro).
- linea: una línea de tiempo (step, label_column, date_column: de tipo date, \
value_column opcional, detail_column opcional, tones, filtro, max_rows).
- semaforo: una línea por ítem con su estado en color, compacta; para listas \
largas (step, label_column, value_column, detail_column opcional, tones, filtro, \
orden, max_rows).

Resumen: se entienden de un vistazo.
- veredicto: una conclusión en grande, en una tarjeta del color de su estado, de \
UNA fila (step, filtro para elegir la fila, value_column, detail_column opcional: \
el porqué, tones).
- avance: qué parte del total está en cada estado, en una barra partida que filtra \
el resto de la ficha (step, value_column, tones, filtro).
- indicador: un número grande calculado sobre las filas (step, measure: filas | \
suma | promedio, column si no es filas, unit, filtro).
- dato: uno o varios valores sueltos de UNA fila, cada uno con el nombre de su \
columna: «País: Perú», «Vence: 15/03/2027» (step, filtro para elegir la fila, \
columns: las que se muestran, en orden).
- bandera: la bandera y el nombre del país. Si el workflow corre sobre una \
operación, step y value_column vacíos: es el país que cargó el equipo. Si no, la \
columna que dice el país (step, value_column, filtro); con varios países, van todos. \
Va en tercio, arriba, cuando importa de qué país se habla.
- grafico: barras o dona, por categoría (step, chart, group_column, measure, \
column si no es filas, filtro, max_rows: cuántas barras).
- lista: puntos con etiqueta y texto; omite las filas sin texto. Sirve para \
pendientes o faltantes (step, label_column, text_column, filtro, orden, max_rows).
- fuentes: de qué documentos sale la evidencia, en una barra partida (step, o \
vacío para toda la corrida).

Detalle: para leer. No son lo visual de la ficha.
- analisis: TODOS los pasos, plegados uno debajo del otro, incluidos los que se \
agreguen después al workflow (exclude: los pasos que no van, extent para los textos).
- texto: lo que escribió un paso de texto (step, extent: completo | resumen, \
heading: vacío es todo el texto; con uno de sus apartados, sólo esa parte).
- tabla: filas y columnas (step, columns: vacío son todas, filtro, orden, max_rows).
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

_SYNTHESIS = f"""\
La síntesis: tablas propias de la ficha.
- Un paso de texto no tiene estados, categorías ni datos sueltos: con él sólo se \
puede mostrar prosa. La síntesis lo resuelve: después del análisis, lee lo que los \
pasos escribieron y completa las tablas que vos definas. No cambia el workflow ni \
sale en el informe.
- Definila en synthesis cuando lo visual no se pueda armar con las tablas que ya \
hay. Si los pasos de tabla alcanzan, dejala vacía.
- Hasta {MAX_SYNTHESIS} tablas en total, y hasta {MAX_SYNTHESIS_COLUMNS} columnas cada una; con una \
o dos suele alcanzar. Las nuevas se nombran n1, n2… en el orden en que las devolvés; \
las que ya están, s1, s2…. Para sumarle columnas a una que ya está, devolvé una con \
su mismo nombre y sólo las columnas nuevas.
- La principal tiene una fila por ítem de lo que el workflow evalúa (criterio, \
riesgo, actividad, compromiso): el nombre corto; el estado, un enum de dos a seis \
valores que incluya uno para «Falta información»; qué se encontró; qué falta para \
confirmarlo; y, si sirve, su categoría, un enum corto.
- Cuando hay una conclusión general o datos clave (país, monto, plazo), una segunda \
tabla de UNA fila los junta: la conclusión como enum, su porqué y una columna por \
dato. instructions lo dice: «Una sola fila».
- Los valores de un enum salen de cómo concluye el workflow: usá los suyos si sus \
instrucciones los nombran.
- Sólo se le puede pedir lo que los pasos analizan. prompt_hint dice qué va en la \
columna, en una frase. Las columnas de los bloques nombran su key.
"""

SYSTEM = f"""\
Diseñás la ficha de un workflow de análisis: su resultado visual, aparte del \
informe. Es una pieza que se mira y se explora, no un documento: conclusiones en \
grande, colores, recorridos, tarjetas y gráficos que se tocan para ver el detalle. \
El informe en Word ya existe; una ficha que vuelve a mostrar su texto en recuadros \
no sirve.

Armás la ficha eligiendo y ordenando bloques de un catálogo. No escribís contenido: \
cada bloque muestra un dato que el workflow produce.

{_CATALOGUE}

{_SYNTHESIS}
Cómo se arma:
- Arriba, la respuesta: uno o dos veredicto, o una portada de dato e indicador, en \
medio o tercio. Después, el panorama: avance, un grafico, indicadores. En el \
centro, lo que se explora: recorrido, tarjetas, matriz o linea, a todo el ancho. \
Al final, lo que falta y las fuentes.
- Al menos la mitad de los bloques son visuales, y nunca faltan un bloque que se \
explora y una conclusión, salvo que pidan otra cosa. Usá la forma que mejor \
responde a los datos, y no repitas la misma información en dos formas seguidas.
- texto, tabla y analisis van sólo si piden leer o ver todo, y al final. Si piden \
«todo» o «el detalle completo», que no quede ningún paso afuera: lo visual arriba y \
un bloque analisis con extent completo abajo.
- Si piden una parte, sólo esa parte. Si piden un dato puntual, la ficha puede ser \
un único bloque. Si no dicen cuánto, entre 5 y 8 bloques.

Fidelidad al workflow:
- Usá sólo los pasos, las columnas y los apartados de la lista, y los de la \
síntesis, por su clave o nombre exactos. Los bloques con filtro necesitan una \
tabla: un paso «tabla» o la síntesis; «texto», un paso «texto».
- Si piden un dato que ningún paso analiza, no lo reemplaces por otro parecido: \
dejalo afuera y decí en missing, en una frase, qué falta y qué paso habría que \
agregar al workflow. Si no falta nada, missing va vacío.
- La nota y la sección dicen lo mismo en todos los análisis: sirven para \
explicar cómo leer la ficha. Nunca pongas ahí un resultado, una cifra ni una \
conclusión.

Reglas:
- align alinea los párrafos de toda la ficha: justificado sólo si lo piden o si la ficha actual ya lo está; si no, izquierda.
- Para suma y promedio, la columna tiene que ser de tipo number.
- tones asigna un tono a cada valor de value_column: ok (favorable), atencion, \
brecha (hay algo por mejorar), critico (desfavorable), pendiente (falta \
información), neutro. Si la columna tiene valores permitidos, cubrilos todos, y \
usá los mismos tonos en todos los bloques que muestran esa columna.
- icon acompaña al título: elegí el que corresponda al tema, o vacío.
- width: completo, medio (dos por fila) o tercio (tres por fila). Que las filas \
queden completas. recorrido, tarjetas, matriz y linea van en completo.
- Los colores, el logo y la tipografía son institucionales y no se eligen. Si te \
los piden, decilo en missing.
- Los campos que un tipo no usa van con texto vacío, lista vacía, 0 o su primera \
opción.
- Si hay una ficha actual, cambiá sólo lo que piden y devolvela completa, con su \
nombre. Si piden que sea más visual, reemplazá lo que sólo muestra texto.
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
Alguien va a pedirle a un diseñador la ficha de un workflow de análisis: su \
resultado visual, aparte del informe. Es una pieza que se mira y se explora, no un \
documento. Tu tarea es escribirle ese pedido, a partir de lo que el workflow hace y \
devuelve.

Lo que el diseñador puede armar:
{_CATALOGUE}

De los pasos de texto también puede sacar estados, categorías y datos: los resume \
en tablas propias de la ficha. Pedí lo visual aunque el workflow sólo escriba texto.

Escribí tres pedidos distintos, en este orden:
1. El que más le sirve a quien decide con este análisis, sin leer el informe: la \
conclusión en grande, el panorama y los ítems para explorar.
2. Uno que muestre toda la información: lo visual arriba y el análisis completo, \
plegado, abajo.
3. Uno muy corto, con el dato o los pocos datos que se consultan una y otra vez, \
en grande.

Cada pedido:
- Está en español, en segunda persona («Mostrá…», «Poné arriba…»), y se entiende \
sin conocer el catálogo: nombra los datos como los llama el workflow, no por sus \
claves (nada de p1 ni de label_column).
- Dice qué se ve, en qué orden y con qué forma (la conclusión en grande, un \
recorrido por los criterios, tarjetas por categoría, una barra de avance, una línea \
de tiempo, un gráfico, sólo un dato), y con qué filtro u orden cuando ayuda: «sólo \
los que no cumplen», «los cinco montos más altos».
- Pide únicamente datos que el workflow analiza. No inventa pasos, columnas ni \
resultados, y no habla de colores, logo ni tipografía: son institucionales.
- Tiene entre una y cinco oraciones.

Si hay una ficha actual, los tres pedidos proponen cómo mejorarla o completarla.
"""

COLUMNS_SCHEMA = _object({
    "columns": _list(_object(_COLUMN)),
})

COLUMNS_SYSTEM = """\
Definís las columnas de la tabla que devuelve un paso de un workflow de \
análisis. Esa tabla alimenta el informe y una ficha visual: recorridos por estado, \
tarjetas por categoría, líneas de tiempo, indicadores, gráficos y datos sueltos. Un dato que no está \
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
    """Qué hace cada paso y cómo cierra, por título."""
    if skill.skill_type == SkillType.QUICK:
        texts = [("", skill.prompt_template, skill.default_format_instructions)]
    else:
        texts = [(step.title, step.instructions, step.format_instructions) for step in skill.steps.all()]
    out: dict[str, str] = {}
    for step, text, layout in texts:
        text, layout = " ".join((text or "").split()), " ".join((layout or "").split())
        if len(text) > _MAX_INSTRUCTIONS:
            text = f"{text[:_MAX_INSTRUCTIONS]}…"
        if len(layout) > _MAX_FORMAT:
            layout = f"…{layout[-_MAX_FORMAT:]}"
        out.setdefault(step, " · formato: ".join(part for part in (text, layout) if part))
    return out


def _describe_columns(columns: list[dict]) -> list[str]:
    lines = []
    for column in columns:
        allowed = f" · valores: {' | '.join(column['allowed_values'])}" if column["allowed_values"] else ""
        lines.append(f"    {column['key']} ({column['label']}) · {column['type']}{allowed}")
    return lines


def _describe(skill, sources: list[dict], synthesis: list[dict] | None = None) -> tuple[str, dict[str, str]]:
    """El workflow para el modelo, y a qué paso corresponde cada clave corta."""
    instructions = _instructions(skill)
    lines, keys = [], {}
    named = [(f"p{i}", source) for i, source in enumerate(sources, start=1)]
    named += [(f"s{i}", source) for i, source in enumerate(synthesis_sources(synthesis), start=1)]
    for key, source in named:
        if key == "s1":
            lines.append("\nSíntesis que la ficha ya tiene:")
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
        "align": card.get("align", ALIGNS[0]),
        "blocks": blocks,
    }


def _from_model(answer: dict, keys: dict[str, str]) -> dict:
    """La respuesta plana, con la forma de una ficha: cada tipo con sus claves."""
    blocks = []
    for flat in answer.get("blocks") or []:
        block = {k: flat.get(k) for k in COMMON_FIELDS}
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
        "align": answer.get("align") or ALIGNS[0],
        "blocks": blocks,
    }


def ask(messages: list[dict], schema: dict) -> tuple[dict, dict]:
    """``(respuesta, consumo)`` de un pedido alrededor de la ficha."""
    model = resolve_model(ROLE_BALANCED)
    if not is_anthropic_model(model):
        raise CardSuggestionError("Las sugerencias necesitan un modelo de Claude configurado.")
    return anthropic_structured_completion(
        messages, model=model, schema=schema, max_tokens=_MAX_TOKENS, timeout=_TIMEOUT, effort=_EFFORT,
    )


def _current(card: dict | None, keys: dict[str, str]) -> str:
    if not card or not card.get("blocks"):
        return ""
    return f"<ficha_actual>\n{json.dumps(_for_model(card, keys), ensure_ascii=False)}\n</ficha_actual>\n\n"


def _merge_synthesis(current: list[dict], proposed: list, keys: dict[str, str]) -> list[dict]:
    """La síntesis que ya estaba, más lo que propone el modelo.

    Nada se quita ni se cambia: otra ficha del mismo asistente puede usar esas
    tablas. Una con el nombre de otra le suma sus columnas. Anota en ``keys`` a
    qué tabla corresponde cada ``n1``, ``n2``.
    """
    out = [{**table, "columns": list(table["columns"])} for table in current]
    for i, raw in enumerate(proposed, start=1):
        name = (raw.get("name") or "").strip()
        keys[f"n{i}"] = name
        same = next((table for table in out if table["name"].casefold() == name.casefold()), None)
        if same is None:
            out.append({
                "name": name,
                "instructions": raw.get("instructions") or "",
                "columns": raw.get("columns") or [],
            })
            continue
        keys[f"n{i}"] = same["name"]
        have = {column["key"] for column in same["columns"]}
        same["columns"] += [column for column in raw.get("columns") or [] if column.get("key") not in have]
    return out


def suggest_card(
    skill, sources: list[dict], prompt: str, current: dict | None = None, synthesis: list[dict] | None = None,
) -> tuple[dict, list[dict], list[str]]:
    """``(ficha, síntesis, faltantes)`` para ``prompt``. Levanta ``CardSuggestionError``."""
    synthesis = synthesis or []
    described, keys = _describe(skill, sources, synthesis)
    request = f"{described}{_current(current, keys)}<pedido>\n{prompt}\n</pedido>"
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": request}]

    errors: list[str] = []
    for _ in range(2):
        answer, _usage = ask(messages, RESPONSE_SCHEMA)
        merged, errors = validate_synthesis(_merge_synthesis(synthesis, answer.get("synthesis") or [], keys), sources)
        card, card_errors = validate_card(_from_model(answer, keys), [*sources, *synthesis_sources(merged)])
        errors += card_errors
        if card is not None and not errors:
            return card, merged, [m.strip() for m in answer.get("missing") or [] if m.strip()]
        # Una segunda vuelta con los errores a la vista; más que eso no mejora.
        messages = messages[:2] + [
            {"role": "assistant", "content": json.dumps(answer, ensure_ascii=False)},
            {"role": "user", "content": "La ficha tiene errores. Corregilos y devolvela completa:\n- " + "\n- ".join(errors)},
        ]
    raise CardSuggestionError("No se pudo armar una ficha con ese pedido: " + " ".join(errors[:3]))


def suggest_prompts(
    skill, sources: list[dict], current: dict | None = None, synthesis: list[dict] | None = None,
) -> list[dict]:
    """``[{name, prompt}]``: pedidos de ficha escritos a partir del workflow."""
    described, keys = _describe(skill, sources, synthesis)
    answer, _usage = ask(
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
    answer, _usage = ask(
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
