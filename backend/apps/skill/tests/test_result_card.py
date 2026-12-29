"""La ficha de un asistente: qué se guarda, quién la edita y cómo se propone."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from apps.project.models import Project
from apps.skill import result_card_prompt
from apps.skill.models import ExecutionStatus, Skill, SkillExecution, SkillScope, SkillStep, SkillType
from apps.skill.result_card import (
    BLOCK_FIELDS,
    follow_renamed_steps,
    sources_of,
    upgrade_card,
    validate_card,
    validate_result_card,
)
from apps.user.models import AuditEvent, Organization
from apps.user.tests.fixtures import make_superadmin

User = get_user_model()

TABLE = {
    "name": "Criterios",
    "description": "",
    "columns": [
        {"key": "criterio", "label": "Criterio", "type": "text"},
        {"key": "resultado", "label": "Resultado", "type": "enum", "allowed_values": ["Cumple", "No cumple"]},
        {"key": "monto", "label": "Monto", "type": "number"},
        {"key": "falta", "label": "Falta", "type": "text"},
        {"key": "vence", "label": "Vence", "type": "date"},
    ],
}


def _workflow(slug="flujo", **extra):
    skill = Skill.objects.create(
        name=f"Flujo {slug}", slug=slug, skill_type=SkillType.COPILOT, allowed_contexts=["project"], **extra
    )
    SkillStep.objects.create(skill=skill, position=1, title="Contexto", instructions="Contá el contexto")
    SkillStep.objects.create(
        skill=skill, position=2, title="Criterios", instructions="Evaluá", output_mode="table", table_schema=TABLE
    )
    return skill


def _one(*blocks, name="Ficha"):
    return {"name": name, "title": "Ficha", "subtitle": "", "blocks": list(blocks)}


def _card(*blocks, **extra):
    return {"version": 2, "cards": [_one(*blocks)], **extra}


def _v1(*blocks):
    """Como se guardaba cuando un asistente tenía una sola ficha."""
    return {"version": 1, "title": "Ficha", "subtitle": "", "blocks": list(blocks)}


def _where(column, op, value="", *more, match="todas"):
    conditions = [{"column": column, "op": op, "value": value}, *more]
    return {"match": match, "conditions": conditions}


SEMAFORO = {
    "type": "semaforo", "title": "Criterios", "width": "completo", "icon": "", "step": "Criterios",
    "filter": None, "sort": None, "max_rows": 0, "label_column": "criterio", "value_column": "resultado", "detail_column": "",
    "tones": [{"value": "Cumple", "tone": "ok"}, {"value": "No cumple", "tone": "critico"}],
}


RECORRIDO = {
    "type": "recorrido", "title": "Riesgos", "step": "Riesgos", "label_column": "riesgo", "value_column": "nivel",
    "detail_column": "porque", "missing_column": "falta", "group_column": "",
    "tones": [{"value": "Alto", "tone": "critico"}, {"value": "Bajo", "tone": "ok"}],
}


def _digest(**extra):
    """Una tabla de la síntesis: lo que la ficha lee de un paso que sólo escribió texto."""
    return {
        "name": "Riesgos",
        "instructions": "Una fila por riesgo.",
        "columns": [
            {"key": "riesgo", "label": "Riesgo", "type": "text", "prompt_hint": "En pocas palabras"},
            {"key": "nivel", "label": "Nivel", "type": "enum", "allowed_values": ["Alto", "Bajo", "Falta información"]},
            {"key": "porque", "label": "Por qué", "type": "text"},
            {"key": "falta", "label": "Qué falta", "type": "text"},
            {"key": "monto", "label": "Monto", "type": "number"},
        ],
        **extra,
    }


class ResultCardTestCase(APITestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="A", slug="inst-a")
        self.superadmin = make_superadmin()
        self.member = User.objects.create_user(email="m@a.org", password="x", organization=self.org)
        self.skill = _workflow(scope=SkillScope.ORGANIZATION, organization=self.org)
        self.url = "/api/skills/flujo/result-card/"

    def _put(self, card, user=None):
        self.client.force_authenticate(user or self.superadmin)
        return self.client.put(self.url, {"card": card}, format="json")

    # -- Validación ---------------------------------------------------------

    def _errors(self, *blocks):
        card, errors = validate_result_card(_card(*blocks), sources_of(self.skill))
        self.assertIsNone(card)
        return " ".join(errors)

    def test_sources_describe_text_and_table_steps(self):
        text, table = sources_of(self.skill)
        self.assertEqual((text["step"], text["kind"], text["columns"]), ("Contexto", "text", []))
        self.assertEqual((table["step"], table["kind"]), ("Criterios", "table"))
        self.assertEqual(table["columns"][1]["allowed_values"], ["Cumple", "No cumple"])

    def test_a_quick_skill_shows_its_own_result(self):
        quick = Skill.objects.create(
            name="R", slug="rapida", skill_type=SkillType.QUICK, prompt_template="x",
            default_output_mode="table", table_schema=TABLE,
        )
        self.assertEqual([(s["step"], s["kind"]) for s in sources_of(quick)], [("", "table")])
        card, errors = validate_result_card(_card({**SEMAFORO, "step": ""}), sources_of(quick))
        self.assertEqual(errors, [])
        self.assertEqual(card["cards"][0]["blocks"][0]["step"], "")

    def test_rejects_what_does_not_exist(self):
        self.assertIn("no tiene un paso «Otro»", self._errors({**SEMAFORO, "step": "Otro"}))
        self.assertIn("no devuelve una tabla", self._errors({**SEMAFORO, "step": "Contexto"}))
        self.assertIn("«nada» no es una columna", self._errors({**SEMAFORO, "value_column": "nada"}))
        self.assertIn("falta elegir la columna", self._errors({**SEMAFORO, "label_column": ""}))
        self.assertIn(".type:", self._errors({"type": "html", "title": "x"}))
        self.assertIn("claves desconocidas: color", self._errors({**SEMAFORO, "color": "#ff0000"}))
        self.assertIn(".tone:", self._errors({**SEMAFORO, "tones": [{"value": "Cumple", "tone": "rojo"}]}))
        self.assertIn(
            "no es una columna numérica",
            self._errors({"type": "indicador", "step": "Criterios", "measure": "suma", "column": "criterio"}),
        )
        self.assertIn("al menos un bloque", self._errors())

    def test_malformed_values_are_errors_and_not_a_crash(self):
        for raw in ([], "x", 3, {"blocks": "x"}, {"blocks": 3}, {"cards": "x"}, {"version": 2, "cards": [3, {"blocks": 3}]},
                    _v1(None, 3, {"type": []}), _card({**SEMAFORO, "sort": 3}), _card({**SEMAFORO, "filter": {"conditions": 3}}),
                    _card({**SEMAFORO, "filter": {"conditions": [3, {"column": [], "op": {}}]}}), {"blocks": [None, 3, {"type": []}]},
                    _card({**SEMAFORO, "step": {}, "tones": {"a": 1}}),
                    _card({**SEMAFORO, "tones": ["x"], "filter": [1]}),
                    _card({"type": "tabla", "step": "Criterios", "columns": [{}], "max_rows": "9"})):
            card, errors = validate_result_card(raw, sources_of(self.skill))
            self.assertIsNone(card, raw)
            self.assertTrue(errors, raw)

    def _ok(self, *blocks):
        card, errors = validate_card(_one(*blocks), sources_of(self.skill))
        self.assertEqual(errors, [])
        return card["blocks"]

    def test_filters_take_several_conditions_and_an_order(self):
        cinco = {
            "type": "tabla", "title": "Montos", "step": "Criterios", "columns": ["criterio", "monto"], "max_rows": 5,
            "filter": _where("resultado", "distinto", "Cumple", {"column": "monto", "op": "desde", "value": 1000.5}),
            "sort": {"column": "monto", "order": "desc"},
        }
        block = self._ok(cinco)[0]
        self.assertEqual(block["filter"]["match"], "todas")
        self.assertEqual(block["filter"]["conditions"][1], {"column": "monto", "op": "desde", "value": "1000.5"})
        self.assertEqual(block["sort"], {"column": "monto", "order": "desc"})
        self._ok({**SEMAFORO, "filter": _where("vence", "hasta", "2027-03-15")})
        # «Sin dato» no compara con nada: el valor que venga no se guarda.
        block = self._ok({**SEMAFORO, "filter": _where("falta", "sin_dato", "x")})[0]
        self.assertEqual(block["filter"]["conditions"][0]["value"], "")

    def test_rejects_filters_that_cannot_be_evaluated(self):
        def errors(where=None, sort=None):
            return self._errors({**SEMAFORO, "filter": where, "sort": sort})

        self.assertIn("compara números o fechas", errors(_where("criterio", "mayor", "3")))
        self.assertIn("un número, con punto decimal", errors(_where("monto", "mayor", "1.000,50")))
        self.assertIn("una fecha AAAA-MM-DD", errors(_where("vence", "hasta", "15/03/2027")))
        self.assertIn("falta el valor", errors(_where("resultado", "igual")))
        self.assertIn(".op:", errors(_where("resultado", "parecido", "x")))
        self.assertIn("«nada» no es una columna", errors(_where("nada", "igual", "x")))
        self.assertIn("«nada» no es una columna", errors(sort={"column": "nada", "order": "asc"}))
        self.assertIn(".match:", errors(_where("criterio", "igual", "x", match="ninguna")))

    def test_a_single_value_a_part_and_the_whole_analysis(self):
        dato, parte, seccion, todo = self._ok(
            {"type": "dato", "title": "", "step": "Criterios", "columns": ["criterio", "vence"]},
            {"type": "texto", "title": "", "step": "Contexto", "heading": "Antecedentes", "extent": "completo"},
            {"type": "seccion", "title": "Detalle", "width": "medio"},
            {"type": "analisis", "title": "", "exclude": ["Contexto"], "extent": "completo"},
        )
        self.assertEqual((dato["columns"], dato["filter"], dato["sort"]), (["criterio", "vence"], None, None))
        self.assertEqual(parte["heading"], "Antecedentes")
        self.assertEqual(seccion["width"], "completo")
        self.assertEqual(todo["exclude"], ["Contexto"])
        self.assertIn("qué dato mostrar", self._errors({"type": "dato", "step": "Criterios", "columns": []}))
        self.assertIn("necesita título", self._errors({"type": "seccion", "title": ""}))
        self.assertIn("no tiene un paso «Otro»", self._errors({"type": "analisis", "exclude": ["Otro"]}))
        self.assertIn("al menos un paso", self._errors({"type": "analisis", "exclude": ["Contexto", "Criterios"]}))

    def test_a_text_step_lists_the_headings_it_was_asked_for(self):
        self.skill.steps.filter(title="Contexto").update(format_instructions="## Antecedentes\ntexto\n### **Riesgos** ##")
        self.assertEqual(sources_of(self.skill)[0]["headings"], ["Antecedentes", "Riesgos"])

    def test_visual_blocks_need_columns_that_can_be_drawn(self):
        table = {"step": "Criterios", "title": "x"}
        for block, error in (
            ({"type": "recorrido", "label_column": "criterio"}, "value_column: falta elegir la columna"),
            ({"type": "matriz", "label_column": "criterio", "value_column": "resultado"}, "group_column: falta elegir"),
            ({"type": "linea", "label_column": "criterio", "date_column": "monto"}, "«monto» no es una columna de fechas"),
            ({"type": "avance"}, "value_column: falta elegir la columna"),
            ({"type": "avance", "value_column": "resultado", "icon": "cohete"}, ".icon: tiene que ser agua"),
        ):
            self.assertIn(error, self._errors({**table, **block}))
        blocks = self._ok(
            {**table, "type": "tarjetas", "label_column": "criterio", "icon": "bosque"},
            {**table, "type": "linea", "label_column": "criterio", "date_column": "vence"},
            {**table, "type": "avance", "value_column": "resultado", "tones": [{"value": "Cumple", "tone": "ok"}]},
        )
        self.assertEqual((blocks[0]["icon"], blocks[0]["group_column"], blocks[0]["max_rows"]), ("bosque", "", 0))

    def test_the_paragraphs_can_be_justified(self):
        for sent, saved in (({}, "izquierda"), ({"align": "justificado"}, "justificado")):
            card, errors = validate_card({**_one(SEMAFORO), **sent}, sources_of(self.skill))
            self.assertEqual((errors, card["align"]), ([], saved))
        _, errors = validate_card({**_one(SEMAFORO), "align": "centro"}, sources_of(self.skill))
        self.assertIn("align: tiene que ser izquierda, justificado", " ".join(errors))

    def test_a_flag_comes_from_the_operation_or_from_a_column(self):
        flag = {"type": "bandera", "title": "País", "width": "tercio", "icon": ""}
        own, listed = self._ok(flag, {**flag, "step": "Criterios", "value_column": "criterio"})
        self.assertEqual(own, {**flag, "step": "", "filter": None, "value_column": ""})
        self.assertEqual((listed["step"], listed["value_column"]), ("Criterios", "criterio"))
        # Con un paso elegido, la columna no se supone.
        self.assertIn("value_column: falta elegir la columna", self._errors({**flag, "step": "Criterios"}))
        self.assertIn("falta elegir el paso", self._errors({**flag, "value_column": "criterio"}))
        self.assertIn("no devuelve una tabla", self._errors({**flag, "step": "Contexto", "value_column": "criterio"}))

    def test_the_synthesis_is_one_more_table_for_the_blocks(self):
        response = self._put(_card(RECORRIDO, synthesis=[_digest()]))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["card"]["synthesis"][0]["columns"][0]["prompt_hint"], "En pocas palabras")
        # Los pasos siguen siendo los del workflow: la síntesis viaja con la ficha.
        self.assertEqual([s["step"] for s in response.data["sources"]], ["Contexto", "Criterios"])

        self.assertIn("no tiene un paso «Riesgos»", self._errors(RECORRIDO))
        for synthesis, error in (
            ([_digest(name="contexto")], "ya hay un paso o una síntesis «contexto»"),
            ([_digest(), _digest()], "ya hay un paso o una síntesis «Riesgos»"),
            ([_digest(name=" ")], "synthesis[0].name: falta el nombre"),
            ([_digest(columns=[])], "synthesis[0].columns"),
            ([_digest(columns=[{"key": f"c{i}"} for i in range(13)])], "hasta 12 columnas"),
            ([_digest(prompt="x")], "tiene que ser {name, instructions, columns}"),
            ([_digest(name=str(i)) for i in range(5)], "hasta 4 tablas"),
            ("x", "lista de hasta 4 tablas"),
            ([3], "synthesis[0]"),
        ):
            card, errors = validate_result_card(_card(SEMAFORO, synthesis=synthesis), sources_of(self.skill))
            self.assertIsNone(card)
            self.assertIn(error, " ".join(errors))

    def test_several_cards_with_different_names(self):
        two = {"version": 2, "cards": [_one(SEMAFORO, name="Ejecutiva"), _one(SEMAFORO, name="Completa")]}
        response = self._put(two)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([c["name"] for c in response.data["card"]["cards"]], ["Ejecutiva", "Completa"])

        two["cards"][1]["name"] = "ejecutiva"
        self.assertIn("ya hay otra ficha", str(self._put(two).data))
        self.assertIn("al menos una ficha", str(self._put({"version": 2, "cards": []}).data))
        self.assertIn("hasta 6 fichas", str(self._put({"version": 2, "cards": [_one(SEMAFORO, name=str(i)) for i in range(7)]}).data))

    def test_a_card_saved_before_still_works(self):
        old = {k: v for k, v in SEMAFORO.items() if k not in ("sort", "max_rows", "icon")}
        Skill.objects.filter(pk=self.skill.pk).update(
            result_card=_v1({**old, "filter": {"column": "resultado", "value": "No cumple"}}, {**old, "filter": None})
        )
        self.client.force_authenticate(self.superadmin)
        card = self.client.get(self.url).data["card"]
        filtered, plain = card["cards"][0]["blocks"]
        self.assertEqual(filtered["filter"], _where("resultado", "igual", "No cumple"))
        self.assertEqual({**plain, "icon": ""}, SEMAFORO)
        # Lo que se lee se puede volver a guardar, completando lo que después se sumó, y también lo viejo.
        saved = self._put(card).data["card"]
        self.assertEqual(saved["cards"][0]["blocks"], [{**filtered, "icon": ""}, SEMAFORO])
        self.assertEqual(saved["synthesis"], [])
        self.assertEqual(self._put(_v1(old)).data["card"]["cards"][0]["blocks"], [SEMAFORO])
        self.assertIsNone(upgrade_card(None))

    # -- Guardar ------------------------------------------------------------

    def test_save_read_and_remove(self):
        response = self._put(_card(SEMAFORO, {"type": "fuentes", "title": "Fuentes", "step": ""}))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["card"]["cards"][0]["blocks"][0], SEMAFORO)
        event = AuditEvent.objects.get(action="skill.result_card.changed")
        self.assertEqual((event.organization, event.data["blocks_after"]), (self.org, 2))

        detail = self.client.get("/api/skills/flujo/").data
        self.assertTrue(detail["has_result_card"])

        self.assertEqual(self._put(None).status_code, 200)
        self.skill.refresh_from_db()
        self.assertIsNone(self.skill.result_card)

    def test_invalid_card_is_not_saved_and_lists_every_error(self):
        response = self._put(_card({**SEMAFORO, "step": "Otro"}, {"type": "nota", "text": ""}))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(len(response.data["card"]), 2)
        self.skill.refresh_from_db()
        self.assertIsNone(self.skill.result_card)

    def test_malformed_bodies(self):
        self.client.force_authenticate(self.superadmin)
        for body in ([], ["card"], {}):
            self.assertEqual(self.client.put(self.url, body, format="json").status_code, 400, body)
            self.assertEqual(self.client.post(f"{self.url}suggest/", body, format="json").status_code, 400, body)

    def test_saving_does_not_touch_the_definition(self):
        from apps.skill.definition import fingerprint, serialize_definition

        before = (fingerprint(serialize_definition(self.skill)), list(self.skill.steps.values_list("pk", flat=True)))
        self._put(_card(SEMAFORO))
        self.skill.refresh_from_db()
        self.assertEqual(
            before,
            (fingerprint(serialize_definition(self.skill)), list(self.skill.steps.values_list("pk", flat=True))),
        )

    def test_who_can(self):
        self.assertEqual(self._put(_card(SEMAFORO), self.member).status_code, 403)
        response = self.client.get(self.url)
        self.assertEqual((response.status_code, response.data["can_edit"], response.data["can_suggest"]), (200, False, False))
        for path in ("suggest/", "suggest-prompt/"):
            self.assertEqual(self.client.post(f"{self.url}{path}", {"prompt": "x"}, format="json").status_code, 403)
        outsider = User.objects.create_user(email="z@z.org", password="x")
        self.client.force_authenticate(outsider)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    # -- Cambios del workflow -----------------------------------------------

    def test_follows_renamed_steps_when_the_workflow_is_saved(self):
        self._put(_card(SEMAFORO))
        response = self.client.patch(
            "/api/skills/flujo/",
            {"steps": [
                {"position": 1, "title": "Contexto", "instructions": "x"},
                {"position": 2, "title": "Evaluación", "instructions": "x", "output_mode": "table", "table_schema": TABLE},
            ]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.skill.refresh_from_db()
        self.assertEqual(self.skill.result_card["cards"][0]["blocks"][0]["step"], "Evaluación")

    def test_moving_or_removing_steps_is_not_a_rename(self):
        card = _card(SEMAFORO)
        before = [(1, "Contexto"), (2, "Criterios")]
        self.assertEqual(follow_renamed_steps(card, before, [(1, "Criterios"), (2, "Contexto")]), card)
        self.assertEqual(follow_renamed_steps(card, before, [(1, "Contexto")]), card)

    def test_excluded_steps_follow_the_workflow_too(self):
        card = _card({"type": "analisis", "title": "", "width": "completo", "exclude": ["Contexto", "Criterios"]})
        after = follow_renamed_steps(card, [(1, "Contexto"), (2, "Criterios"), (3, "Cierre")], [(1, "Marco"), (3, "Cierre")])
        self.assertEqual(after["cards"][0]["blocks"][0]["exclude"], ["Marco"])

    def test_the_copy_keeps_the_card(self):
        self._put(_card(SEMAFORO))
        slug = self.client.post("/api/skills/flujo/duplicate/", {}, format="json").data["slug"]
        self.assertEqual(Skill.objects.get(slug=slug).result_card["cards"][0]["blocks"], [SEMAFORO])

    # -- En la corrida ------------------------------------------------------

    def test_the_execution_brings_the_current_card_but_not_in_listings(self):
        execution = SkillExecution.objects.create(
            skill=self.skill, owner=self.superadmin, status=ExecutionStatus.COMPLETED
        )
        self._put(_card(SEMAFORO))
        detail = self.client.get(f"/api/skills/executions/{execution.pk}/").data
        self.assertEqual(detail["result_card"]["cards"][0]["blocks"], [SEMAFORO])
        self.assertEqual(detail["skill_organization_slug"], "inst-a")
        listed = self.client.get("/api/skills/executions/?view=summary").data
        rows = listed["results"] if isinstance(listed, dict) else listed
        self.assertEqual(len(rows), 1)
        self.assertNotIn("result_card", rows[0])
        self.assertNotIn("context_country", rows[0])

    def test_the_execution_says_the_country_of_its_operation(self):
        project = Project.objects.create(name="Agua", owner=self.superadmin, context_notes={"pais": " Perú "})
        run = {"skill": self.skill, "owner": self.superadmin, "status": ExecutionStatus.COMPLETED}
        with_country = SkillExecution.objects.create(**run, project=project)
        without = SkillExecution.objects.create(**run)
        self.client.force_authenticate(self.superadmin)
        seen = [self.client.get(f"/api/skills/executions/{e.pk}/").data["context_country"] for e in (with_country, without)]
        self.assertEqual(seen, ["Perú", ""])


def _flat(**fields):
    """Un bloque como lo devuelve el modelo: plano, con todas las claves."""
    empty = {
        name: ([] if spec["type"] == "array" else 0 if spec["type"] == "integer" else spec.get("enum", [""])[0])
        for name, spec in result_card_prompt.RESPONSE_SCHEMA["properties"]["blocks"]["items"]["properties"].items()
    }
    return {**empty, **fields}


class SuggestCardTestCase(APITestCase):
    def setUp(self):
        self.superadmin = make_superadmin()
        self.skill = _workflow()
        self.client.force_authenticate(self.superadmin)

    def test_a_workflow_that_only_writes_gets_tables_of_its_own(self):
        """Sin una tabla no hay nada que dibujar: la propuesta trae la síntesis que hace falta."""
        block = _flat(**{**RECORRIDO, "step": "n1", "icon": "alerta"})
        answer = self._answer(block, synthesis=[_digest()])
        response, call = self._suggest(answer)
        self.assertEqual(response.status_code, 200, response.data)
        proposed = response.data["card"]["blocks"][0]
        self.assertEqual((proposed["step"], proposed["icon"]), ("Riesgos", "alerta"))
        self.assertEqual([t["name"] for t in response.data["synthesis"]], ["Riesgos"])
        self.assertIn("La síntesis: tablas propias de la ficha", call.call_args.args[0][0]["content"])

        # La que ya está no se pierde: otra ficha la puede estar usando.
        saved = response.data["synthesis"]
        extra = {"key": "plazo", "label": "Plazo", "type": "date", "allowed_values": [], "prompt_hint": ""}
        more = [_digest(name="riesgos", columns=[extra, saved[0]["columns"][0]]), _digest(name="Datos")]
        response, call = self._suggest(
            self._answer(block, _flat(type="avance", step="s1", value_column="nivel"), synthesis=more), synthesis=saved,
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([t["name"] for t in response.data["synthesis"]], ["Riesgos", "Datos"])
        self.assertEqual([c["key"] for c in response.data["synthesis"][0]["columns"]][-2:], ["monto", "plazo"])
        self.assertIn("s1 · Riesgos · tabla", call.call_args.args[0][1]["content"])

        response, call = self._suggest(answer, synthesis=[{"name": ""}])
        self.assertEqual((response.status_code, call.call_count), (400, 0))

    def _suggest(self, *answers, **payload):
        with patch.object(result_card_prompt, "resolve_model", return_value="claude-x"), patch.object(
            result_card_prompt, "anthropic_structured_completion", side_effect=answers
        ) as call:
            response = self.client.post(
                "/api/skills/flujo/result-card/suggest/", {"prompt": "Mostrá los criterios", **payload}, format="json"
            )
        return response, call

    def _answer(self, *blocks, missing=(), synthesis=()):
        return ({
            "synthesis": list(synthesis), "name": "Ejecutiva", "title": "Ficha", "subtitle": "",
            "blocks": list(blocks), "missing": list(missing),
        }, {})

    def test_proposes_without_saving(self):
        block = _flat(
            type="semaforo", title="Criterios", step="p2", label_column="criterio", value_column="resultado",
            tones=[{"value": "Cumple", "tone": "ok"}],
        )
        response, call = self._suggest(self._answer(block, missing=["Falta el país."]))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["card"]["blocks"][0]["step"], "Criterios")
        self.assertNotIn("text", response.data["card"]["blocks"][0])
        self.assertEqual(response.data["missing"], ["Falta el país."])
        self.skill.refresh_from_db()
        self.assertIsNone(self.skill.result_card)
        self.assertIn("p2 · Criterios · tabla", call.call_args.args[0][1]["content"])

    def test_retries_once_with_the_errors(self):
        bad = _flat(type="texto", title="X", step="p9")
        good = _flat(type="texto", title="X", step="p1")
        response, call = self._suggest(self._answer(bad), self._answer(good))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn("«p9»", call.call_args_list[1].args[0][-1]["content"])

        response, call = self._suggest(self._answer(bad), self._answer(bad))
        self.assertEqual((response.status_code, call.call_count), (422, 2))

    def test_sends_the_current_card_with_short_keys(self):
        current = _one(
            {**SEMAFORO, "filter": _where("resultado", "igual", "Cumple"), "sort": {"column": "monto", "order": "desc"}},
            {"type": "analisis", "exclude": ["Contexto"], "extent": "completo"},
            name="Ejecutiva",
        )
        good = _flat(type="texto", title="X", step="p1")
        _, call = self._suggest(self._answer(good), card=current)
        content = call.call_args.args[0][1]["content"]
        self.assertIn("<ficha_actual>", content)
        self.assertIn('"step": "p2"', content)
        self.assertIn('"conditions": [{"column": "resultado", "op": "igual", "value": "Cumple"}]', content)
        self.assertIn('"sort_column": "monto"', content)
        self.assertIn('"exclude": ["p1"]', content)
        self.assertIn('"name": "Ejecutiva"', content)

    def test_the_prompt_can_ask_for_everything_a_person_can_configure(self):
        """Lo que el editor permite a mano y lo que el modelo puede devolver son lo mismo."""
        block = result_card_prompt.RESPONSE_SCHEMA["properties"]["blocks"]["items"]["properties"]
        flat = {"filter": {"match", "conditions"}, "sort": {"sort_column", "sort_order"}}
        for fields in BLOCK_FIELDS.values():
            for field in fields:
                self.assertLessEqual(flat.get(field, {field}), set(block))
        for kind in BLOCK_FIELDS:
            self.assertIn(f"- {kind}:", result_card_prompt.SYSTEM)

    def test_translates_filters_order_and_excluded_steps(self):
        response, _ = self._suggest(self._answer(
            _flat(
                type="tabla", title="Montos", step="p2", sort_column="monto", sort_order="desc", max_rows=5,
                match="alguna", conditions=[{"column": "resultado", "op": "distinto", "value": "Cumple"}],
            ),
            _flat(type="analisis", title="Todo", exclude=["p1"], extent="completo"),
        ))
        self.assertEqual(response.status_code, 200, response.data)
        card = response.data["card"]
        self.assertEqual(card["name"], "Ejecutiva")
        self.assertEqual(card["blocks"][0]["filter"], _where("resultado", "distinto", "Cumple", match="alguna"))
        self.assertEqual(card["blocks"][0]["sort"], {"column": "monto", "order": "desc"})
        self.assertEqual(card["blocks"][1]["exclude"], ["Contexto"])

    def test_only_the_definition_travels_to_the_model(self):
        SkillExecution.objects.create(
            skill=self.skill, owner=self.superadmin, status=ExecutionStatus.COMPLETED, output="DATO-DE-LA-OPERACION"
        )
        _, call = self._suggest(self._answer(_flat(type="texto", title="X", step="p1")))
        sent = str(call.call_args.args[0])
        self.assertIn("qué hace: Contá el contexto", sent)
        self.assertNotIn("DATO-DE-LA-OPERACION", sent)

    # -- El pedido, sugerido por la IA --------------------------------------

    def _post(self, url, answer, **payload):
        with patch.object(result_card_prompt, "resolve_model", return_value="claude-x"), patch.object(
            result_card_prompt, "anthropic_structured_completion", side_effect=[answer]
        ) as call:
            return self.client.post(url, payload, format="json"), call

    def test_suggests_the_prompt_from_the_workflow(self):
        url = "/api/skills/flujo/result-card/suggest-prompt/"
        ideas = [{"name": "Ejecutiva", "prompt": " Mostrá los criterios. "}, {"name": "", "prompt": ""}]
        response, call = self._post(url, ({"ideas": ideas}, {}), card=None)
        self.assertEqual(response.data, {"ideas": [{"name": "Ejecutiva", "prompt": "Mostrá los criterios."}]})
        sent = call.call_args.args[0][1]["content"]
        self.assertIn("resultado (Resultado) · enum · valores: Cumple | No cumple", sent)
        self.assertNotIn("<ficha_actual>", sent)

        response, call = self._post(url, ({"ideas": ideas}, {}), card=_one(SEMAFORO))
        self.assertIn("<ficha_actual>", call.call_args.args[0][1]["content"])
        self.assertEqual(self._post(url, ({"ideas": []}, {}))[0].status_code, 422)
        self.assertEqual(self._post(url, RuntimeError("sin red"))[0].status_code, 502)

        self.client.force_authenticate(User.objects.create_user(email="m@a.org", password="x"))
        response, call = self._post(url, ({"ideas": ideas}, {}))
        self.assertEqual((response.status_code, call.call_count), (404, 0))

    # -- Columnas para un paso ----------------------------------------------

    def test_suggests_only_new_and_valid_columns(self):
        url = "/api/skills/suggest-columns/"
        base = {"allowed_values": [], "prompt_hint": ""}
        answer = {"columns": [
            {**base, "label": "Criterio", "type": "text"},
            {**base, "label": "País", "type": "text", "prompt_hint": "Dónde se ejecuta"},
            {**base, "label": "Pais", "type": "text"},
            {**base, "label": "Estado", "type": "enum"},
            {**base, "label": "Riesgo", "type": "enum", "allowed_values": ["Alto", "Bajo"]},
        ]}
        response, call = self._post(
            url, (answer, {}), title="Criterios", instructions="Evaluá", need="El país",
            columns=[*TABLE["columns"], {"key": "", "label": "a medio escribir"}, "x", 3],
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([c["key"] for c in response.data["columns"]], ["pais", "pais_2", "riesgo"])
        self.assertEqual(response.data["columns"][0]["prompt_hint"], "Dónde se ejecuta")
        self.assertIn("<se_quiere_mostrar>\nEl país", call.call_args.args[0][1]["content"])

        for body in ({}, {"title": 3}, {"title": "x", "columns": "x"}):
            response, call = self._post(url, (answer, {}), **body)
            self.assertEqual((response.status_code, call.call_count), (400, 0), body)
        self.client.force_authenticate(User.objects.create_user(email="m@a.org", password="x"))
        self.assertEqual(self._post(url, (answer, {}), title="x")[0].status_code, 403)

    def test_provider_failure_is_a_502(self):
        response, _ = self._suggest(RuntimeError("sin red"))
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("sin red", str(response.data))

    def test_needs_a_prompt(self):
        response, call = self._suggest(prompt="  ")
        self.assertEqual((response.status_code, call.call_count), (400, 0))


INFORME = """## Riesgos

