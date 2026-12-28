from __future__ import annotations

import json
import logging

from django.db import connection, transaction
from django.db.models import IntegerField, JSONField, Prefetch, Q
from django.db.models.expressions import RawSQL
from django.db.models.fields.json import KT
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.skill.access import (
    RUN_FORBIDDEN_MESSAGE,
    user_can_run_assistants,
    user_can_run_skill,
    executions_queryset_for_user,
    user_can_edit_execution_report,
    user_can_mutate_execution,
    user_can_view_execution,
)

from apps.skill.api.serializers import (
    ApproveStepSerializer,
    ExecutionSectionEditSerializer,
    ExecutionSectionEditVersionSerializer,
    RerunExecutionSerializer,
    RunSkillSerializer,
    SaveExecutionEditSerializer,
    SaveSectionDraftSerializer,
    SkillDefinitionVersionSerializer,
    HEAVY_EXECUTION_FIELDS,
    SkillExecutionSerializer,
    SkillExecutionStepSerializer,
    SkillExecutionSummarySerializer,
    SkillExecutionVersionSerializer,
    SCOPE_FORBIDDEN_MESSAGE,
    SkillScopeSerializer,
    SkillSerializer,
    SkillWriteSerializer,
)
from apps.skill.models import (
    ExecutionStatus,
    Skill,
    SkillScope,
    SkillExecution,
    SkillExecutionVersion,
    SkillStep,
    SkillType,
)
from apps.skill import parameters as parameters_module
from apps.skill.comparison import compare_executions
from apps.skill.report_edits import (
    discard_section_draft,
    promote_execution,
    publish_section_edits,
    restore_section_version,
    save_section_draft,
    step_ids_of,
)
from apps.skill.context_preview import build_preview
from apps.skill.services import (
    approve_step,
    regenerate_step,
    rerun_execution,
    rerun_from_step,
    resume_execution,
)
from apps.skill.dispatch import dispatch_execution
from apps.skill.duplicate import duplicate_skill
from apps.skill.card_synthesis import NothingToDigest, build_synthesis, definition_of, save_synthesis
from apps.skill.result_card import count_blocks, sources_of, upgrade_card, validate_result_card, validate_synthesis
from apps.skill.result_card_prompt import (
    MAX_PROMPT,
    CardSuggestionError,
    suggest_card,
    suggest_columns,
    suggest_prompts,
)
from apps.skill.launch import create_execution, resolve_effective_output
from apps.skill.tasks import run_skill_task
from apps.skill.visibility import user_can_see_skill, visible_skills
from apps.user import audit



logger = logging.getLogger(__name__)


def _from_the_model(build, label: str) -> Response:
    """Lo que arma el modelo para una ficha, o su error dicho en castellano."""
    try:
        return Response(build())
    except (CardSuggestionError, NothingToDigest) as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
    except Exception:  # noqa: BLE001 — red, límite o corte del proveedor
        logger.exception("No se pudo armar %s", label)
        return Response(
            {"detail": "La IA no respondió. Probá de nuevo en un momento."},
            status=status.HTTP_502_BAD_GATEWAY,
        )


def _drafted_synthesis(payload, sources: list[dict]) -> list[dict]:
    """La síntesis que se está editando, validada. Sin guardar, puede estar a medio escribir."""
    synthesis, errors = validate_synthesis(payload.get("synthesis"), sources)
    if errors:
        raise ValidationError({"synthesis": errors})
    return synthesis


def _scope_of(skill) -> dict:
    return {
        "scope": skill.scope,
        "organization_slug": skill.organization.slug if skill.organization_id else None,
    }


def _ensure_can_run(user, skill) -> None:
    """Corta con 403 si el usuario no puede ejecutar este asistente.

    Primero, que lo vea: la corrida puede estar en una operación compartida con
    él y el asistente ser de otra institución o de plataforma. Correrlo,
    reanudarlo o rehacerlo es usarlo, y un asistente que no ve no lo usa.
    """
    if not user_can_see_skill(user, skill):
        raise PermissionDenied("No tenés acceso a este asistente.")
    if not user_can_run_skill(user, skill):
        raise PermissionDenied(RUN_FORBIDDEN_MESSAGE)


def _accepted_or_unavailable(execution: SkillExecution) -> Response:
    """202 con la corrida encolada, o 503 si el encolado falló (queda FAILED)."""
    if dispatch_execution(execution.id):
        return Response(SkillExecutionSerializer(execution).data, status=status.HTTP_202_ACCEPTED)
    execution.refresh_from_db()
    return Response(
        SkillExecutionSerializer(execution).data,
        status=status.HTTP_503_SERVICE_UNAVAILABLE,
    )

