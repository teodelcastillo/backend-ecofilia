"""
La ficha de un asistente: su resultado visual, aparte del informe.

Es una plantilla de bloques guardada en el asistente (``Skill.result_card``).
No produce contenido ni vuelve a llamar al modelo: cada bloque apunta a un paso
del workflow —o al resultado de una skill rápida— y muestra lo que la corrida ya
trae. Por eso rediseñarla cambia también cómo se ven las corridas anteriores.

El back la guarda y la valida; el dibujo es del front (``lib/ficha.ts``). Los
colores no están en la plantilla: salen de los tonos y de la institución.

Los pasos se nombran por título y no por id: guardar un workflow borra y recrea
sus pasos (ver ``SkillWriteSerializer.update``), así que el id no sobrevive.

Contrato: ``backend/docs/contrato-ficha.md``.
"""
from __future__ import annotations

from apps.skill.models import ExecutionOutputMode, SkillStepType, SkillType
from apps.skill.table_schema import schema_has_columns
from apps.user.institution_config import TONES

CARD_VERSION = 1
MAX_BLOCKS = 40
MAX_TITLE = 160
MAX_TEXT = 2000
MAX_TONES = 40
MAX_ROWS = 100

WIDTHS = ("completo", "medio", "tercio")
MEASURES = ("filas", "suma", "promedio")
CHARTS = ("barras", "dona")
EXTENTS = ("completo", "resumen")

# Qué claves lleva cada tipo, además de ``type``, ``title`` y ``width``.
BLOCK_FIELDS: dict[str, tuple[str, ...]] = {
    "veredicto": ("step", "filter", "value_column", "detail_column", "tones"),
    "semaforo": ("step", "filter", "label_column", "value_column", "detail_column", "tones"),
    "indicador": ("step", "filter", "measure", "column", "unit"),
    "grafico": ("step", "filter", "chart", "group_column", "measure", "column"),
    "tabla": ("step", "filter", "columns", "max_rows"),
    "lista": ("step", "filter", "label_column", "text_column"),
    "texto": ("step", "extent"),
    "fuentes": ("step",),
    "nota": ("text",),
}
TABLE_BLOCKS = ("veredicto", "semaforo", "indicador", "grafico", "tabla", "lista")
REQUIRED_COLUMNS = {
    "veredicto": ("value_column",),
    "semaforo": ("label_column", "value_column"),
    "grafico": ("group_column",),
    "lista": ("label_column", "text_column"),
}
COMMON_FIELDS = ("type", "title", "width")
CARD_FIELDS = ("version", "title", "subtitle", "blocks")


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


def _source(step: str, label: str, output_mode: str, table_schema) -> dict:
    is_table = output_mode == ExecutionOutputMode.TABLE and schema_has_columns(table_schema or {})
    return {
        "step": step,
        "label": label,
        "kind": "table" if is_table else "text",
        "columns": _columns(table_schema) if is_table else [],
    }


def sources_of(skill) -> list[dict]:
    """Los datos que una ficha de ``skill`` puede mostrar.

    Un paso que delega en otra skill siempre deja texto (``_run_skill_ref_step``).
    """
    if skill.skill_type == SkillType.QUICK:
        return [_source("", "Resultado", skill.default_output_mode, skill.table_schema)]
    sources, seen = [], set()
    for step in sorted(skill.steps.all(), key=lambda s: s.position):
        # Dos pasos con el mismo título no se distinguen: vale el primero.
        if step.title in seen:
            continue
        seen.add(step.title)
        mode = ExecutionOutputMode.TEXT if step.step_type == SkillStepType.SKILL_REF else step.output_mode
        sources.append(_source(step.title, step.title, mode, step.table_schema))
    return sources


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