La obra tiene un **riesgo alto de inundación**, porque el predio está sobre el valle del río.[[c:0]]

El ruido es bajo. No se informa el monto del seguro."""


class SynthesisTestCase(APITestCase):
    """La síntesis: lo que los pasos ya escribieron, digerido en las tablas de la ficha."""

    def setUp(self):
        self.superadmin = make_superadmin()
        self.skill = _workflow()
        card, errors = validate_result_card(_card(RECORRIDO, synthesis=[_digest()]), sources_of(self.skill))
        self.assertEqual(errors, [])
        self.skill.result_card = card
        self.skill.save()
        self.execution = SkillExecution.objects.create(
            skill=self.skill, owner=self.superadmin, status=ExecutionStatus.COMPLETED,
            output_structured={"steps": [
                {"title": "Contexto", "content": INFORME},
                {"title": "Criterios", "output_mode": "table", "table": {
                    "columns": ["criterio", "resultado"], "column_schema": TABLE["columns"],
                    "rows": [{"criterio": "Consulta", "resultado": "Cumple"}],
                }},
            ]},
        )
        self.url = f"/api/skills/executions/{self.execution.pk}/synthesis/"
        self.client.force_authenticate(self.superadmin)

    @staticmethod
    def _row(section="s1", quote="", **cells):
        return {"section": section, "quote": quote, "cells": [{"column": k, "value": v} for k, v in cells.items()]}

    def _digest_with(self, *rows, error=None, body=None):
        answer = error or ({"tables": [{"table": "t1", "rows": list(rows)}]}, {"total_tokens": 9})
        with patch.object(result_card_prompt, "resolve_model", return_value="claude-x"), patch.object(
            result_card_prompt, "anthropic_structured_completion", side_effect=[answer]
        ) as call:
            return self.client.post(self.url, body or {}, format="json"), call

    def _detail(self):
        return self.client.get(f"/api/skills/executions/{self.execution.pk}/").data

    def test_keeps_only_what_the_analysis_says(self):
        self.assertEqual(self._detail()["synthesis_state"], "missing")
        response, call = self._digest_with(
            self._row(quote="riesgo alto de inundación, porque el predio está", riesgo="Inundación", nivel="alto", monto="1200.50"),
            self._row(quote="La obra no tiene ningún riesgo", riesgo="Ruido", nivel="Catastrófico", monto="mucho"),
            self._row(section="s9", quote="El ruido es bajo.", riesgo="Otro", nivel="Bajo"),
            self._row(riesgo=" ", inventada="x"),
        )
        self.assertEqual(response.status_code, 200, response.data)
        table = response.data["synthesis"]["tables"][0]
        self.assertEqual([r["riesgo"] for r in table["table"]["rows"]], ["Inundación", "Ruido", "Otro"])
        first, second, _ = table["table"]["rows"]
        self.assertEqual((first["nivel"], first["monto"]), ("Alto", 1200.5))
        # Fuera de los valores admitidos no se adivina: queda vacío.
        self.assertEqual((second["nivel"], second["monto"]), ("", ""))
        self.assertEqual(table["origins"], [
            {"step": "Contexto", "quote": "riesgo alto de inundación, porque el predio está"},
            {"step": "Contexto", "quote": ""},
            None,
        ])
        sent = call.call_args.args[0][1]["content"]
        self.assertIn("valle del río.\n", sent)
        self.assertNotIn("[[c:", sent)
        self.assertIn("- Criterio: Consulta | Resultado: Cumple", sent)
        self.assertIn("nivel (Nivel) · enum · valores: Alto | Bajo | Falta información", sent)

    def test_it_is_saved_next_to_the_steps_and_ages_with_the_card(self):
        steps = self.execution.output_structured["steps"]
        self._digest_with(self._row(riesgo="Inundación", nivel="Alto"))
        self.execution.refresh_from_db()
        self.assertEqual(self.execution.output_structured["steps"], steps)
        self.assertEqual(self.execution.metadata["synthesis_usage"], {"total_tokens": 9})
        self.assertEqual(self._detail()["synthesis_state"], "ready")
        self.skill.result_card["synthesis"][0]["instructions"] = "Sólo los altos."
        self.skill.save()
        self.assertEqual(self._detail()["synthesis_state"], "stale")
        self.skill.result_card = _card(SEMAFORO)
        self.skill.save()
        self.assertEqual(self._detail()["synthesis_state"], "")
        self.assertEqual(self._digest_with()[0].status_code, 409)

    def test_the_editor_tries_a_draft_without_saving(self):
        response, _ = self._digest_with(self._row(riesgo="Inundación"), body={"synthesis": [_digest(name="Otra")]})
        self.assertEqual(response.data["synthesis"]["tables"][0]["name"], "Otra")
        self.execution.refresh_from_db()
        self.assertNotIn("synthesis", self.execution.output_structured)
        for body in ({"synthesis": []}, {"synthesis": [{"name": "x"}]}):
            response, call = self._digest_with(body=body)
            self.assertEqual((response.status_code, call.call_count), (400, 0))

    def test_failures_are_said_and_change_nothing(self):
        self.assertEqual(self._digest_with(error=RuntimeError("sin red"))[0].status_code, 502)
        self.execution.output_structured = {"steps": [{"title": "Contexto", "content": " "}]}
        self.execution.save()
        response, call = self._digest_with()
        self.assertEqual((response.status_code, call.call_count), (422, 0))
        self.execution.status = ExecutionStatus.RUNNING
        self.execution.save()
        self.assertEqual(self._digest_with()[0].status_code, 409)

    def test_who_can(self):
        member = User.objects.create_user(email="m@a.org", password="x")
        self.client.force_authenticate(member)
        self.assertIn(self._digest_with()[0].status_code, (403, 404))

    def test_a_run_ends_with_its_synthesis_and_never_fails_because_of_it(self):
        from apps.skill import services

        def run(answer):
            execution = SkillExecution.objects.create(skill=self.skill, owner=self.superadmin)

            def write(execution, _documents):
                execution.output_structured = {"steps": [{"title": "Contexto", "content": INFORME}]}
                execution.save(update_fields=["output_structured"])

            with patch.object(services, "resolve_documents") as documents, patch.object(
                services, "build_document_snapshot", return_value=[]
            ), patch.object(services, "build_run_manifest", return_value={}), patch.object(
                services, "_run_copilot", side_effect=write
            ), patch.object(result_card_prompt, "resolve_model", return_value="claude-x"), patch.object(
                result_card_prompt, "anthropic_structured_completion", side_effect=[answer]
            ):
                documents.return_value.exists.return_value = True
                services.execute_skill(execution)
            execution.refresh_from_db()
            return execution

        done = run(({"tables": [{"table": "t1", "rows": [self._row(riesgo="Inundación")]}]}, {}))
        self.assertEqual(done.status, ExecutionStatus.COMPLETED)
        self.assertEqual(done.output_structured["synthesis"]["tables"][0]["table"]["rows"][0]["riesgo"], "Inundación")
        with self.assertLogs("apps.skill.card_synthesis", "ERROR"):
            failed = run(RuntimeError("sin red"))
        self.assertEqual((failed.status, failed.error_message), (ExecutionStatus.COMPLETED, ""))
        self.assertNotIn("synthesis", failed.output_structured)
