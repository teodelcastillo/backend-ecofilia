"""
La ficha de un asistente, propuesta por Claude a partir de un pedido.

El modelo no diseña libremente: elige y ordena bloques del catálogo
(``result_card.BLOCK_FIELDS``) sobre los datos que el workflow produce. Lo que
devuelve pasa por la misma validación que una ficha hecha a mano y **no se
guarda**: es un borrador que alguien revisa en el editor.

Sólo viaja la definición (títulos de pasos y columnas), nunca el contenido de
una corrida: diseñar no necesita los datos de ninguna operación.

El esquema de la respuesta es fijo. Los pasos van con una clave corta (``p1``)
que se traduce acá: un ``enum`` con los títulos obligaría a compilar un esquema
por workflow y el modelo puede cambiarles las mayúsculas.
"""
from __future__ import annotations

import json
import os

from apps.document.utils.llm import (
    ROLE_BALANCED,
    anthropic_structured_completion,
    is_anthropic_model,
    resolve_model,
)
from apps.skill.result_card import (
    BLOCK_FIELDS,
    CARD_VERSION,
    CHARTS,
    EXTENTS,
    MEASURES,
    WIDTHS,
    validate_result_card,
)
from apps.user.institution_config import TONES

MAX_PROMPT = 4000
_TIMEOUT = 120.0
_MAX_TOKENS = 16_000
_EFFORT = os.environ.get("FICHA_ESFUERZO", "low")


class CardSuggestionError(ValueError):
    """No se pudo armar una ficha válida."""


def _string(description: str = "") -> dict:
    return {"type": "string", "description": description} if description else {"type": "string"}


def _object(properties: dict) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


RESPONSE_SCHEMA = _object({
    "title": _string(),
    "subtitle": _string(),
    "blocks": {
        "type": "array",
        "items": _object({
            "type": {"type": "string", "enum": list(BLOCK_FIELDS)},
            "title": _string(),
            "width": {"type": "string", "enum": list(WIDTHS)},
            "step": _string("Clave del paso (p1, p2…) o vacío"),
            "filter_column": _string(),
            "filter_value": _string(),
            "label_column": _string(),
            "value_column": _string(),
            "detail_column": _string(),
            "text_column": _string(),
            "group_column": _string(),
            "column": _string(),
            "measure": {"type": "string", "enum": list(MEASURES)},
            "unit": _string(),
            "chart": {"type": "string", "enum": list(CHARTS)},
            "columns": {"type": "array", "items": _string()},
            "max_rows": {"type": "integer"},
            "extent": {"type": "string", "enum": list(EXTENTS)},
            "text": _string(),
            "tones": {
                "type": "array",
                "items": _object({"value": _string(), "tone": {"type": "string", "enum": list(TONES)}}),
            },
        }),
    },
    "missing": {"type": "array", "items": _string()},
})

SYSTEM = """\
Diseñás la ficha de un workflow de análisis: una vista corta y visual de su \
resultado, para quien no va a leer el informe completo. Armás la ficha eligiendo \
y ordenando bloques de un catálogo. No escribís contenido: cada bloque muestra \
un dato que el workflow ya produce.

Catálogo (entre paréntesis, los campos que usa cada tipo):
- veredicto: una conclusión en grande, de UNA fila de una tabla (step, \
filter_column y filter_value para elegir la fila, value_column, detail_column \
opcional, tones).
- semaforo: una línea por fila con su estado en color (step, label_column, \
value_column, detail_column opcional, tones, filtro opcional).
- indicador: un número (step, measure: filas | suma | promedio, column si no es \
filas, unit, filtro opcional).
- grafico: barras o dona, por categoría (step, chart, group_column, measure, \
column si no es filas, filtro opcional).
- tabla: filas y columnas (step, columns: vacío son todas, max_rows: 0 son \
todas, filtro opcional).
- lista: puntos con etiqueta y texto; omite las filas sin texto. Sirve para \
pendientes o faltantes (step, label_column, text_column, filtro opcional).
- texto: lo que escribió un paso de texto (step, extent: completo | resumen).
- fuentes: de qué documentos salen las citas (step, o vacío para toda la corrida).
- nota: un aviso fijo (text). Es el único bloque con texto tuyo.

Reglas:
- Usá sólo los pasos y las columnas de la lista, por su clave exacta. Los \
bloques de tabla necesitan un paso «tabla»; «texto», un paso «texto».
- Para suma y promedio, la columna tiene que ser de tipo number.
- filter_value es un valor que esa columna toma, escrito igual.
- tones asigna un tono a cada valor de value_column: ok (favorable), atencion, \
brecha (hay algo por mejorar), critico (desfavorable), pendiente (falta \
información), neutro. Si la columna tiene valores permitidos, cubrilos todos.
- width: completo, medio (dos por fila) o tercio (tres por fila). Que las filas \
queden completas.
- Lo más importante arriba. Entre 4 y 8 bloques, salvo que pidan otra cosa. \
Preferí resúmenes a textos completos.
- Los colores, el logo y la tipografía son institucionales y no se eligen. Si te \
los piden, decilo en missing.
- Si piden un dato que ningún paso produce, no lo reemplaces por otro: dejalo \
afuera y decí en missing, en una frase, qué falta y qué paso o columna habría \
que agregar. Si no falta nada, missing va vacío.
- Los campos que un tipo no usa van con texto vacío, lista vacía, 0 o su primera \
opción.
- Si hay una ficha actual, cambiá sólo lo que piden y devolvela completa.
- Títulos en español, cortos y concretos.
"""


