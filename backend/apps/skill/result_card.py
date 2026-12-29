"""
Las fichas de un asistente: su resultado visual, aparte del informe.

Un asistente puede tener varias («Ejecutiva», «Completa»). Cada una es una
plantilla de bloques, y todas juntas viven en ``Skill.result_card``.
Cada bloque apunta a un paso del workflow —o al resultado de una skill rápida— y
muestra lo que la corrida ya trae. Por eso rediseñarla cambia también cómo se ven
las corridas anteriores.

Un workflow que sólo escribe texto no tiene qué dibujar. Para eso la ficha lleva
su **síntesis**: tablas que digieren lo que los pasos ya escribieron. No es un
paso ni sale en el informe, y un bloque la usa como a cualquier otra tabla. Acá
está su definición; la arma ``apps.skill.card_synthesis``.

El back la guarda y la valida; el dibujo es del front (``lib/ficha.ts``). Los
colores no están en la plantilla: salen de los tonos y de la institución.

Los pasos se nombran por título y no por id: guardar un workflow borra y recrea
sus pasos (ver ``SkillWriteSerializer.update``), así que el id no sobrevive.

Contrato: ``backend/docs/contrato-ficha.md``.
"""
from __future__ import annotations

import re
from datetime import date

from apps.skill.models import ExecutionOutputMode, SkillStepType, SkillType
from apps.skill.table_schema import TableSchemaError, normalize_table_schema, schema_has_columns
from apps.user.institution_config import TONES

CARD_VERSION = 2
MAX_CARDS = 6
MAX_NAME = 40
DEFAULT_NAME = "Ficha"
MAX_BLOCKS = 40
MAX_CONDITIONS = 6
MAX_TITLE = 160
MAX_TEXT = 2000
MAX_TONES = 40
MAX_ROWS = 100
MAX_SYNTHESIS = 4
MAX_SYNTHESIS_COLUMNS = 12
MAX_SYNTHESIS_NAME = 60

WIDTHS = ("completo", "medio", "tercio")
# Cómo se alinean los párrafos de toda la ficha; los títulos y las tablas no cambian.
ALIGNS = ("izquierda", "justificado")
MEASURES = ("filas", "suma", "promedio")
CHARTS = ("barras", "dona")
EXTENTS = ("completo", "resumen")
MATCHES = ("todas", "alguna")
ORDERS = ("asc", "desc")
# Los que comparan magnitudes piden una columna de números o de fechas.
COMPARISONS = ("mayor", "menor", "desde", "hasta")
PRESENCE = ("con_dato", "sin_dato")
OPERATORS = ("igual", "distinto", "contiene", *COMPARISONS, *PRESENCE)
# El dibujo de cada uno es del front (``components/ficha/iconos.ts``).
ICONS = (
    "", "agua", "alerta", "balanza", "bosque", "calendario", "clima", "dinero", "documento", "edificio", "energia",
    "escudo", "idea", "industria", "lista", "mapa", "meta", "personas", "salud", "transporte",
)

# Qué claves lleva cada tipo, además de ``type``, ``title``, ``width`` e ``icon``.
_ITEM = ("step", "filter", "sort", "max_rows", "label_column", "value_column", "detail_column")
BLOCK_FIELDS: dict[str, tuple[str, ...]] = {
    # Los que se exploran: cada fila es un ítem que se abre.
    "recorrido": (*_ITEM, "missing_column", "group_column", "tones"),
    "tarjetas": (*_ITEM, "missing_column", "group_column", "tones"),
    "matriz": ("step", "filter", "label_column", "group_column", "value_column", "detail_column", "tones"),
    "linea": ("step", "filter", "max_rows", "label_column", "date_column", "value_column", "detail_column", "tones"),
    "avance": ("step", "filter", "value_column", "tones"),
    "veredicto": ("step", "filter", "sort", "value_column", "detail_column", "tones"),
    "dato": ("step", "filter", "sort", "columns"),
    # Sin paso ni columna, el país es el de la operación.
    "bandera": ("step", "filter", "value_column"),
    "indicador": ("step", "filter", "measure", "column", "unit"),
    "semaforo": (*_ITEM, "tones"),
    "grafico": ("step", "filter", "max_rows", "chart", "group_column", "measure", "column"),
    "tabla": ("step", "filter", "sort", "max_rows", "columns"),
    "lista": ("step", "filter", "sort", "max_rows", "label_column", "text_column"),
    "texto": ("step", "heading", "extent"),
    "analisis": ("exclude", "extent"),
    "fuentes": ("step",),
    "nota": ("text",),
    "seccion": ("text",),
}
TABLE_BLOCKS = tuple(kind for kind, fields in BLOCK_FIELDS.items() if "filter" in fields)
REQUIRED_COLUMNS = {
    "recorrido": ("label_column", "value_column"),
    "tarjetas": ("label_column",),
    "matriz": ("label_column", "group_column", "value_column"),
    "linea": ("label_column", "date_column"),
    "avance": ("value_column",),
    "veredicto": ("value_column",),
    "bandera": ("value_column",),
    "semaforo": ("label_column", "value_column"),
    "grafico": ("group_column",),
    "lista": ("label_column", "text_column"),
}
COMMON_FIELDS = ("type", "title", "width", "icon")
CARD_FIELDS = ("name", "title", "subtitle", "align", "blocks")