def _filter(value, path: str, columns: dict, errors: list[str]):
    if value in (None, "", {}):
        return None
    if not isinstance(value, dict) or set(value) - {"column", "value"}:
        errors.append(f"{path}: tiene que ser {{column, value}} o null.")
        return None
    column = _text(value.get("column"))
    if not column:
        return None
    if column not in columns:
        errors.append(f"{path}.column: «{column}» no es una columna de esa tabla.")
    expected = _text(value.get("value"))
    if not expected:
        errors.append(f"{path}.value: falta el valor que se busca.")
    return {"column": column, "value": expected}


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
        errors.append(f"{path}: tiene que ser {', '.join(options)}.")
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
    }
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
    for key in ("label_column", "value_column", "detail_column", "text_column", "group_column", "column"):
        if key not in fields:
            continue
        out[key] = _text(raw.get(key))
        if out[key] and out[key] not in columns:
            errors.append(f"{path}.{key}: «{out[key]}» no es una columna de esa tabla.")
        elif not out[key] and key in REQUIRED_COLUMNS.get(kind, ()):
            errors.append(f"{path}.{key}: falta elegir la columna.")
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
        out["columns"] = chosen
    if "max_rows" in fields:
        rows = raw.get("max_rows") or 0
        if isinstance(rows, bool) or not isinstance(rows, int) or not 0 <= rows <= MAX_ROWS:
            errors.append(f"{path}.max_rows: un número entre 0 (todas) y {MAX_ROWS}.")
            rows = 0
        out["max_rows"] = rows
    if "text" in fields:
        out["text"] = _short(raw.get("text"), f"{path}.text", MAX_TEXT, errors)
        if not out["text"]:
            errors.append(f"{path}.text: no puede estar vacío.")
    return out


def validate_result_card(raw, sources: list[dict]) -> tuple[dict | None, list[str]]:
    """``(ficha normalizada, [])`` o ``(None, errores)``. ``null`` es «sin ficha».

    Junta todos los errores, como la configuración de las instituciones: quien
    edita los quiere ver todos.
    """
    if raw is None:
        return None, []
    if not isinstance(raw, dict):
        return None, ["ficha: tiene que ser un objeto o null."]
    errors: list[str] = []
    unknown = sorted(set(raw) - set(CARD_FIELDS))
    if unknown:
        errors.append(f"ficha: claves desconocidas: {', '.join(unknown)}.")
    if raw.get("version", CARD_VERSION) != CARD_VERSION:
        errors.append(f"version: tiene que ser {CARD_VERSION}.")
    blocks = raw.get("blocks")
    if not isinstance(blocks, list) or not blocks:
        errors.append("blocks: la ficha necesita al menos un bloque.")
        blocks = []
    if len(blocks) > MAX_BLOCKS:
        errors.append(f"blocks: hasta {MAX_BLOCKS} bloques.")
        blocks = blocks[:MAX_BLOCKS]
    by_step = {source["step"]: source for source in sources}
    card = {
        "version": CARD_VERSION,
        "title": _short(raw.get("title"), "title", MAX_TITLE, errors),
        "subtitle": _short(raw.get("subtitle"), "subtitle", MAX_TITLE, errors),
        "blocks": [_block(b, f"blocks[{i}]", by_step, errors) for i, b in enumerate(blocks)],
    }
    return (None, errors) if errors else (card, [])


# ---------------------------------------------------------------------------
# Cambios en los pasos
# ---------------------------------------------------------------------------

def follow_renamed_steps(card, before: list[tuple[int, str]], after: list[tuple[int, str]]):
    """La ficha con los pasos renombrados seguidos por su posición.

    Un paso se da por renombrado si su título desapareció y en su lugar hay uno
    que antes no existía. Mover pasos no toca nada: el título sigue estando.
    """
    if not isinstance(card, dict):
        return card
    old_titles, new_titles = {t for _, t in before}, {t for _, t in after}
    at_position = dict(after)
    renamed = {
        title: at_position[position]
        for position, title in before
        if title not in new_titles and at_position.get(position) and at_position[position] not in old_titles
    }
    if not renamed:
        return card
    return {
        **card,
        "blocks": [
            {**block, "step": renamed[block["step"]]} if block.get("step") in renamed else block
            for block in card.get("blocks") or []
        ],
    }