class SkillViewSet(viewsets.ModelViewSet):
    """
    CRUD for Skills + the run action.

    Qué asistentes ve cada uno lo decide ``Skill.scope`` (ver
    ``apps.skill.visibility``): lo que no ve responde 404, también al correrlo.
    """
    permission_classes = [IsAuthenticated]
    serializer_class = SkillSerializer
    lookup_field = "slug"

    def get_queryset(self):
        user = self.request.user
        qs = visible_skills(
            user,
            Skill.objects
            .prefetch_related(
                Prefetch("steps", queryset=SkillStep.objects.order_by("position")),
                "enabled_for_organizations",
                "default_for_organizations",
            )
            .select_related("owner", "organization"),
        )
        skill_type = self.request.query_params.get("skill_type")
        if skill_type:
            qs = qs.filter(skill_type=skill_type)
        # Filtros de la consola (fase 2): se aplican sobre lo que cada uno ve.
        if scope := self.request.query_params.get("scope"):
            qs = qs.filter(scope=scope)
        if org_slug := self.request.query_params.get("organization"):
            qs = qs.filter(scope=SkillScope.ORGANIZATION, organization__slug=org_slug)
        context = self.request.query_params.get("context")
        if context:
            # Match skills whose allowed_contexts includes this context OR "any"
            qs = qs.filter(
                Q(allowed_contexts__contains=[context]) |
                Q(allowed_contexts__contains=["any"])
            )
        context_slug = self.request.query_params.get("context_slug")
        if context == "repository" and context_slug:
            from apps.repository.models import Repository
            try:
                repository = Repository.objects.for_user(user).get(slug=context_slug)
            except Repository.DoesNotExist:
                return qs.none()
            qs = qs.filter(enabled_repositories=repository).distinct()
        elif context == "project" and context_slug:
            from apps.project.models import Project
            try:
                project = Project.objects.for_user(user).get(slug=context_slug)
            except Project.DoesNotExist:
                return qs.none()
            qs = qs.filter(enabled_projects=project).distinct()
        return qs

    def _is_scope_only_update(self) -> bool:
        """Un PATCH que sólo cambia el alcance (``scope`` / ``organization_slug``).

        Va por su propio serializer: el de escritura revalida la definición
        entera y, para un workflow, le prende el modo comparativo de paso.
        Cambiar quién ve un asistente no puede cambiar cómo corre.
        """
        if self.action != "partial_update":
            return False
        keys = set(getattr(self.request, "data", {}) or {})
        return bool(keys) and keys <= set(SkillScopeSerializer.Meta.fields)

    def get_serializer_class(self):
        if self._is_scope_only_update():
            return SkillScopeSerializer
        if self.action in {"create", "update", "partial_update"}:
            return SkillWriteSerializer
        return SkillSerializer

    def perform_create(self, serializer):
        if getattr(self.request.user, "is_restricted", False):
            raise PermissionDenied(
                "Your organization cannot create skills; contact Ecofilia."
            )
        # Lo que crea un usuario es suyo. Sólo el superadmin elige otro alcance
        # (``scope`` / ``organization_slug`` en el pedido; ver el serializer).
        extra = {}
        if "scope" not in serializer.validated_data:
            extra["scope"] = SkillScope.USER
        with transaction.atomic():
            skill = serializer.save(owner=self.request.user, is_template=False, **extra)
            if skill.scope != SkillScope.USER:
                audit.record(
                    "skill.scope.changed",
                    request=self.request,
                    organization=skill.organization,
                    target=skill,
                    data={"before": None, "after": _scope_of(skill)},
                )

    def perform_update(self, serializer):
        skill = self.get_object()
        if isinstance(serializer, SkillScopeSerializer):
            # El alcance lo decide sólo el superadmin; el serializer lo vuelve
            # a verificar, pero acá corta antes de tocar nada.
            from apps.user.access import is_ecofilia_admin

            if not is_ecofilia_admin(self.request.user):
                raise PermissionDenied(SCOPE_FORBIDDEN_MESSAGE)
        elif not skill.can_edit(self.request.user):
            raise PermissionDenied("You cannot edit this skill.")
        before = _scope_of(skill)
        with transaction.atomic():
            skill = serializer.save()
            if _scope_of(skill) != before:
                audit.record(
                    "skill.scope.changed",
                    request=self.request,
                    organization=skill.organization,
                    target=skill,
                    data={"before": before, "after": _scope_of(skill)},
                )

    def perform_destroy(self, instance):
        if not instance.can_edit(self.request.user):
            raise PermissionDenied("You cannot delete this skill.")
        instance.delete()

    @action(detail=True, methods=["post"], url_path="duplicate")
    def duplicate(self, request, slug=None):
        """
        Duplica un asistente (skill, copilot o workflow) con sus pasos y parámetros.

        POST /api/skills/{slug}/duplicate/   body opcional: {"name": "..."}

        El superadmin la deja en el mismo alcance que el original; los demás se
        llevan una copia propia. Ver ``apps.skill.duplicate``.
        """
        source = self.get_object()  # lo que no ve, 404
        name = request.data.get("name") if hasattr(request.data, "get") else None
        if name is not None and not isinstance(name, str):
            raise ValidationError({"name": "Tiene que ser texto."})
        with transaction.atomic():
            copy = duplicate_skill(source, request.user, name)
            if copy.scope != SkillScope.USER:
                audit.record(
                    "skill.duplicated",
                    request=request,
                    organization=copy.organization,
                    target=copy,
                    data={"from": source.slug, "scope": _scope_of(copy)},
                )
        copy = self.get_queryset().get(pk=copy.pk)
        return Response(SkillSerializer(copy, context=self.get_serializer_context()).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["get", "put"], url_path="result-card")
    def result_card(self, request, slug=None):
        """
        Las fichas del asistente: su resultado visual, aparte del informe.

        GET /api/skills/{slug}/result-card/   {card, sources, can_edit, can_suggest}
        PUT /api/skills/{slug}/result-card/   {"card": {version, cards: [...]} | null}

        Tiene endpoint propio y no va en el PATCH del asistente: ese guardado
        revalida la definición y recrea los pasos, y cambiar cómo se muestra un
        resultado no puede cambiar cómo se produce.
        """
        skill = self.get_object()
        sources = sources_of(skill)
        if request.method == "PUT":
            if not skill.can_edit(request.user):
                raise PermissionDenied("No podés editar la ficha de este asistente.")
            if not hasattr(request.data, "get") or "card" not in request.data:
                raise ValidationError({"card": ["Falta la ficha (o null para quitarla)."]})
            card, errors = validate_result_card(request.data["card"], sources)
            if errors:
                raise ValidationError({"card": errors})
            with transaction.atomic():
                before = skill.result_card
                skill.result_card = card
                skill.save(update_fields=["result_card", "updated_at"])
                if skill.scope != SkillScope.USER and before != card:
                    audit.record(
                        "skill.result_card.changed",
                        request=request,
                        organization=skill.organization,
                        target=skill,
                        data={
                            "blocks_before": count_blocks(before),
                            "blocks_after": count_blocks(card),
                        },
                    )
        return Response({
            "card": upgrade_card(skill.result_card),
            "sources": sources,
            "can_edit": skill.can_edit(request.user),
            "can_suggest": skill.can_edit(request.user) and user_can_run_assistants(request.user),
        })

    def _skill_to_design(self) -> Skill:
        """El asistente, si quien pide puede diseñarle la ficha con la IA.

        Llama al modelo, así que además de editarlo hay que poder ejecutar
        asistentes.
        """
        skill = self.get_object()
        if not skill.can_edit(self.request.user) or not user_can_run_assistants(self.request.user):
            raise PermissionDenied("Sólo un administrador de Ecofilia diseña la ficha con un pedido.")
        return skill

    @action(detail=True, methods=["post"], url_path="result-card/suggest", url_name="result-card-suggest")
    def suggest_result_card(self, request, slug=None):
        """
        Una propuesta de ficha a partir de un pedido. No guarda nada.

        POST /api/skills/{slug}/result-card/suggest/   {"prompt": "...", "card": {...} | null, "synthesis": [...]}
        → {card, synthesis, missing}

        ``card`` es una sola ficha: la que se está editando. ``synthesis`` vuelve
        entera: la que había, más lo que la propuesta le sume.
        """
        skill = self._skill_to_design()
        payload = request.data if hasattr(request.data, "get") else {}
        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValidationError({"prompt": "Escribí qué querés ver en la ficha."})
        if len(prompt) > MAX_PROMPT:
            raise ValidationError({"prompt": f"Hasta {MAX_PROMPT} caracteres."})
        current = payload.get("card")
        sources = sources_of(skill)
        drafted = _drafted_synthesis(payload, sources)

        def build():
            card, synthesis, missing = suggest_card(
                skill, sources, prompt.strip(), current if isinstance(current, dict) else None, drafted
            )
            return {"card": card, "synthesis": synthesis, "missing": missing}

        return _from_the_model(build, f"la ficha de {skill.slug}")

    @action(
        detail=True, methods=["post"], url_path="result-card/suggest-prompt", url_name="result-card-suggest-prompt"
    )
    def suggest_result_card_prompt(self, request, slug=None):
        """
        Pedidos de ficha escritos por la IA a partir del propio workflow.

        POST /api/skills/{slug}/result-card/suggest-prompt/   {"card": {...} | null}
        → {ideas: [{name, prompt}]}

        No diseña ni guarda: deja un pedido listo para que alguien lo ajuste.
        """
        skill = self._skill_to_design()
        payload = request.data if hasattr(request.data, "get") else {}
        current = payload.get("card")
        sources = sources_of(skill)
        drafted = _drafted_synthesis(payload, sources)
        return _from_the_model(
            lambda: {
                "ideas": suggest_prompts(skill, sources, current if isinstance(current, dict) else None, drafted)
            },
            f"un pedido de ficha para {skill.slug}",
        )

    @action(detail=False, methods=["post"], url_path="suggest-columns", url_name="suggest-columns")
    def suggest_step_columns(self, request):
        """
        Columnas para un paso que devuelve una tabla, pensadas para su ficha.

        POST /api/skills/suggest-columns/
        {"name", "title", "instructions", "columns": [...], "need"} → {columns}

        Recibe el paso como está en el editor, sin guardar: sirve también para
        un workflow que todavía no existe. Devuelve sólo columnas nuevas.
        """
        if not user_can_run_assistants(request.user):
            raise PermissionDenied("Sólo un administrador de Ecofilia pide sugerencias.")
        payload = request.data if hasattr(request.data, "get") else {}
        texts = {}
        for key in ("name", "title", "instructions", "need"):
            value = payload.get(key) or ""
            if not isinstance(value, str) or len(value) > 20_000:
                raise ValidationError({key: "Tiene que ser un texto de hasta 20.000 caracteres."})
            texts[key] = value.strip()
        columns = payload.get("columns") or []
        if not isinstance(columns, list):
            raise ValidationError({"columns": "Tiene que ser una lista."})
        if not (texts["title"] or texts["instructions"] or texts["need"]):
            raise ValidationError({"instructions": "Contá qué hace el paso o qué querés poder mostrar."})
        return _from_the_model(
            lambda: {"columns": suggest_columns(columns=columns, **texts)}, "las columnas de un paso"
        )

    @action(detail=False, methods=["get"], url_path="organizations")
    def organizations(self, request):
        """
        Las organizaciones a las que se puede asignar un asistente, para el editor.

        GET /api/skills/organizations/

        Sólo superadmins. Trae cuántas operaciones tiene cada una, que es lo
        que se toca al habilitar un asistente en las existentes.
        """
        from apps.user.access import is_ecofilia_admin

        if not is_ecofilia_admin(request.user):
            raise PermissionDenied("Sólo un superadmin asigna asistentes a organizaciones.")
        from apps.project.services.organization_operations import organization_operations
        from apps.user.models import Organization

        return Response(
            [
                {
                    "slug": org.slug,
                    "name": org.name,
                    "restricted": org.restricted,
                    "operations_count": organization_operations([org]).count(),
                }
                for org in Organization.objects.order_by("name")
            ]
        )

    @action(detail=True, methods=["post"], url_path="run")
    def run(self, request, slug=None):
        """
        Execute a skill against a context.
        QUICK skills run synchronously and return the full output immediately.
        COPILOT skills are dispatched asynchronously and return the execution ID.
        """
        skill = self.get_object()
        _ensure_can_run(request.user, skill)

        serializer = RunSkillSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        # Validate the requested context type is allowed by this skill
        context_type = data["context_type"]
        if "any" not in skill.allowed_contexts and context_type not in skill.allowed_contexts:
            return Response(
                {"detail": f"This skill does not support '{context_type}' context. "
                           f"Allowed: {skill.allowed_contexts}"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not self._skill_enabled_for_context(skill, context_type, data):
            context_label = {"repository": "repository", "project": "project"}.get(context_type, "context")
            return Response(
                {"detail": f"This skill is not enabled for this {context_label}. Add it via the Skills panel settings."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            effective_output_mode, effective_table_schema = resolve_effective_output(
                skill=skill,
                run_output_mode=data.get("output_mode"),
                run_table_schema=data.get("table_schema") or {},
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        # Parámetros declarados: se aplican defaults y se verifica el tipo antes
        # de lanzar. Un obligatorio que falta o un valor fuera del vocabulario se
        # arregla acá, con alguien esperando la respuesta; si pasa, el prompt sale
        # con un `{{token}}` literal adentro y la corrida termina "bien".
        input_values, issues = parameters_module.resolve_input_values(
            skill.parameters.all(), data.get("input_values")
        )
        blocking = parameters_module.blocking_issues(issues)
        if blocking:
            return Response(
                {
                    "detail": "Los parámetros de la corrida no son válidos.",
                    "parameter_issues": blocking,
                    "messages": [parameters_module.describe_issue(i) for i in blocking],
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Per-run document filter — narrows the context's documents to the
        # explicit selection the user is acting on. Stored in metadata so
        # resolve_documents() can pick it up at execution time.
        requested_doc_slugs = [s for s in (data.get("document_slugs") or []) if s]

        preflight = None
        if data.get("project") is not None:
            from apps.skill.preflight import check_operation_run

            preflight = check_operation_run(skill, data["project"], requested_doc_slugs)
            if preflight.blocking:
                return Response(
                    {"detail": " ".join(preflight.blocking), "preflight": preflight.blocking},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        execution = create_execution(
            skill=skill,
            owner=request.user,
            repository=data.get("repository"),
            project=data.get("project"),
            document=data.get("document"),
            extra_instructions=data.get("extra_instructions", ""),
            input_values=input_values,
            output_mode=effective_output_mode,
            table_schema=effective_table_schema,
            document_slugs=requested_doc_slugs,
            step_document_overrides=data.get("step_document_overrides") or {},
            review_each_step=bool(data.get("review_each_step")),
            preflight_warnings=preflight.warnings if preflight and preflight.warnings else None,
            input_value_warnings=issues or None,
        )

        if skill.skill_type == SkillType.QUICK:
            # Run synchronously — result is ready when this returns
            run_skill_task(execution.id)
            execution.refresh_from_db()
            return Response(
                SkillExecutionSerializer(execution).data,
                status=status.HTTP_200_OK,
            )
        else:
            # Dispatch async for multi-step copilot
            return _accepted_or_unavailable(execution)

    @action(detail=True, methods=["get"], url_path="context-preview")
    def context_preview(self, request, slug=None):
        """
        Qué recibiría cada paso de este workflow sobre una operación concreta.

        GET /api/skills/{slug}/context-preview/?project={slug}&fragments=1

        Responde sin llamar al modelo y sin escribir nada: es la pregunta que el
        autor del workflow se hace mientras lo escribe —¿este paso va a ver el
        documento entero o en fragmentos?— y que hasta ahora sólo se podía
        responder corriendo el workflow o entrando a ECS.

        ``fragments=1`` mide además la parte variable buscando dentro de los
        documentos degradados. Cuesta una búsqueda por paso, así que viene
        apagado; sin él, ``variable_tokens`` viaja como ``null`` y no como cero.
        """
        skill = self.get_object()
        project_slug = request.query_params.get("project")
        if not project_slug:
            return Response(
                {"detail": "Falta el parámetro 'project' con el slug de la operación."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from apps.project.models import Project

        try:
            project = Project.objects.for_user(request.user).get(slug=project_slug)
        except Project.DoesNotExist:
            return Response(
                {"detail": "No se encontró la operación."},
                status=status.HTTP_404_NOT_FOUND,
            )

        measure = request.query_params.get("fragments", "").strip().lower() in (
            "1", "true", "yes", "on",
        )
        try:
            preview = build_preview(skill, project, measure_fragments=measure)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(preview.as_dict())

    @action(detail=True, methods=["get"], url_path="definition-versions")
    def definition_versions(self, request, slug=None):
        """
        Las definiciones con las que este workflow corrió alguna vez.

        GET /api/skills/{slug}/definition-versions/

        Sirve para dos cosas que hoy no se pueden hacer: leer con qué
        instrucciones se produjo un informe viejo, y ver qué se editó desde
        entonces.
        """
        skill = self.get_object()
        versions = skill.definition_versions.select_related(
            "informed_by_organization"
        ).order_by("-version_number")
        return Response(SkillDefinitionVersionSerializer(versions, many=True).data)

    @action(
        detail=True,
        methods=["patch"],
        url_path=r"definition-versions/(?P<version_number>\d+)",
        url_name="definition-version-detail",
    )
    def definition_version_detail(self, request, slug=None, version_number=None):
        """
        Fija con los datos de qué institución se mejoró una versión (superadmin).

        PATCH /api/skills/{slug}/definition-versions/{version_number}/
        Body: { "informed_by_organization_slug": "caf" | null }

        En un asistente de alcance institución tiene que ser la suya: cada
        institución mejora sus asistentes sólo con sus propios datos. Si no, 400.
        """
        from django.core.exceptions import ValidationError as DjangoValidationError
        from apps.user.access import is_ecofilia_admin
        from apps.user.models import Organization

        if not is_ecofilia_admin(request.user):
            raise PermissionDenied("Sólo un superadmin edita las versiones de un asistente.")
        from apps.user.access import ensure_privileged_mfa

        ensure_privileged_mfa(request.user)
        skill = self.get_object()
        version = skill.definition_versions.filter(version_number=int(version_number)).first()
        if version is None:
            return Response({"detail": "No existe esa versión."}, status=status.HTTP_404_NOT_FOUND)
        if "informed_by_organization_slug" not in request.data:
            return Response(
                {"detail": "Falta 'informed_by_organization_slug'."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        org_slug = request.data.get("informed_by_organization_slug")
        organization = None
        if org_slug:
            organization = Organization.objects.filter(slug=org_slug).first()
            if organization is None:
                return Response(
                    {"informed_by_organization_slug": f"No existe la institución «{org_slug}»."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        previous = version.informed_by_organization.slug if version.informed_by_organization_id else None
        version.informed_by_organization = organization
        try:
            with transaction.atomic():
                version.save(update_fields=["informed_by_organization"])
                audit.record(
                    "skill.version.informed_by",
                    request=request,
                    organization=organization,
                    target=skill,
                    data={
                        "version": version.version_number,
                        "before": previous,
                        "after": organization.slug if organization else None,
                    },
                )
        except DjangoValidationError as exc:
            return Response(
                {"informed_by_organization_slug": exc.message_dict.get("informed_by_organization", exc.messages)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(SkillDefinitionVersionSerializer(version).data)

    def _skill_enabled_for_context(self, skill: Skill, context_type: str, data: dict) -> bool:
        if context_type == "document":
            return True
        if context_type == "repository":
            repository = data.get("repository")
            return bool(repository and repository.enabled_skills.filter(pk=skill.pk).exists())
        if context_type == "project":
            project = data.get("project")
            return bool(project and project.enabled_skills.filter(pk=skill.pk).exists())
        return False


def _summary_annotations() -> dict:
    """Lo que el resumen de una corrida necesita de su JSON, calculado en Postgres.

    Contar secciones y citas en Python exige cargar `output_structured` entero
    —cientos de KB por corrida—, que es exactamente lo que el resumen evita.
    """
    column = (
        f"{connection.ops.quote_name(SkillExecution._meta.db_table)}."
        f"{connection.ops.quote_name('output_structured')}"
    )

    def count(path: str) -> RawSQL:
        return RawSQL(
            f"COALESCE(jsonb_array_length(jsonb_path_query_array({column}, '{path}')), 0)",
            (),
            output_field=IntegerField(),
        )

    return {
        # Las secciones del informe: los pasos internos ("S.", la síntesis por
        # criterio) son un dato para comparar, no una sección que se edite.
        "sections_count": count('$.steps[*] ? (!(@.title starts with "S."))'),
        "citations_count": count("$.steps[*].citations[*]"),
        "citations_verified_count": count(
            "$.steps[*].citations[*] ? (@.verified == true)"
        ),
        "rerun_of_raw": KT("metadata__rerun_of"),
    }


def _requested_steps_annotation(prefix: str) -> RawSQL:
    """Sólo los pasos cuyo título empieza con ``prefix``, filtrados en Postgres.

    El prefijo viaja como variable de jsonpath y no dentro del texto de la
    consulta: viene del query string.
    """
    column = (
        f"{connection.ops.quote_name(SkillExecution._meta.db_table)}."
        f"{connection.ops.quote_name('output_structured')}"
    )
    return RawSQL(
        f"jsonb_path_query_array({column}, "
        "'$.steps[*] ? (@.title starts with $prefix)', %s::jsonb)",
        (json.dumps({"prefix": prefix}),),
        output_field=JSONField(),
    )


class SkillExecutionViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """
    Read-only view of skill executions for the current user and shared contexts.
    Supports filtering by skill, status, repository, project.

    ``?view=summary`` en el listado devuelve cada corrida sin su informe (ver
    ``SkillExecutionSummarySerializer``). ``?view=step&step=S.2`` agrega al
    resumen las secciones cuyo título empieza así, sin traer el resto.
    """
    permission_classes = [IsAuthenticated]
    serializer_class = SkillExecutionSerializer

    def _list_view(self) -> str | None:
        return self.request.query_params.get("view") if self.action == "list" else None

    def _is_summary(self) -> bool:
        return self._list_view() in ("summary", "step")

    def get_serializer_class(self):
        if self._list_view() == "step":
            return SkillExecutionStepSerializer
        if self._is_summary():
            return SkillExecutionSummarySerializer
        return super().get_serializer_class()

    def get_queryset(self):
        user = self.request.user
        qs = (
            executions_queryset_for_user(user)
            .select_related(
                "skill", "repository", "project", "document", "definition_version"
            )
            # El serializer cuenta secciones publicadas y pendientes: sin esto
            # el listado del portal hace dos consultas por corrida.
            .prefetch_related("section_edits")
        )
        if skill_slug := self.request.query_params.get("skill"):
            qs = qs.filter(skill__slug=skill_slug)
        if repo_slug := self.request.query_params.get("repository"):
            qs = qs.filter(repository__slug=repo_slug)
        if project_slug := self.request.query_params.get("project"):
            qs = qs.filter(project__slug=project_slug)
        if status_filter := self.request.query_params.get("status"):
            qs = qs.filter(status=status_filter)
        if self._is_summary():
            qs = qs.defer(*HEAVY_EXECUTION_FIELDS).annotate(**_summary_annotations())
        if self._list_view() == "step":
            step = (self.request.query_params.get("step") or "").strip()
            if not step:
                raise ValidationError({"step": "Indicá con qué título empieza la sección."})
            qs = qs.annotate(requested_steps=_requested_steps_annotation(step))
        return qs

    def get_object(self):
        execution = super().get_object()
        if not user_can_view_execution(self.request.user, execution):
            raise PermissionDenied("No tienes permisos para ver esta ejecución.")
        return execution

    def perform_destroy(self, instance):
        if not user_can_mutate_execution(self.request.user, instance):
            raise PermissionDenied("No tienes permisos para eliminar esta ejecución.")
        instance.delete()

    @action(detail=True, methods=["post"], url_path="approve")
    def approve(self, request, pk=None):
        """
        Approve the current awaiting step and continue the run.

        Optionally accepts ``override_content`` to replace the step's text
        output before resuming — letting the consultant edit the draft.

        POST /api/skills/executions/{id}/approve/
        Body: { "override_content": "..." }   (optional)
        """
        execution = self.get_object()
        _ensure_can_run(request.user, execution.skill)
        if not user_can_mutate_execution(request.user, execution):
            raise PermissionDenied("No tienes permisos para modificar esta ejecución.")
        serializer = ApproveStepSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            execution = approve_step(
                execution,
                override_content=serializer.validated_data.get("override_content"),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return _accepted_or_unavailable(execution)

    @action(detail=True, methods=["post"], url_path="regenerate-step")
    def regenerate_step_action(self, request, pk=None):
        """
        Discard the last completed step and re-run it from scratch.

        POST /api/skills/executions/{id}/regenerate-step/
        """
        execution = self.get_object()
        _ensure_can_run(request.user, execution.skill)
        if not user_can_mutate_execution(request.user, execution):
            raise PermissionDenied("No tienes permisos para modificar esta ejecución.")
        try:
            execution = regenerate_step(execution)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return _accepted_or_unavailable(execution)

    @action(detail=True, methods=["post"], url_path="rerun-from-step")
    def rerun_from_step_action(self, request, pk=None):
        """
        Rehacer una corrida terminada desde un paso, en la misma ejecución.

        POST /api/skills/executions/{id}/rerun-from-step/
        Body: { "step_title": "S.1. Síntesis por criterio" }
        """
        execution = self.get_object()
        _ensure_can_run(request.user, execution.skill)
        if not user_can_mutate_execution(request.user, execution):
            raise PermissionDenied("No tienes permisos para modificar esta ejecución.")
        step_title = str(request.data.get("step_title") or "").strip()
        if not step_title:
            return Response({"detail": "Falta el paso."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            execution = rerun_from_step(execution, step_title)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        return _accepted_or_unavailable(execution)

    @action(detail=True, methods=["post"], url_path="synthesis")
    def synthesis(self, request, pk=None):
        """
        Digerir una corrida terminada en las tablas que pide su ficha.

        POST /api/skills/executions/{id}/synthesis/
        Body: {}                      → la arma con la ficha guardada y la guarda en la corrida
        Body: {"synthesis": [...]}    → la arma con ese borrador, para verlo en el editor; no guarda
        → {synthesis}

        Lee sólo lo que la corrida ya escribió: no repite el análisis ni cambia
        el informe.
        """
        execution = self.get_object()
        skill = execution.skill
        _ensure_can_run(request.user, skill)
        if execution.status != ExecutionStatus.COMPLETED:
            return Response({"detail": "El análisis todavía no terminó."}, status=status.HTTP_409_CONFLICT)
        payload = request.data if hasattr(request.data, "get") else {}
        label = f"la síntesis de la corrida {execution.pk}"
        if "synthesis" in payload:
            if not skill.can_edit(request.user):
                raise PermissionDenied("No podés editar la ficha de este asistente.")
            drafted = _drafted_synthesis(payload, sources_of(skill))
            if not drafted:
                raise ValidationError({"synthesis": ["Falta definir al menos una tabla."]})
            return _from_the_model(lambda: {"synthesis": build_synthesis(execution, drafted)[0]}, label)
        if not user_can_mutate_execution(request.user, execution):
            raise PermissionDenied("No tienes permisos para modificar esta ejecución.")
        if not definition_of(skill):
            return Response({"detail": "La ficha de este asistente no usa una síntesis."}, status=status.HTTP_409_CONFLICT)
        return _from_the_model(lambda: {"synthesis": save_synthesis(execution)}, label)

    # ------------------------------------------------------------------
    # Repetir y comparar
    # ------------------------------------------------------------------

    @action(detail=True, methods=["post"], url_path="rerun")
    def rerun(self, request, pk=None):
        """
        Volver a correr con el mismo input, en una ejecución nueva.

        POST /api/skills/executions/{id}/rerun/
        Body: { "review_each_step": false }   (opcional)

        No toca la corrida original: la repetición es otra ejecución, y las dos
        quedan disponibles para comparar. Corre la definición de hoy, no la de la
        corrida original — si alguien la editó, la comparación lo dice en vez de
        que la repetición finja ser idéntica.
        """
        execution = self.get_object()
        _ensure_can_run(request.user, execution.skill)
        # Repetir cuesta una corrida entera de modelo: se pide el mismo permiso
        # que para modificarla, no el de sólo verla.
        if not user_can_mutate_execution(request.user, execution):
            raise PermissionDenied("No tienes permisos para repetir esta ejecución.")
        serializer = RerunExecutionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        new_execution = rerun_execution(
            execution,
            owner=request.user,
            review_each_step=serializer.validated_data.get("review_each_step"),
        )

        if new_execution.skill.skill_type == SkillType.QUICK:
            run_skill_task(new_execution.id)
            new_execution.refresh_from_db()
            return Response(
                SkillExecutionSerializer(new_execution).data, status=status.HTTP_200_OK
            )
        return _accepted_or_unavailable(new_execution)

    @action(detail=True, methods=["post"], url_path="resume")
    def resume(self, request, pk=None):
        """
        Continuar esta misma ejecución desde donde quedó.

        POST /api/skills/executions/{id}/resume/

        Sólo para `failed` o `stalled` — nunca `running`: si la ejecución
        sigue viva de verdad, reanudarla igual haría que dos procesos escriban
        el mismo `output_structured` a la vez. `stalled` es el caso que motivó
        esto: un worker que murió sin avisar y el reaper detectó (ver
        `apps.skill.reliability`), donde antes la única salida era un shell de
        producción.
        """
        execution = self.get_object()
        _ensure_can_run(request.user, execution.skill)
        if not user_can_mutate_execution(request.user, execution):
            raise PermissionDenied("No tienes permisos para reanudar esta ejecución.")

        try:
            execution = resume_execution(execution)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        if execution.skill.skill_type == SkillType.QUICK:
            run_skill_task(execution.id)
            execution.refresh_from_db()
            return Response(
                SkillExecutionSerializer(execution).data, status=status.HTTP_200_OK
            )
        return _accepted_or_unavailable(execution)

    @action(detail=True, methods=["get"], url_path="compare")
    def compare(self, request, pk=None):
        """
        Comparar esta corrida con otra.

        GET /api/skills/executions/{id}/compare/?against={other_id}

        Responde primero si las dos son **comparables** —mismo input en todos sus
        ejes— y sólo después en qué difiere la salida. Dos corridas que no son
        comparables pueden diferir por diez razones legítimas; tratar eso como
        falta de determinismo es el error que esta vista existe para evitar.
        """
        execution = self.get_object()
        against = request.query_params.get("against")
        if not against:
            return Response(
                {"detail": "Falta el parámetro 'against' con el id de la otra corrida."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            # Sin acotar por el queryset del usuario a propósito: la
            # comparación tiene que poder distinguir "no existe" (404) de "no
            # tenés permiso para verla" (403), y con el queryset ya filtrado
            # las dos situaciones se ven idénticas.
            other = (
                SkillExecution.objects.select_related("definition_version")
                .get(pk=int(against))
            )
        except (SkillExecution.DoesNotExist, ValueError):
            return Response(
                {"detail": "No se encontró la corrida contra la que comparar."},
                status=status.HTTP_404_NOT_FOUND,
            )
        if not user_can_view_execution(request.user, other):
            raise PermissionDenied("No tienes permisos para ver esa ejecución.")

        return Response(compare_executions(execution, other))

    # ------------------------------------------------------------------
    # Editable output + version history
    # ------------------------------------------------------------------

    @action(detail=True, methods=["get", "post"], url_path="versions")
    def versions(self, request, pk=None):
        """
        GET  /skill-executions/{id}/versions/  → list saved versions (newest first).
        POST /skill-executions/{id}/versions/  → save the current edit as a new
            version. Body: { "content": str, "label?": str }.
        """
        execution = self.get_object()

        if request.method == "GET":
            qs = execution.versions.select_related("created_by").order_by("-version_number")
            data = SkillExecutionVersionSerializer(qs, many=True).data
            return Response(data)

        if not user_can_mutate_execution(request.user, execution):
            raise PermissionDenied("No tienes permisos para editar esta ejecución.")

        serializer = SaveExecutionEditSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        content = serializer.validated_data["content"]
        label = serializer.validated_data.get("label", "")

        from django.db import transaction
        from django.utils import timezone

        with transaction.atomic():
            execution = (
                SkillExecution.objects.select_for_update().get(pk=execution.pk)
            )
            last = (
                execution.versions.order_by("-version_number").first()
            )
            next_number = (last.version_number + 1) if last else 1
            version = SkillExecutionVersion.objects.create(
                execution=execution,
                version_number=next_number,
                label=label,
                content=content,
                created_by=request.user,
            )
            execution.edited_output = content
            execution.edited_at = timezone.now()
            execution.edited_by = request.user
            execution.save(update_fields=["edited_output", "edited_at", "edited_by"])

        return Response(
            {
                "version": SkillExecutionVersionSerializer(version).data,
                "execution": SkillExecutionSerializer(execution).data,
            },
            status=status.HTTP_201_CREATED,
        )

    @action(
        detail=True,
        methods=["post"],
        url_path=r"versions/(?P<version_number>\d+)/restore",
    )
    def restore_version(self, request, pk=None, version_number=None):
        """
        Restore a previous version into the current edited_output.

        Restoring also creates a new version on top so the history is
        append-only — undoing a restore is just another restore.
        """
        execution = self.get_object()
        if not user_can_mutate_execution(request.user, execution):
            raise PermissionDenied("No tienes permisos para editar esta ejecución.")

        try:
            version = execution.versions.get(version_number=int(version_number))
        except SkillExecutionVersion.DoesNotExist:
            return Response(
                {"detail": "Version not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        from django.db import transaction
        from django.utils import timezone

        with transaction.atomic():
            execution = (
                SkillExecution.objects.select_for_update().get(pk=execution.pk)
            )
            last = execution.versions.order_by("-version_number").first()
            next_number = (last.version_number + 1) if last else 1
            new_version = SkillExecutionVersion.objects.create(
                execution=execution,
                version_number=next_number,
                label=f"Restaurada desde v{version.version_number}",
                content=version.content,
                created_by=request.user,
            )
            execution.edited_output = version.content
            execution.edited_at = timezone.now()
            execution.edited_by = request.user
            execution.save(update_fields=["edited_output", "edited_at", "edited_by"])

        return Response(
            {
                "version": SkillExecutionVersionSerializer(new_version).data,
                "execution": SkillExecutionSerializer(execution).data,
            },
            status=status.HTTP_200_OK,
        )

    # ------------------------------------------------------------------
    # Mesa de trabajo: edición por sección
    #
    # Guardar escribe el borrador y no mueve el informe; publicar pasa todos
    # los borradores pendientes a la vez. Ver `apps.skill.report_edits`.
    # ------------------------------------------------------------------

    def _report_editor_or_403(self, request, execution):
        if not user_can_edit_execution_report(request.user, execution):
            raise PermissionDenied("No tienes permisos para editar este informe.")

    @action(detail=True, methods=["get"], url_path="sections")
    def sections(self, request, pk=None):
        """
        GET /api/skills/executions/{id}/sections/

        Las secciones con edición: borrador, publicado y quién lo tocó. Las
        que nadie editó no aparecen — el informe las muestra tal como las
        escribió el agente.
        """
        execution = self.get_object()
        qs = execution.section_edits.select_related(
            "updated_by", "published_by"
        ).order_by("step_id")
        return Response(ExecutionSectionEditSerializer(qs, many=True).data)

    @action(
        detail=True,
        methods=["put"],
        url_path=r"sections/(?P<step_id>\d+)",
    )
    def save_section(self, request, pk=None, step_id=None):
        """
        PUT /api/skills/executions/{id}/sections/{step_id}/
        Body: { "content": "markdown" }

        Guarda el borrador de una sección. El informe no cambia hasta publicar.
        """
        execution = self.get_object()
        self._report_editor_or_403(request, execution)

        step_id = int(step_id)
        if step_id not in step_ids_of(execution):
            return Response(
                {"detail": "Esta corrida no escribió ese paso."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = SaveSectionDraftSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        edit = save_section_draft(
            execution, step_id, serializer.validated_data["content"], request.user
        )
        return Response(ExecutionSectionEditSerializer(edit).data)

    @action(
        detail=True,
        methods=["post"],
        url_path=r"sections/(?P<step_id>\d+)/discard",
    )
    def discard_section(self, request, pk=None, step_id=None):
        """
        POST /api/skills/executions/{id}/sections/{step_id}/discard/

        Tira el borrador. La sección vuelve a lo último publicado, o a la
        salida del agente si nunca se publicó.
        """
        execution = self.get_object()
        self._report_editor_or_403(request, execution)

        edit = discard_section_draft(execution, int(step_id))
        if edit is None:
            return Response(status=status.HTTP_204_NO_CONTENT)
        return Response(ExecutionSectionEditSerializer(edit).data)

    @action(
        detail=True,
        methods=["get"],
        url_path=r"sections/(?P<step_id>\d+)/versions",
    )
    def section_versions(self, request, pk=None, step_id=None):
        """Las publicaciones de una sección, de la más nueva a la más vieja."""
        execution = self.get_object()
        edit = execution.section_edits.filter(step_id=int(step_id)).first()
        if edit is None:
            return Response([])
        qs = edit.versions.select_related("created_by").order_by("-version_number")
        return Response(ExecutionSectionEditVersionSerializer(qs, many=True).data)

    @action(
        detail=True,
        methods=["post"],
        url_path=r"sections/(?P<step_id>\d+)/versions/(?P<version_number>\d+)/restore",
    )
    def restore_section_version_action(
        self, request, pk=None, step_id=None, version_number=None
    ):
        """
        Trae una publicación vieja al borrador, sin publicarla.

        Publicar sigue siendo un acto explícito: restaurar deja el texto a la
        vista para revisarlo antes de que vuelva al informe.
        """
        execution = self.get_object()
        self._report_editor_or_403(request, execution)

        edit = restore_section_version(
            execution, int(step_id), int(version_number)
        )
        if edit is None:
            return Response(
                {"detail": "No existe esa versión de la sección."},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(ExecutionSectionEditSerializer(edit).data)

    @action(detail=True, methods=["post"], url_path="publish")
    def publish(self, request, pk=None):
        """
        POST /api/skills/executions/{id}/publish/

        Publica todos los borradores pendientes de esta corrida. Devuelve las
        secciones que cambiaron; publicar sin nada pendiente devuelve vacío y
        no escribe historial.
        """
        execution = self.get_object()
        self._report_editor_or_403(request, execution)

        published = publish_section_edits(execution, request.user)
        # `get_queryset` trae `section_edits` prefetcheadas de antes de publicar:
        # sin refrescar, los conteos de la respuesta dirían que no se publicó nada.
        execution.refresh_from_db()
        return Response(
            {
                "published": ExecutionSectionEditSerializer(published, many=True).data,
                "execution": SkillExecutionSerializer(execution).data,
            }
        )

    @action(detail=True, methods=["post"], url_path="promote")
    def promote(self, request, pk=None):
        """
        POST /api/skills/executions/{id}/promote/

        Asciende esta corrida a la vigente del informe. Una corrida posterior
        vuelve a ganarle sola: lo que manda es la fecha más nueva entre la de
        ejecución y la de ascenso.
        """
        execution = self.get_object()
        self._report_editor_or_403(request, execution)

        execution = promote_execution(execution)
        return Response(SkillExecutionSerializer(execution).data)

    @action(detail=True, methods=["post"], url_path="reset-edit")
    def reset_edit(self, request, pk=None):
        """
        Drop the current edited copy and fall back to the raw AI output.

        Note: this does NOT delete the version history — only clears the
        live edited_output. Saved versions remain available for restore.
        """
        execution = self.get_object()
        if not user_can_mutate_execution(request.user, execution):
            raise PermissionDenied("No tienes permisos para editar esta ejecución.")

        execution.edited_output = ""
        execution.edited_at = None
        execution.edited_by = None
        execution.save(update_fields=["edited_output", "edited_at", "edited_by"])
        return Response(SkillExecutionSerializer(execution).data)