# Con qué se completa una clave que se agregó al catálogo después de guardar.
_ADDED_LATER = {"sort": None, "max_rows": 0, "heading": ""}


# ---------------------------------------------------------------------------
# Qué datos hay
# ---------------------------------------------------------------------------

def _columns(table_schema) -> list[dict]:
    """Las columnas, con los valores que toman cuando se conocen de antemano."""
    out = []
    for column in (table_schema or {}).get("columns") or []:
        if isinstance(column, dict) and column.get("key"):
            kind = column.get("type") or "text"
            # Así se muestran los booleanos (``formatCellValue`` en el front).
            allowed = ["Sí", "No"] if kind == "boolean" else list(column.get("allowed_values") or [])
            out.append({
                "key": column["key"],
                "label": column.get("label") or column["key"],
                "type": kind,
                "allowed_values": allowed,
            })
    return out


_HEADING = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t#]*$", re.MULTILINE)


def _headings(*instructions: str) -> list[str]:
    """Los apartados que un paso de texto tiene que traer, según sus instrucciones.

    Es lo que se sabe sin mirar una corrida; el editor suma los que encuentra en
    la que se está previsualizando.
    """
    found = (match.strip("*_: ") for text in instructions for match in _HEADING.findall(text or ""))
    return list(dict.fromkeys(heading for heading in found if 0 < len(heading) <= MAX_TITLE))[:30]


def _source(step: str, label: str, output_mode: str, table_schema, *instructions: str) -> dict:
    is_table = output_mode == ExecutionOutputMode.TABLE and schema_has_columns(table_schema or {})
    return {
        "step": step,
        "label": label,
        "kind": "table" if is_table else "text",
        "columns": _columns(table_schema) if is_table else [],
        "headings": [] if is_table else _headings(*instructions),
    }


def sources_of(skill) -> list[dict]:
    """Los datos que una ficha de ``skill`` puede mostrar.

    Un paso que delega en otra skill siempre deja texto (``_run_skill_ref_step``).
    """
    if skill.skill_type == SkillType.QUICK:
        return [_source("", "Resultado", skill.default_output_mode, skill.table_schema, skill.prompt_template)]
    sources, seen = [], set()
    for step in sorted(skill.steps.all(), key=lambda s: s.position):
        # Dos pasos con el mismo título no se distinguen: vale el primero.
        if step.title in seen:
            continue
        seen.add(step.title)
        mode = ExecutionOutputMode.TEXT if step.step_type == SkillStepType.SKILL_REF else step.output_mode
        sources.append(
            _source(step.title, step.title, mode, step.table_schema, step.format_instructions, step.instructions)
        )
    return sources


def synthesis_sources(synthesis) -> list[dict]:
    """Las tablas de la síntesis, con la misma forma que un paso que devuelve una tabla."""
    return [
        {
            "step": table["name"], "label": table["name"], "kind": "table",
            "columns": _columns(table), "headings": [], "synthesis": True,
        }
        for table in synthesis or []
    ]


# ---------------------------------------------------------------------------
# Validación
# ---------------------------------------------------------------------------

def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _short(value, path: str, limit: int, errors: list[str]) -> str:
    text = _text(value)
    if len(text) > limit:
        errors.append(f"{path}: hasta {limit} caracteres.")
    return text


