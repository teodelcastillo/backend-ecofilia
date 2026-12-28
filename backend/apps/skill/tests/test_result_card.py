"""La ficha de un asistente: qué se guarda, quién la edita y cómo se propone."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from apps.skill import result_card_prompt
from apps.skill.models import ExecutionStatus, Skill, SkillExecution, SkillScope, SkillStep, SkillType
from apps.skill.result_card import follow_renamed_steps, sources_of, validate_result_card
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


def _card(*blocks):
    return {"version": 1, "title": "Ficha", "subtitle": "", "blocks": list(blocks)}


SEMAFORO = {
    "type": "semaforo", "title": "Criterios", "width": "completo", "step": "Criterios",
    "filter": None, "label_column": "criterio", "value_column": "resultado", "detail_column": "",
    "tones": [{"value": "Cumple", "tone": "ok"}, {"value": "No cumple", "tone": "critico"}],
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
        self.assertEqual(card["blocks"][0]["step"], "")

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
        for raw in ([], "x", 3, {"blocks": "x"}, {"blocks": [None, 3, {"type": []}]},
                    _card({**SEMAFORO, "step": {}, "tones": {"a": 1}}),
                    _card({**SEMAFORO, "tones": ["x"], "filter": [1]}),
                    _card({"type": "tabla", "step": "Criterios", "columns": [{}], "max_rows": "9"})):
            card, errors = validate_result_card(raw, sources_of(self.skill))
            self.assertIsNone(card, raw)
            self.assertTrue(errors, raw)

    # -- Guardar ------------------------------------------------------------

    def test_save_read_and_remove(self):
        response = self._put(_card(SEMAFORO, {"type": "fuentes", "title": "Fuentes", "step": ""}))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["card"]["blocks"][0], SEMAFORO)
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
        self.assertEqual(self.client.post(f"{self.url}suggest/", {"prompt": "x"}, format="json").status_code, 403)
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
        self.assertEqual(self.skill.result_card["blocks"][0]["step"], "Evaluación")

    def test_moving_or_removing_steps_is_not_a_rename(self):
        card = _card(SEMAFORO)
        before = [(1, "Contexto"), (2, "Criterios")]
        self.assertEqual(follow_renamed_steps(card, before, [(1, "Criterios"), (2, "Contexto")]), card)
        self.assertEqual(follow_renamed_steps(card, before, [(1, "Contexto")]), card)

    def test_the_copy_keeps_the_card(self):
        self._put(_card(SEMAFORO))
        slug = self.client.post("/api/skills/flujo/duplicate/", {}, format="json").data["slug"]
        self.assertEqual(Skill.objects.get(slug=slug).result_card["blocks"], [SEMAFORO])

    # -- En la corrida ------------------------------------------------------

    def test_the_execution_brings_the_current_card_but_not_in_listings(self):
        execution = SkillExecution.objects.create(
            skill=self.skill, owner=self.superadmin, status=ExecutionStatus.COMPLETED
        )
        self._put(_card(SEMAFORO))
        detail = self.client.get(f"/api/skills/executions/{execution.pk}/").data
        self.assertEqual(detail["result_card"]["blocks"], [SEMAFORO])
        self.assertEqual(detail["skill_organization_slug"], "inst-a")
        listed = self.client.get("/api/skills/executions/?view=summary").data
        rows = listed["results"] if isinstance(listed, dict) else listed
        self.assertEqual(len(rows), 1)
        self.assertNotIn("result_card", rows[0])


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

    def _suggest(self, *answers, **payload):
        with patch.object(result_card_prompt, "resolve_model", return_value="claude-x"), patch.object(
            result_card_prompt, "anthropic_structured_completion", side_effect=answers
        ) as call:
            response = self.client.post(
                "/api/skills/flujo/result-card/suggest/", {"prompt": "Mostrá los criterios", **payload}, format="json"
            )
        return response, call

    def _answer(self, *blocks, missing=()):
        return ({"title": "Ficha", "subtitle": "", "blocks": list(blocks), "missing": list(missing)}, {})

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
        current = _card({**SEMAFORO, "filter": {"column": "resultado", "value": "Cumple"}})
        good = _flat(type="texto", title="X", step="p1")
        _, call = self._suggest(self._answer(good), card=current)
        content = call.call_args.args[0][1]["content"]
        self.assertIn("<ficha_actual>", content)
        self.assertIn('"step": "p2"', content)
        self.assertIn('"filter_column": "resultado"', content)

    def test_provider_failure_is_a_502(self):
        response, _ = self._suggest(RuntimeError("sin red"))
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("sin red", str(response.data))

    def test_needs_a_prompt(self):
        response, call = self._suggest(prompt="  ")
        self.assertEqual((response.status_code, call.call_count), (400, 0))