def _describe_sources(sources: list[dict]) -> tuple[str, dict[str, str]]:
    lines, keys = [], {}
    for i, source in enumerate(sources, start=1):
        key = f"p{i}"
        keys[key] = source["step"]
        if source["kind"] == "text":
            lines.append(f"{key} · {source['label']} · texto")
            continue
        lines.append(f"{key} · {source['label']} · tabla con columnas:")
        for column in source["columns"]:
            allowed = f" · valores: {' | '.join(column['allowed_values'])}" if column["allowed_values"] else ""
            lines.append(f"    {column['key']} ({column['label']}) · {column['type']}{allowed}")
    return "\n".join(lines), keys


def _for_model(card: dict, keys: dict[str, str]) -> dict:
    """La ficha actual con las claves cortas y la forma plana de la respuesta."""
    by_step = {step: key for key, step in keys.items()}
    blocks = []
    for block in card.get("blocks") or []:
        if not isinstance(block, dict):
            continue
        flat = {k: v for k, v in block.items() if k != "filter"}
        if "step" in flat:
            flat["step"] = by_step.get(flat["step"], "") if flat["step"] or "" in by_step else ""
        if isinstance(block.get("filter"), dict):
            flat["filter_column"] = block["filter"].get("column", "")
            flat["filter_value"] = block["filter"].get("value", "")
        blocks.append(flat)
    return {"title": card.get("title", ""), "subtitle": card.get("subtitle", ""), "blocks": blocks}


def _from_model(answer: dict, keys: dict[str, str]) -> dict:
    """La respuesta plana, con la forma de una ficha: cada tipo con sus claves."""
    blocks = []
    for flat in answer.get("blocks") or []:
        kind = flat.get("type")
        fields = BLOCK_FIELDS.get(kind, ())
        block = {k: flat.get(k) for k in ("type", "title", "width")}
        for field in fields:
            if field == "filter":
                column = (flat.get("filter_column") or "").strip()
                block["filter"] = {"column": column, "value": flat.get("filter_value") or ""} if column else None
            elif field == "step":
                # Una clave que no existe queda tal cual, para que la validación la nombre.
                block["step"] = keys.get(flat.get("step") or "", flat.get("step") or "")
            else:
                block[field] = flat.get(field)
        blocks.append(block)
    return {
        "version": CARD_VERSION,
        "title": answer.get("title") or "",
        "subtitle": answer.get("subtitle") or "",
        "blocks": blocks,
    }


def suggest_card(skill, sources: list[dict], prompt: str, current: dict | None = None) -> tuple[dict, list[str]]:
    """``(ficha, faltantes)`` para ``prompt``. Levanta ``CardSuggestionError``."""
    model = resolve_model(ROLE_BALANCED)
    if not is_anthropic_model(model):
        raise CardSuggestionError("El diseño con un pedido necesita un modelo de Claude configurado.")
    described, keys = _describe_sources(sources)
    request = (
        f"<workflow>\n{skill.name}\n{skill.description}\n</workflow>\n\n"
        f"<datos>\n{described}\n</datos>\n\n"
    )
    if current:
        request += f"<ficha_actual>\n{json.dumps(_for_model(current, keys), ensure_ascii=False)}\n</ficha_actual>\n\n"
    request += f"<pedido>\n{prompt}\n</pedido>"
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": request}]

    errors: list[str] = []
    for _ in range(2):
        answer, _usage = anthropic_structured_completion(
            messages, model=model, schema=RESPONSE_SCHEMA,
            max_tokens=_MAX_TOKENS, timeout=_TIMEOUT, effort=_EFFORT,
        )
        card, errors = validate_result_card(_from_model(answer, keys), sources)
        if card is not None:
            return card, [m.strip() for m in answer.get("missing") or [] if m.strip()]
        # Una segunda vuelta con los errores a la vista; más que eso no mejora.
        messages = messages[:2] + [
            {"role": "assistant", "content": json.dumps(answer, ensure_ascii=False)},
            {"role": "user", "content": "La ficha tiene errores. Corregilos y devolvela completa:\n- " + "\n- ".join(errors)},
        ]
    raise CardSuggestionError("No se pudo armar una ficha con ese pedido: " + " ".join(errors[:3]))