def _comparable(value: str, kind: str) -> bool:
    if kind == "number":
        return re.fullmatch(r"-?\d+(\.\d+)?", value) is not None
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _condition(raw, path: str, columns: dict, errors: list[str]) -> dict | None:
    if not isinstance(raw, dict) or set(raw) - {"column", "op", "value"}:
        errors.append(f"{path}: tiene que ser {{column, op, value}}.")
        return None
    column, op = _text(raw.get("column")), raw.get("op") or "igual"
    value = str(raw["value"]) if isinstance(raw.get("value"), (int, float)) else _text(raw.get("value"))
    if op not in OPERATORS:
        errors.append(f"{path}.op: tiene que ser {', '.join(OPERATORS)}.")
        return None
    if not column:
        errors.append(f"{path}.column: falta elegir la columna.")
        return None
    if column not in columns:
        errors.append(f"{path}.column: «{column}» no es una columna de esa tabla.")
        return None
    if op in PRESENCE:
        return {"column": column, "op": op, "value": ""}
    if not value:
        errors.append(f"{path}.value: falta el valor que se busca.")
    elif op in COMPARISONS:
        kind = columns[column]["type"]
        if kind not in ("number", "date"):
            errors.append(f"{path}.op: «{op}» compara números o fechas, y «{column}» no lo es.")
        elif not _comparable(value, kind):
            expected = "un número, con punto decimal" if kind == "number" else "una fecha AAAA-MM-DD"
            errors.append(f"{path}.value: tiene que ser {expected}.")
    return {"column": column, "op": op, "value": value}


def _filter(value, path: str, columns: dict, errors: list[str]):
    if value in (None, "", {}):
        return None
    if not isinstance(value, dict) or set(value) - {"match", "conditions"}:
        errors.append(f"{path}: tiene que ser {{match, conditions}} o null.")
        return None
    raw = value.get("conditions") or []
    if not isinstance(raw, list) or len(raw) > MAX_CONDITIONS:
        errors.append(f"{path}.conditions: tiene que ser una lista de hasta {MAX_CONDITIONS}.")
        return None
    match = _choice(value.get("match"), MATCHES, f"{path}.match", errors)
    conditions = [_condition(c, f"{path}.conditions[{i}]", columns, errors) for i, c in enumerate(raw)]
    return {"match": match, "conditions": conditions} if conditions else None


def _sort(value, path: str, columns: dict, errors: list[str]):
    if value in (None, "", {}):
        return None
    if not isinstance(value, dict) or set(value) - {"column", "order"}:
        errors.append(f"{path}: tiene que ser {{column, order}} o null.")
        return None
    column = _text(value.get("column"))
    if not column:
        return None
    if column not in columns:
        errors.append(f"{path}.column: «{column}» no es una columna de esa tabla.")
    return {"column": column, "order": _choice(value.get("order"), ORDERS, f"{path}.order", errors)}


def _tones(value, path: str, errors: list[str]) -> list[dict]:
    if value in (None, ""):
        return []
    if not isinstance(value, list) or len(value) > MAX_TONES:
        errors.append(f"{path}: tiene que ser una lista de hasta {MAX_TONES}.")
        return []
    out = []
    for i, item in enumerate(value):
        item = item if isinstance(item, dict) else {}
        label, tone = _text(item.get("value")), item.get("tone")
        if not label:
            errors.append(f"{path}[{i}].value: no puede estar vacío.")
        if tone not in TONES:
            errors.append(f"{path}[{i}].tone: tiene que ser {', '.join(TONES)}.")
        out.append({"value": label, "tone": tone})
    return out


def _choice(value, options: tuple, path: str, errors: list[str]) -> str:
    if value in (None, ""):
        return options[0]
    if value not in options:
        errors.append(f"{path}: tiene que ser {', '.join(o for o in options if o)}.")
        return options[0]
    return value


def _block(raw, path: str, sources: dict[str, dict], errors: list[str]) -> dict | None:
    if not isinstance(raw, dict):
        errors.append(f"{path}: tiene que ser un objeto.")
        return None
    kind = raw.get("type")
    if not isinstance(kind, str) or kind not in BLOCK_FIELDS:
        errors.append(f"{path}.type: tiene que ser {', '.join(BLOCK_FIELDS)}.")
        return None
    fields = BLOCK_FIELDS[kind]
    unknown = sorted(set(raw) - set(COMMON_FIELDS) - set(fields))
    if unknown:
        errors.append(f"{path}: claves desconocidas: {', '.join(unknown)}.")
    out: dict = {
        "type": kind,
        "title": _short(raw.get("title"), f"{path}.title", MAX_TITLE, errors),
        "width": _choice(raw.get("width"), WIDTHS, f"{path}.width", errors),
        "icon": _choice(raw.get("icon"), ICONS, f"{path}.icon", errors),
    }
    if kind == "bandera" and not _text(raw.get("step")) and not _text(raw.get("value_column")):
        return {**out, "step": "", "filter": None, "value_column": ""}
    columns: dict[str, dict] = {}
    if "step" in fields:
        step = raw.get("step") if isinstance(raw.get("step"), str) else ""
        out["step"] = step
        source = sources.get(step)
        # «fuentes» sin paso junta las citas de toda la corrida.
        if source is None and not (kind == "fuentes" and step == ""):
            errors.append(
                f"{path}.step: el workflow no tiene un paso «{step}»." if step else f"{path}.step: falta elegir el paso."
            )
        elif kind in TABLE_BLOCKS and source["kind"] != "table":
            errors.append(f"{path}.step: «{source['label']}» no devuelve una tabla.")
        elif kind == "texto" and source["kind"] != "text":
            errors.append(f"{path}.step: «{source['label']}» devuelve una tabla, no un texto.")
        elif source is not None:
            columns = {c["key"]: c for c in source["columns"]}
        if kind in TABLE_BLOCKS and not columns:
            return out  # Sin tabla no hay columnas que revisar: ya se avisó.
    if "filter" in fields:
        out["filter"] = _filter(raw.get("filter"), f"{path}.filter", columns, errors)
    if "sort" in fields:
        out["sort"] = _sort(raw.get("sort"), f"{path}.sort", columns, errors)
    for key in ("label_column", "value_column", "detail_column", "missing_column", "text_column", "group_column",
                "date_column", "column"):
        if key not in fields:
            continue
        out[key] = _text(raw.get(key))
        if out[key] and out[key] not in columns:
            errors.append(f"{path}.{key}: «{out[key]}» no es una columna de esa tabla.")
        elif not out[key] and key in REQUIRED_COLUMNS.get(kind, ()):
            errors.append(f"{path}.{key}: falta elegir la columna.")
        elif key == "date_column" and columns[out[key]]["type"] != "date":
            errors.append(f"{path}.{key}: «{out[key]}» no es una columna de fechas.")
    if "measure" in fields:
        out["measure"] = _choice(raw.get("measure"), MEASURES, f"{path}.measure", errors)
        if out["measure"] == "filas":
            out["column"] = ""
        elif not out["column"]:
            errors.append(f"{path}.column: para {out['measure']} falta elegir la columna.")
        elif columns.get(out["column"], {}).get("type", "number") != "number":
            errors.append(f"{path}.column: «{out['column']}» no es una columna numérica.")
    if "tones" in fields:
        out["tones"] = _tones(raw.get("tones"), f"{path}.tones", errors)
    if "chart" in fields:
        out["chart"] = _choice(raw.get("chart"), CHARTS, f"{path}.chart", errors)
    if "unit" in fields:
        out["unit"] = _short(raw.get("unit"), f"{path}.unit", 30, errors)
    if "extent" in fields:
        out["extent"] = _choice(raw.get("extent"), EXTENTS, f"{path}.extent", errors)
    if "columns" in fields:
        chosen = raw.get("columns") or []
        if not isinstance(chosen, list) or not all(isinstance(c, str) for c in chosen):
            errors.append(f"{path}.columns: tiene que ser una lista de columnas.")
            chosen = []
        chosen = list(dict.fromkeys(chosen))
        for column in chosen:
            if column not in columns:
                errors.append(f"{path}.columns: «{column}» no es una columna de esa tabla.")
        if kind == "dato" and not chosen:
            errors.append(f"{path}.columns: falta elegir qué dato mostrar.")
        out["columns"] = chosen
    if "max_rows" in fields:
        rows = raw.get("max_rows") or 0
        if isinstance(rows, bool) or not isinstance(rows, int) or not 0 <= rows <= MAX_ROWS:
            errors.append(f"{path}.max_rows: un número entre 0 (todas) y {MAX_ROWS}.")
            rows = 0
        out["max_rows"] = rows
    if "heading" in fields:
        out["heading"] = _short(raw.get("heading"), f"{path}.heading", MAX_TITLE, errors)
    if "exclude" in fields:
        excluded = raw.get("exclude") or []
        if not isinstance(excluded, list) or not all(isinstance(e, str) for e in excluded):
            errors.append(f"{path}.exclude: tiene que ser una lista de pasos.")
            excluded = []
        out["exclude"] = list(dict.fromkeys(excluded))
        for step in out["exclude"]:
            if step not in sources:
                errors.append(f"{path}.exclude: el workflow no tiene un paso «{step}».")
        if sources and not set(sources) - set(out["exclude"]):
            errors.append(f"{path}.exclude: tiene que quedar al menos un paso.")
    if "text" in fields:
        out["text"] = _short(raw.get("text"), f"{path}.text", MAX_TEXT, errors)
        if kind == "nota" and not out["text"]:
            errors.append(f"{path}.text: no puede estar vacío.")
    if kind == "seccion":
        out["width"] = "completo"
        if not out["title"]:
            errors.append(f"{path}.title: una sección necesita título.")
    return out


def validate_synthesis(raw, sources: list[dict]) -> tuple[list[dict], list[str]]:
    """La definición de la síntesis: ``([{name, instructions, columns}], errores)``.

    El nombre de cada tabla hace de paso en los bloques, así que no puede
    repetir el de un paso del workflow.
    """
    if raw in (None, ""):
        return [], []
    if not isinstance(raw, list) or len(raw) > MAX_SYNTHESIS:
        return [], [f"synthesis: tiene que ser una lista de hasta {MAX_SYNTHESIS} tablas."]
    errors: list[str] = []
    out, taken = [], {source["step"].casefold() for source in sources}
    for i, item in enumerate(raw):
        path = f"synthesis[{i}]"
        if not isinstance(item, dict) or set(item) - {"name", "instructions", "columns"}:
            errors.append(f"{path}: tiene que ser {{name, instructions, columns}}.")
            continue
        name = _short(item.get("name"), f"{path}.name", MAX_SYNTHESIS_NAME, errors)
        if not name:
            errors.append(f"{path}.name: falta el nombre.")
        elif name.casefold() in taken:
            errors.append(f"{path}.name: ya hay un paso o una síntesis «{name}».")
        taken.add(name.casefold())
        columns = item.get("columns")
        if isinstance(columns, list) and len(columns) > MAX_SYNTHESIS_COLUMNS:
            errors.append(f"{path}.columns: hasta {MAX_SYNTHESIS_COLUMNS} columnas.")
            continue
        try:
            columns = normalize_table_schema({"columns": columns})["columns"]
        except TableSchemaError as exc:
            errors.append(f"{path}.columns: {exc}")
            continue
        out.append({
            "name": name,
            "instructions": _short(item.get("instructions"), f"{path}.instructions", MAX_TEXT, errors),
            "columns": columns,
        })
    return out, errors


def validate_card(raw, sources: list[dict], path: str = "") -> tuple[dict | None, list[str]]:
    """Una sola ficha: ``(normalizada, [])`` o ``(None, errores)``.

    Junta todos los errores, como la configuración de las instituciones: quien
    edita los quiere ver todos.
    """
    if not isinstance(raw, dict):
        return None, [f"{path or 'ficha'}: tiene que ser un objeto."]
    at = f"{path}." if path else ""
    errors: list[str] = []
    unknown = sorted(set(raw) - set(CARD_FIELDS))
    if unknown:
        errors.append(f"{path or 'ficha'}: claves desconocidas: {', '.join(unknown)}.")
    blocks = raw.get("blocks")
    if not isinstance(blocks, list) or not blocks:
        errors.append(f"{at}blocks: la ficha necesita al menos un bloque.")
        blocks = []
    if len(blocks) > MAX_BLOCKS:
        errors.append(f"{at}blocks: hasta {MAX_BLOCKS} bloques.")
        blocks = blocks[:MAX_BLOCKS]
    by_step = {source["step"]: source for source in sources}
    card = {
        "name": _short(raw.get("name"), f"{at}name", MAX_NAME, errors) or DEFAULT_NAME,
        "title": _short(raw.get("title"), f"{at}title", MAX_TITLE, errors),
        "subtitle": _short(raw.get("subtitle"), f"{at}subtitle", MAX_TITLE, errors),
        "align": _choice(raw.get("align"), ALIGNS, f"{at}align", errors),
        "blocks": [_block(b, f"{at}blocks[{i}]", by_step, errors) for i, b in enumerate(blocks)],
    }
    return (None, errors) if errors else (card, [])


def validate_result_card(raw, sources: list[dict]) -> tuple[dict | None, list[str]]:
    """Las fichas de un asistente: ``(normalizadas, [])`` o ``(None, errores)``.

    ``null`` es «sin ficha».
    """
    if raw is None:
        return None, []
    raw = upgrade_card(raw)
    if not isinstance(raw, dict):
        return None, ["ficha: tiene que ser un objeto o null."]
    errors: list[str] = []
    unknown = sorted(set(raw) - {"version", "cards", "synthesis"})
    if unknown:
        errors.append(f"ficha: claves desconocidas: {', '.join(unknown)}.")
    if raw.get("version", CARD_VERSION) != CARD_VERSION:
        errors.append(f"version: tiene que ser {CARD_VERSION}.")
    cards = raw.get("cards")
    if not isinstance(cards, list) or not cards:
        errors.append("cards: hace falta al menos una ficha.")
        cards = []
    if len(cards) > MAX_CARDS:
        errors.append(f"cards: hasta {MAX_CARDS} fichas por asistente.")
        cards = cards[:MAX_CARDS]
    synthesis, synthesis_errors = validate_synthesis(raw.get("synthesis"), sources)
    errors.extend(synthesis_errors)
    sources = [*sources, *synthesis_sources(synthesis)]
    out, names = [], set()
    for i, item in enumerate(cards):
        card, card_errors = validate_card(item, sources, f"cards[{i}]")
        errors.extend(card_errors)
        if card is None:
            continue
        if card["name"].casefold() in names:
            errors.append(f"cards[{i}].name: ya hay otra ficha «{card['name']}».")
        names.add(card["name"].casefold())
        out.append(card)
    return (None, errors) if errors else ({"version": CARD_VERSION, "cards": out, "synthesis": synthesis}, [])


# ---------------------------------------------------------------------------
# Lectura
# ---------------------------------------------------------------------------

def upgrade_card(raw):
    """Lo guardado con la forma vigente.

    La versión 1 era una sola ficha, y su filtro, una columna y un valor. Se
    convierte al leer: así una ficha vieja se ve igual sin migrar datos.
    """
    if not isinstance(raw, dict) or not isinstance(raw.get("blocks"), list) or "cards" in raw:
        return raw
    blocks = []
    for block in raw["blocks"]:
        if not isinstance(block, dict) or not isinstance(block.get("type"), str):
            blocks.append(block)
            continue
        fields = BLOCK_FIELDS.get(block["type"], ())
        block = {**{k: v for k, v in _ADDED_LATER.items() if k in fields}, **block}
        old = block.get("filter")
        if isinstance(old, dict) and "column" in old:
            block["filter"] = {
                "match": "todas",
                "conditions": [{"column": old.get("column"), "op": "igual", "value": old.get("value")}],
            } if old.get("column") else None
        blocks.append(block)
    card = {k: v for k, v in raw.items() if k != "version"}
    return {"version": CARD_VERSION, "cards": [{"name": DEFAULT_NAME, **card, "blocks": blocks}]}


# ---------------------------------------------------------------------------
# Cambios en los pasos
# ---------------------------------------------------------------------------

def follow_renamed_steps(card, before: list[tuple[int, str]], after: list[tuple[int, str]]):
    """Las fichas con los pasos renombrados seguidos por su posición.

    Un paso se da por renombrado si su título desapareció y en su lugar hay uno
    que antes no existía. Mover pasos no toca nada: el título sigue estando. Un
    paso borrado queda nombrado en su bloque, para que el editor avise; de la
    lista de excluidos se va, porque ahí ya no significa nada.
    """
    card = upgrade_card(card)
    if not isinstance(card, dict):
        return card
    old_titles, new_titles = {t for _, t in before}, {t for _, t in after}
    at_position = dict(after)
    renamed = {
        title: at_position[position]
        for position, title in before
        if title not in new_titles and at_position.get(position) and at_position[position] not in old_titles
    }

    def follow(block: dict) -> dict:
        block = dict(block)
        if block.get("step") in renamed:
            block["step"] = renamed[block["step"]]
        if block.get("exclude"):
            followed = [renamed.get(step, step) for step in block["exclude"]]
            block["exclude"] = [step for step in followed if step in new_titles]
        return block

    return {
        **card,
        "cards": [{**c, "blocks": [follow(b) for b in c.get("blocks") or []]} for c in card.get("cards") or []],
    }


def count_blocks(card) -> int:
    """Cuántos bloques suman las fichas guardadas, para la auditoría."""
    card = upgrade_card(card)
    return sum(len(c.get("blocks") or []) for c in card["cards"]) if card else 0
