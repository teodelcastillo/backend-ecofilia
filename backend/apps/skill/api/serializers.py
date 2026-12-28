from __future__ import annotations

from django.contrib.auth import get_user_model
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from apps.document.services import accessible_documents_for
from apps.skill.models import (
    ExecutionOutputMode,
    ExecutionSectionEdit,
    ExecutionSectionEditVersion,
    OutputValidation,
    ExecutionStatus,
    RetrievalStrategy,
    Skill,
    SkillContext,
    SkillDefinitionVersion,
    SkillExecution,
    SkillExecutionVersion,
    SkillParameter,
    SkillParameterType,
    SkillScope,
    SkillStep,
    SkillStepType,
    SkillTier,
    StepEvidenceMode,
    StepEvidenceSelection,
    StepHistoryMode,
    StepReasoningEffort,
    SkillType,
)
from apps.skill.card_synthesis import synthesis_state
from apps.skill.result_card import follow_renamed_steps, upgrade_card
from apps.skill.table_schema import (
    TableSchemaError,
    normalize_table_schema,
    schema_has_columns,
)

User = get_user_model()

ALLOWED_CONTEXT_VALUES = {c.value for c in SkillContext}
MULTI_DOCUMENT_CONTEXTS = {SkillContext.REPOSITORY.value, SkillContext.PROJECT.value}
DOCUMENT_FIRST_KEYWORDS = (
    "compar",
    "versus",
    "vs ",
    "benchmark",
    "checklist",
    "extract",
    "snapshot",
    "map",
    "diagnosis",
    "table",
    "matriz",
    "criter",
)


def _requires_document_first_analysis(
    *,
    skill_type: str,
    allowed_contexts: list[str],
    name: str,
    description: str,
    prompt_template: str,
) -> bool:
    has_multi_document_scope = bool(set(allowed_contexts or []).intersection(MULTI_DOCUMENT_CONTEXTS))
    if not has_multi_document_scope:
        return False
    if skill_type == SkillType.COPILOT:
        return True
    text = f"{name} {description} {prompt_template}".lower()
    return any(keyword in text for keyword in DOCUMENT_FIRST_KEYWORDS)


def _normalize_table_schema_or_raise(raw, *, field: str) -> dict:
    try:
        return normalize_table_schema(raw)
    except TableSchemaError as exc:
        raise serializers.ValidationError({field: str(exc)})


# ---------------------------------------------------------------------------
# Skill parameters (Sprint 2B)
# ---------------------------------------------------------------------------

class SkillParameterSerializer(serializers.ModelSerializer):
    class Meta:
        model = SkillParameter
        fields = (
            "id",
            "key",
            "label",
            "param_type",
            "description",
            "default_value",
            "required",
            "options",
            "position",
        )


class SkillParameterWriteSerializer(serializers.Serializer):
    key = serializers.SlugField(max_length=80)
    label = serializers.CharField(max_length=255)
    param_type = serializers.ChoiceField(choices=SkillParameterType.choices, default=SkillParameterType.TEXT)
    description = serializers.CharField(required=False, allow_blank=True, default="")
    default_value = serializers.CharField(required=False, allow_blank=True, default="", max_length=500)
    required = serializers.BooleanField(required=False, default=False)
    options = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list,
    )
    position = serializers.IntegerField(min_value=1, default=1)

    def validate(self, attrs):
        if attrs.get("param_type") == SkillParameterType.ENUM and not attrs.get("options"):
            raise serializers.ValidationError(
                {"options": "Enum parameters require at least one option."}
            )
        return attrs


# ---------------------------------------------------------------------------
# Skill
# ---------------------------------------------------------------------------

class SkillStepSerializer(serializers.ModelSerializer):
    linked_skill_slug = serializers.SlugField(
        source="linked_skill.slug", read_only=True, allow_null=True,
    )
    linked_skill_name = serializers.CharField(
        source="linked_skill.name", read_only=True, allow_null=True,
    )

    class Meta:
        model = SkillStep
        fields = (
            "id",
            "title",
            "instructions",
            "format_instructions",
            "position",
            "step_type",
            "tier",
            "evidence_mode",
            "evidence_selection",
            "evidence_tags",
            "linked_skill_slug",
            "linked_skill_name",
            "document_slugs",
            "output_mode",
            "table_schema",
            "output_validation",
            "approval_required",
            "comparative_enabled",
            "history_mode",
            "history_positions",
            "reasoning_effort",
            "reasoning_instructions",
        )


def _is_superadmin(serializer) -> bool:
    # Asignar asistentes a organizaciones y ver qué organización tiene cada
    # uno es de Ecofilia: el administrador de un cliente no ve a los demás
    # clientes (ver ``apps/user/access.py``).
    from apps.user.access import is_ecofilia_admin

    request = serializer.context.get("request")
    return bool(request and is_ecofilia_admin(request.user))


SCOPE_FORBIDDEN_MESSAGE = "Sólo un superadmin decide el alcance de un asistente."


def resolve_scope(serializer, attrs: dict, instance: Skill | None) -> dict:
    """Valida ``scope`` / ``organization_slug`` y los traduce a campos del modelo.

    - Sólo un superadmin los cambia. Quien no lo es puede, a lo sumo, repetir
      ``scope="user"`` sin institución: es lo que ya tiene todo lo que crea.
    - ``scope="organization"`` exige ``organization_slug``; los demás alcances
      dejan la institución en null.

    Ausentes los dos, no se toca nada.
    """
    from apps.user.models import Organization

    has_scope = "scope" in attrs
    has_org = "organization_slug" in attrs
    if not (has_scope or has_org):
        return attrs
    scope = attrs.get("scope") or (instance.scope if instance else SkillScope.USER)
    org_slug = attrs.pop("organization_slug", None) if has_org else None
    if not has_org and instance is not None and scope == instance.scope:
        org_slug = instance.organization.slug if instance.organization_id else None

    if not _is_superadmin(serializer):
        if scope == SkillScope.USER and not org_slug and (
            instance is None or instance.scope == SkillScope.USER
        ):
            attrs["scope"] = SkillScope.USER
            return attrs
        raise PermissionDenied(SCOPE_FORBIDDEN_MESSAGE)
    from apps.user.access import ensure_privileged_mfa

    ensure_privileged_mfa(serializer.context["request"].user)

    if scope == SkillScope.ORGANIZATION:
        if not org_slug:
            raise serializers.ValidationError(
                {"organization_slug": "Un asistente de alcance institución necesita su institución."}
            )
        organization = Organization.objects.filter(slug=org_slug).first()
        if organization is None:
            raise serializers.ValidationError(
                {"organization_slug": f"No existe la institución «{org_slug}»."}
            )
        attrs["organization"] = organization
    else:
        attrs["organization"] = None
    attrs["scope"] = scope
    return attrs


class SkillScopeSerializer(serializers.ModelSerializer):
    """PATCH /api/skills/{slug}/ con sólo ``scope`` / ``organization_slug`` (superadmin).

    Cambiar quién ve un asistente no revalida ni toca su definición. Responde
    con la skill entera, igual que cualquier otra edición.
    """

    scope = serializers.ChoiceField(choices=SkillScope.choices, required=False)
    organization_slug = serializers.SlugField(
        required=False, allow_null=True, allow_blank=True, write_only=True,
    )

    class Meta:
        model = Skill
        fields = ("scope", "organization_slug")

    def validate(self, attrs):
        return resolve_scope(self, attrs, self.instance)

    def to_representation(self, instance):
        return SkillSerializer(instance, context=self.context).data


class SkillSerializer(serializers.ModelSerializer):
    owner_email = serializers.EmailField(source="owner.email", read_only=True, allow_null=True)
    # Quién lo ve (ver ``apps.skill.visibility``). La institución viaja por slug.
    organization_slug = serializers.SlugField(
        source="organization.slug", read_only=True, allow_null=True, default=None,
    )
    # A qué organizaciones está asignado. Sólo para superadmins: a un usuario
    # de un cliente no le corresponde ver qué otros clientes tienen el asistente.
    organization_slugs = serializers.SerializerMethodField()
    default_organization_slugs = serializers.SerializerMethodField()
    steps = SkillStepSerializer(many=True, read_only=True)
    parameters = SkillParameterSerializer(many=True, read_only=True)
    # La ficha entera viaja por su endpoint (``result-card``).
    has_result_card = serializers.SerializerMethodField()

    class Meta:
        model = Skill
        fields = (
            "id", "slug", "name", "description", "skill_type",
            "allowed_contexts", "system_prompt", "prompt_template",
            "tier", "model", "temperature",
            "comparative_mode_enabled", "strict_missing_evidence",
            "retrieval_query_template",
            "retrieval_strategy", "k_per_doc", "total_limit", "max_per_doc_after_rerank",
            "max_document_tokens",
            "default_output_mode", "default_format_instructions", "table_schema",
            "members_can_run", "organization_slugs", "default_organization_slugs",
            "pinned_document_slugs",
            # Sprint 1 + 2
            "tools_enabled",
            "research_phase_enabled", "research_queries",
            "parameters",
            "is_template", "is_default_enabled",
            "scope", "organization_slug", "has_result_card",
            "owner", "owner_email", "steps",
            "created_at", "updated_at",
        )
        read_only_fields = (
            "id", "slug", "is_template", "is_default_enabled",
            "scope", "organization_slug",
            "owner", "owner_email", "created_at", "updated_at",
        )

    def get_has_result_card(self, obj) -> bool:
        return bool(obj.result_card)

    def get_organization_slugs(self, obj) -> list[str]:
        if not _is_superadmin(self):
            return []
        return sorted(org.slug for org in obj.enabled_for_organizations.all())

    def get_default_organization_slugs(self, obj) -> list[str]:
        if not _is_superadmin(self):
            return []
        return sorted(org.slug for org in obj.default_for_organizations.all())


class SkillStepWriteSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=255)
    # Instructions are required for instruction steps but optional for
    # skill_ref steps (the linked skill carries its own prompt). Validation
    # below enforces the per-type rule.
    instructions = serializers.CharField(required=False, allow_blank=True, default="")
    # Vacío: rige el formato profesional por defecto. Ver SkillStep.format_instructions.
    format_instructions = serializers.CharField(required=False, allow_blank=True, default="")
    position = serializers.IntegerField(min_value=1)
    step_type = serializers.ChoiceField(
        choices=SkillStepType.choices,
        required=False,
        default=SkillStepType.INSTRUCTION,
    )
    tier = serializers.ChoiceField(
        choices=SkillTier.choices,
        required=False,
        allow_blank=True,
        default="",
        help_text="Vacío hereda el tier del workflow.",
    )
    evidence_mode = serializers.ChoiceField(
        choices=StepEvidenceMode.choices,
        required=False,
        default=StepEvidenceMode.BOTH,
        help_text="Con qué material trabaja el paso: documentos, pasos previos, o ambos.",
    )
    evidence_selection = serializers.ChoiceField(
        choices=StepEvidenceSelection.choices,
        required=False,
        default=StepEvidenceSelection.ALL,
        help_text=(
            "Cómo elige el paso sus documentos: todo el expediente, por "
            "etiqueta, sólo el principal, o los nombrados."
        ),
    )
    evidence_tags = serializers.ListField(
        child=serializers.SlugField(max_length=80),
        required=False,
        allow_empty=True,
        default=list,
    )

    def validate_evidence_tags(self, slugs):
        """Las etiquetas tienen que existir en el catálogo.

        Un slug inventado no rompe nada en la corrida —el paso simplemente no
        encuentra documentos— y ese es justamente el problema: el workflow
        quedaría escrito pidiendo algo que nunca va a existir, y el autor se
        enteraría recién al leer una sección vacía.
        """
        from apps.document.services import visible_evidence_tags

        unique = list(dict.fromkeys(slugs or []))
        if not unique:
            return []
        # Las que ve quien escribe el workflow: una etiqueta de otra
        # institución no existe para él.
        request = self.context.get("request")
        known = set(
            visible_evidence_tags(request.user if request else None)
            .filter(slug__in=unique).values_list("slug", flat=True)
        )
        missing = [s for s in unique if s not in known]
        if missing:
            raise serializers.ValidationError(
                f"Etiquetas inexistentes: {', '.join(missing)}."
            )
        return unique
    linked_skill_slug = serializers.SlugField(
        required=False, allow_null=True, allow_blank=True, default=None,
    )
    document_slugs = serializers.ListField(
        child=serializers.SlugField(),
        required=False,
        allow_empty=True,
        default=list,
    )
    output_mode = serializers.ChoiceField(
        choices=ExecutionOutputMode.choices,
        required=False,
        default=ExecutionOutputMode.TEXT,
    )
    output_validation = serializers.ChoiceField(
        choices=OutputValidation.choices,
        required=False,
        default=OutputValidation.STRICT,
        help_text=(
            "Qué hacer cuando la salida no cumple el esquema declarado. Un paso "
            "nuevo nace estricto: el contrato se cumple o el paso falla. Los pasos "
            "que ya existían quedaron en 'lenient' para no cambiarles el "
            "comportamiento."
        ),
    )
    table_schema = serializers.DictField(required=False)
    approval_required = serializers.BooleanField(required=False, default=False)
    # Encendido por defecto: con el modo comparativo del workflow activado, el
    # paso lo recibe salvo que el autor lo apague.
    comparative_enabled = serializers.BooleanField(required=False, default=True)
    history_mode = serializers.ChoiceField(
        choices=StepHistoryMode.choices, required=False, default=StepHistoryMode.AUTO,
    )
    history_positions = serializers.ListField(
        child=serializers.IntegerField(min_value=1), required=False, default=list,
    )
    reasoning_effort = serializers.ChoiceField(
        choices=StepReasoningEffort.choices, required=False, allow_blank=True, default="",
    )
    reasoning_instructions = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs):
        # Un paso sólo puede ver secciones que ya estén escritas cuando corre.
        # Lo demás se descarta en vez de rechazar el guardado: una posición que
        # quedó adelante después de borrar un paso no es un error del autor.
        position = attrs.get("position", 0)
        attrs["history_positions"] = sorted(
            {p for p in attrs.get("history_positions") or [] if p < position}
        )
        step_type = attrs.get("step_type", SkillStepType.INSTRUCTION)
        linked_slug = attrs.get("linked_skill_slug")
        instructions = (attrs.get("instructions") or "").strip()

        selection = attrs.get("evidence_selection", StepEvidenceSelection.ALL)
        if selection == StepEvidenceSelection.TAGGED and not (
            attrs.get("evidence_tags") or attrs.get("document_slugs")
        ):
            raise serializers.ValidationError(
                {
                    "evidence_tags": (
                        "Un paso que elige su evidencia por etiqueta necesita al "
                        "menos una etiqueta o un documento nombrado. Sin eso "
                        "correría siempre sin documentos."
                    )
                }
            )
        if selection == StepEvidenceSelection.MANUAL and not attrs.get("document_slugs"):
            raise serializers.ValidationError(
                {
                    "document_slugs": (
                        "Un paso que corre sobre documentos nombrados necesita "
                        "nombrar al menos uno."
                    )
                }
            )

        if step_type == SkillStepType.SKILL_REF:
            # A skill_ref step must reference an existing QUICK skill the user
            # can access. Validation of the actual object happens in the parent
            # serializer's create/update where we have the request user.
            if not linked_slug:
                raise serializers.ValidationError(
                    {"linked_skill_slug": "Skill-reference steps require a linked skill."}
                )
            # skill_ref steps inherit the linked skill's output shape; force text.
            attrs["output_mode"] = ExecutionOutputMode.TEXT
            attrs["table_schema"] = {}
            return attrs

        # instruction step
        attrs["linked_skill_slug"] = None
        if not instructions:
            raise serializers.ValidationError(
                {"instructions": "Instruction steps require instructions."}
            )

        output_mode = attrs.get("output_mode", ExecutionOutputMode.TEXT)
        table_schema = attrs.get("table_schema") or {}
        if output_mode == ExecutionOutputMode.TABLE:
            attrs["table_schema"] = _normalize_table_schema_or_raise(
                table_schema, field="table_schema"
            )
        else:
            if schema_has_columns(table_schema):
                raise serializers.ValidationError(
                    {"table_schema": "table_schema is only allowed when output_mode='table'."}
                )
            attrs["table_schema"] = {}
        return attrs


class SkillWriteSerializer(serializers.ModelSerializer):
    steps = SkillStepWriteSerializer(many=True, required=False)
    # Disponibilidad: quién lo ejecuta y a qué organizaciones está asignado.
    # Sólo superadmins; ausentes, no se toca lo que haya.
    members_can_run = serializers.BooleanField(required=False)
    organization_slugs = serializers.ListField(
        child=serializers.SlugField(), required=False, write_only=True,
    )
    default_organization_slugs = serializers.ListField(
        child=serializers.SlugField(), required=False, write_only=True,
    )
    # Acción, no estado: habilitarlo en las operaciones que ya existen de estas
    # organizaciones. Las nuevas lo reciben por `default_organization_slugs`.
    enable_on_existing_operations = serializers.ListField(
        child=serializers.SlugField(), required=False, write_only=True,
    )
    parameters = SkillParameterWriteSerializer(many=True, required=False)
    table_schema = serializers.DictField(required=False)
    default_output_mode = serializers.ChoiceField(
        choices=ExecutionOutputMode.choices,
        required=False,
        default=ExecutionOutputMode.TEXT,
    )
    # Alcance: sólo superadmin (ver ``resolve_scope``). Ausentes, no se toca.
    scope = serializers.ChoiceField(choices=SkillScope.choices, required=False)
    organization_slug = serializers.SlugField(
        required=False, allow_null=True, allow_blank=True, write_only=True,
    )

    class Meta:
        model = Skill
        fields = (
            "name", "description", "skill_type",
            "allowed_contexts", "system_prompt", "prompt_template",
            "tier", "model", "temperature",
            "comparative_mode_enabled", "strict_missing_evidence",
            "retrieval_query_template",
            "retrieval_strategy", "k_per_doc", "total_limit", "max_per_doc_after_rerank",
            "max_document_tokens",
            "default_output_mode", "default_format_instructions", "table_schema",
            "pinned_document_slugs",
            # Sprint 1 + 2
            "tools_enabled",
            "research_phase_enabled", "research_queries",
            "steps",
            "parameters",
            "members_can_run",
            "organization_slugs",
            "default_organization_slugs",
            "enable_on_existing_operations",
            "scope",
            "organization_slug",
        )

    _ORGANIZATION_FIELDS = (
        "organization_slugs",
        "default_organization_slugs",
        "enable_on_existing_operations",
    )

    def _organizations(self, slugs: list[str], field: str) -> list:
        from apps.user.models import Organization

        orgs = list(Organization.objects.filter(slug__in=slugs))
        missing = sorted(set(slugs) - {org.slug for org in orgs})
        if missing:
            raise serializers.ValidationError(
                {field: f"Organizaciones inexistentes: {', '.join(missing)}"}
            )
        return orgs

    def _pop_availability(self, validated_data: dict) -> dict:
        """Saca la asignación a organizaciones de los datos del modelo.

        ``members_can_run`` queda en ``validated_data`` —es un campo del
        modelo—, pero pide el mismo permiso: quién ejecuta un asistente y a
        qué clientes llega lo decide un superadmin.
        """
        slugs = {
            key: validated_data.pop(key)
            for key in self._ORGANIZATION_FIELDS
            if key in validated_data
        }
        if (slugs or "members_can_run" in validated_data) and not _is_superadmin(self):
            raise PermissionDenied(
                "Sólo un superadmin decide quién ejecuta un asistente y a qué "
                "organizaciones está asignado."
            )
        if slugs or "members_can_run" in validated_data:
            from apps.user.access import ensure_privileged_mfa

            ensure_privileged_mfa(self.context["request"].user)
        return {key: self._organizations(value, key) for key, value in slugs.items()}

    def _apply_availability(self, skill: Skill, availability: dict) -> None:
        """Asignar un asistente a una organización lo habilita en todas sus operaciones.

        Las que ya existen lo reciben ahora; las nuevas, al crearse
        (``default_for_organizations``). Es una sola decisión: una organización
        que tiene el asistente asignado no debería tener operaciones donde no
        se puede correr. Se vuelve a aplicar en cada guardado, así que una
        operación a la que le faltaba lo recibe también.

        Desasignar lo saca de las operaciones nuevas, pero no de las
        existentes: esas conservan su historial de corridas, y la organización
        igual deja de verlo.
        """
        from apps.project.services.organization_operations import organization_operations

        if availability:
            from apps.user import audit

            audit.record(
                "skill.availability.changed",
                request=self.context.get("request"),
                target=skill,
                data={key: sorted(o.slug for o in orgs) for key, orgs in availability.items()},
            )
        if "organization_slugs" in availability:
            orgs = availability["organization_slugs"]
            skill.enabled_for_organizations.set(orgs)
            skill.default_for_organizations.set(orgs)
            if orgs and set(skill.allowed_contexts or []) & {"project", "any"}:
                skill.enabled_projects.add(*organization_operations(orgs))
            return
        # Compatibilidad con clientes que todavía mandan los campos separados.
        if "default_organization_slugs" in availability:
            skill.default_for_organizations.set(availability["default_organization_slugs"])
        existing = availability.get("enable_on_existing_operations")
        if existing and set(skill.allowed_contexts or []) & {"project", "any"}:
            skill.enabled_projects.add(*organization_operations(existing))

    def validate_allowed_contexts(self, value):
        if not value:
            raise serializers.ValidationError("At least one allowed context is required.")
        invalid = set(value) - ALLOWED_CONTEXT_VALUES
        if invalid:
            raise serializers.ValidationError(
                f"Invalid values: {sorted(invalid)}. "
                f"Allowed: {sorted(ALLOWED_CONTEXT_VALUES)}."
            )
        return value

    def validate(self, attrs):
        existing = self.instance
        attrs = resolve_scope(self, attrs, existing)
        skill_type = attrs.get(
            "skill_type",
            existing.skill_type if existing else SkillType.QUICK,
        )
        steps = attrs.get("steps", [])
        allowed_contexts = attrs.get(
            "allowed_contexts",
            existing.allowed_contexts if existing else [],
        )
        comparative_mode_enabled = attrs.get(
            "comparative_mode_enabled",
            existing.comparative_mode_enabled if existing else False,
        )
        retrieval_strategy = attrs.get(
            "retrieval_strategy",
            existing.retrieval_strategy if existing else RetrievalStrategy.GLOBAL,
        )
        k_per_doc = attrs.get("k_per_doc", existing.k_per_doc if existing else 2)
        total_limit = attrs.get("total_limit", existing.total_limit if existing else 12)
        max_per_doc_after_rerank = attrs.get(
            "max_per_doc_after_rerank",
            existing.max_per_doc_after_rerank if existing else 4,
        )

        if skill_type == SkillType.COPILOT and not steps:
            raise serializers.ValidationError(
                {"steps": "Copilot skills require at least one step."}
            )
        effective_prompt_template = attrs.get(
            "prompt_template",
            existing.prompt_template if existing else "",
        )
        name = attrs.get("name", existing.name if existing else "")
        description = attrs.get("description", existing.description if existing else "")

        if _requires_document_first_analysis(
            skill_type=skill_type,
            allowed_contexts=allowed_contexts,
            name=name,
            description=description,
            prompt_template=effective_prompt_template,
        ):
            comparative_mode_enabled = True
            attrs["comparative_mode_enabled"] = True
            attrs["retrieval_strategy"] = RetrievalStrategy.HYBRID_PER_DOCUMENT
        if skill_type == SkillType.QUICK and not effective_prompt_template.strip():
            raise serializers.ValidationError(
                {"prompt_template": "Quick skills require a prompt template."}
            )
        if retrieval_strategy not in {choice for choice, _ in RetrievalStrategy.choices}:
            raise serializers.ValidationError(
                {"retrieval_strategy": "Invalid retrieval strategy."}
            )
        if k_per_doc < 1 or k_per_doc > 10:
            raise serializers.ValidationError(
                {"k_per_doc": "k_per_doc must be between 1 and 10."}
            )
        max_document_tokens = attrs.get("max_document_tokens")
        if max_document_tokens is not None and max_document_tokens < 20_000:
            raise serializers.ValidationError(
                {"max_document_tokens": "El tope de documentos por paso tiene que ser de al menos 20.000 tokens."}
            )
        if total_limit < 1 or total_limit > 50:
            raise serializers.ValidationError(
                {"total_limit": "total_limit must be between 1 and 50."}
            )
        if max_per_doc_after_rerank < 1 or max_per_doc_after_rerank > 20:
            raise serializers.ValidationError(
                {
                    "max_per_doc_after_rerank": (
                        "max_per_doc_after_rerank must be between 1 and 20."
                    )
                }
            )
        if max_per_doc_after_rerank > total_limit:
            raise serializers.ValidationError(
                {
                    "max_per_doc_after_rerank": (
                        "max_per_doc_after_rerank cannot exceed total_limit."
                    )
                }
            )
        if comparative_mode_enabled and retrieval_strategy == RetrievalStrategy.GLOBAL:
            attrs["retrieval_strategy"] = RetrievalStrategy.HYBRID_PER_DOCUMENT

        # Validate skill-level table schema (only relevant for QUICK skills)
        default_output_mode = attrs.get(
            "default_output_mode",
            existing.default_output_mode if existing else ExecutionOutputMode.TEXT,
        )
        table_schema = attrs.get(
            "table_schema",
            existing.table_schema if existing else {},
        )
        if skill_type == SkillType.QUICK and default_output_mode == ExecutionOutputMode.TABLE:
            attrs["table_schema"] = _normalize_table_schema_or_raise(
                table_schema, field="table_schema"
            )
        elif skill_type == SkillType.COPILOT:
            if default_output_mode == ExecutionOutputMode.TABLE:
                raise serializers.ValidationError(
                    {
                        "default_output_mode": (
                            "Copilot skills cannot set default_output_mode='table'. "
                            "Configure each step's output_mode instead."
                        )
                    }
                )
            attrs["table_schema"] = {}
        else:
            if schema_has_columns(table_schema):
                raise serializers.ValidationError(
                    {
                        "table_schema": (
                            "table_schema is only allowed when default_output_mode='table'."
                        )
                    }
                )
            attrs["table_schema"] = {}

        return attrs

    def _resolve_linked_skill(self, slug: str):
        """
        Resolve a linked_skill_slug to a QUICK Skill the user can reference.
        Only quick skills can be used as workflow sub-steps; copilot skills
        would recurse. Only skills the user sees (``apps.skill.visibility``).
        """
        if not slug:
            return None
        request = self.context.get("request")
        user = request.user if request else None
        from apps.skill.visibility import visible_skills

        qs = Skill.objects.filter(slug=slug, skill_type=SkillType.QUICK)
        if user is not None and not user.is_staff:
            qs = visible_skills(user, qs)
        skill = qs.first()
        if skill is None:
            raise serializers.ValidationError(
                {
                    "steps": (
                        f"La skill referenciada '{slug}' no existe, no es una quick "
                        "skill, o no tenés acceso a ella."
                    )
                }
            )
        return skill

    def _materialize_step(self, skill: Skill, step_data: dict) -> SkillStep:
        data = dict(step_data)
        linked_slug = data.pop("linked_skill_slug", None)
        step_type = data.get("step_type", SkillStepType.INSTRUCTION)
        linked_skill = (
            self._resolve_linked_skill(linked_slug)
            if step_type == SkillStepType.SKILL_REF
            else None
        )
        return SkillStep.objects.create(
            skill=skill, linked_skill=linked_skill, **data
        )

    def create(self, validated_data):
        steps_data = validated_data.pop("steps", [])
        parameters_data = validated_data.pop("parameters", [])
        availability = self._pop_availability(validated_data)
        skill = Skill.objects.create(**validated_data)
        for step in steps_data:
            self._materialize_step(skill, step)
        for param in parameters_data:
            SkillParameter.objects.create(skill=skill, **param)
        self._apply_availability(skill, availability)
        return skill

    def update(self, instance, validated_data):
        steps_data = validated_data.pop("steps", None)
        parameters_data = validated_data.pop("parameters", None)
        availability = self._pop_availability(validated_data)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        if steps_data is not None and instance.result_card:
            # La ficha nombra los pasos por título: si uno cambió, lo sigue.
            instance.result_card = follow_renamed_steps(
                instance.result_card,
                list(instance.steps.values_list("position", "title")),
                [(step["position"], step["title"]) for step in steps_data],
            )
        instance.save()
        if steps_data is not None:
            instance.steps.all().delete()
            for step in steps_data:
                self._materialize_step(instance, step)
        if parameters_data is not None:
            instance.parameters.all().delete()
            for param in parameters_data:
                SkillParameter.objects.create(skill=instance, **param)
        self._apply_availability(instance, availability)
        return instance


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

class SkillExecutionSerializer(serializers.ModelSerializer):
    skill_name = serializers.CharField(source="skill.name", read_only=True)
    # El portal reconoce sus workflows por slug (IET, insumo, guiado…): por id
    # tendría que listar todos los skills, y quien pertenece a una institución
    # sólo ve los habilitados para ella.
    skill_slug = serializers.SlugField(source="skill.slug", read_only=True)
    skill_type = serializers.CharField(source="skill.skill_type", read_only=True)
    # Para que el frente sepa si ofrecer reanudar, repetir o avanzar a quien
    # no es superadmin, sin pedir la definición del asistente.
    skill_members_can_run = serializers.BooleanField(source="skill.members_can_run", read_only=True)
    # La ficha vigente del asistente, no la que tenía al correr: es una forma de
    # mostrar, y rediseñarla mejora también las corridas anteriores.
    result_card = serializers.SerializerMethodField()
    # Si esta corrida ya tiene digeridas las tablas que pide su ficha.
    synthesis_state = serializers.SerializerMethodField()
    # Con qué marca se dibuja la ficha fuera de un portal.
    skill_organization_slug = serializers.SlugField(
        source="skill.organization.slug", read_only=True, default=None, allow_null=True
    )
    # Si quien mira puede reanudar, repetir o avanzar esta corrida: el
    # asistente tiene que estar abierto para él y la corrida tiene que ser
    # suya o de una operación que administra. ``null`` cuando se serializa
    # sin pedido (respuestas internas); el frente cae a su propia regla.
    can_continue = serializers.SerializerMethodField()
    context_label = serializers.CharField(read_only=True)
    # Para el bloque «bandera» de la ficha.
    context_country = serializers.CharField(read_only=True)
    # Resolve context slugs for the frontend
    repository_slug = serializers.SlugField(source="repository.slug", read_only=True, allow_null=True)
    project_slug = serializers.SlugField(source="project.slug", read_only=True, allow_null=True)
    document_slug = serializers.SlugField(source="document.slug", read_only=True, allow_null=True)
    # Sprint 3 — incremental progress
    steps_total = serializers.IntegerField(read_only=True)
    # Editable output state
    edited_by_email = serializers.EmailField(source="edited_by.email", read_only=True, allow_null=True)
    versions_count = serializers.SerializerMethodField()
    # Qué definición corrió. Sin esto el frente puede mostrar la salida pero no
    # con qué instrucciones se produjo, que es la mitad de la trazabilidad.
    definition_version_number = serializers.IntegerField(
        source="definition_version.version_number", read_only=True, allow_null=True,
    )
    definition_fingerprint = serializers.CharField(
        source="definition_version.fingerprint", read_only=True, allow_null=True,
    )
    # Estado de la mesa de trabajo, para que el listado pueda distinguir una
    # corrida cruda de uno que ya tiene informe trabajado sin pedir las
    # secciones aparte.
    published_sections_count = serializers.SerializerMethodField()
    unpublished_sections_count = serializers.SerializerMethodField()

    class Meta:
        model = SkillExecution
        fields = (
            "id", "skill", "skill_name", "skill_slug", "skill_type", "skill_members_can_run",
            "can_continue", "status", "context_label", "context_country",
            "repository_slug", "project_slug", "document_slug",
            "extra_instructions", "step_instructions", "input_values", "output_mode",
            "output", "output_structured", "result_card", "synthesis_state", "skill_organization_slug",
            "edited_output", "edited_at", "edited_by_email", "versions_count",
            "published_sections_count", "unpublished_sections_count",
            "steps_completed", "steps_total", "current_step_position",
            "document_snapshot", "metadata", "error_message",
            "definition_version", "definition_version_number", "definition_fingerprint",
            "started_at", "finished_at", "promoted_at", "created_at", "last_progress_at",
            "stage",
        )
        read_only_fields = fields

    # El detalle técnico de un error (trazas, el worker que murió) es para un
    # superadmin. El resto ve un mensaje que dice qué pasa sin exponer más.
    MENSAJE_FALLO = "No se pudo completar el análisis. Un administrador puede revisarlo y relanzarlo."
    MENSAJE_INTERRUMPIDO = "El análisis se interrumpió. Un administrador puede retomarlo."

    def to_representation(self, obj):
        data = super().to_representation(obj)
        request = self.context.get("request")
        if request is None:
            return data
        from apps.user.access import is_ecofilia_admin

        if not is_ecofilia_admin(request.user):
            if data.get("error_message"):
                data["error_message"] = (
                    self.MENSAJE_INTERRUMPIDO if obj.status == ExecutionStatus.STALLED else self.MENSAJE_FALLO
                )
            data["step_instructions"] = {}
        return data

    def get_versions_count(self, obj) -> int:
        return obj.versions.count() if obj.pk else 0

    def get_result_card(self, obj):
        return upgrade_card(obj.skill.result_card)

    def get_synthesis_state(self, obj) -> str:
        return synthesis_state(obj)

    def get_can_continue(self, obj):
        from apps.skill.access import user_can_mutate_execution, user_can_run_skill

        request = self.context.get("request")
        if request is None:
            return None
        user = request.user
        return user_can_run_skill(user, obj.skill) and user_can_mutate_execution(user, obj)

    def _section_edits(self, obj) -> list:
        # Lee del prefetch cuando el queryset lo trajo; sin él, una consulta
        # por corrida. El listado del portal prefetchea (ver el viewset).
        if not obj.pk:
            return []
        return list(obj.section_edits.all())

    def get_published_sections_count(self, obj) -> int:
        return sum(1 for edit in self._section_edits(obj) if edit.published)

    def get_unpublished_sections_count(self, obj) -> int:
        return sum(
            1 for edit in self._section_edits(obj) if edit.has_unpublished_changes
        )


HEAVY_EXECUTION_FIELDS = ("output", "output_structured", "edited_output", "metadata")


class SkillExecutionSummarySerializer(SkillExecutionSerializer):
    """Una corrida sin su informe, para los listados (``?view=summary``).

    El listado completo mandaba cada corrida entera —informe, pasos con sus
    citas, metadata— y crecía con cada una: 6 MB el 9 de septiembre, 12 MB el
    28. Armar esa respuesta mataba a los workers de la API por memoria, así que
    las pantallas que sólo necesitan el estado de cada corrida piden esta forma
    y el informe se pide por id cuando se abre.

    Lo poco que los listados sí leían de los campos pesados viaja resumido. Los
    conteos salen de anotaciones del queryset (ver
    ``SkillExecutionViewSet.get_queryset``): calcularlos acá obligaría a cargar
    el JSON que justamente se quiere dejar en la base.
    """

    sections_count = serializers.IntegerField(read_only=True)
    citations_count = serializers.IntegerField(read_only=True)
    citations_verified_count = serializers.IntegerField(read_only=True)
    rerun_of = serializers.SerializerMethodField()

    class Meta(SkillExecutionSerializer.Meta):
        fields = tuple(
            f for f in SkillExecutionSerializer.Meta.fields
            # La ficha es del asistente: en un listado iría repetida.
            if f not in (*HEAVY_EXECUTION_FIELDS, "result_card", "synthesis_state", "skill_organization_slug", "context_country")
        ) + ("sections_count", "citations_count", "citations_verified_count", "rerun_of")
        read_only_fields = fields

    def get_rerun_of(self, obj) -> int | None:
        value = getattr(obj, "rerun_of_raw", None)
        try:
            return int(value) if value not in (None, "") else None
        except (TypeError, ValueError):
            return None


class SkillExecutionStepSerializer(SkillExecutionSummarySerializer):
    """El resumen de una corrida más una sección de su informe (``?view=step``).

    Para las pantallas que recorren muchas corridas pero leen una sola sección,
    como el % verde del tablero, que sale de la tabla S.2. Pedir los informes
    completos para eso llegó a 13,6 MB en una respuesta. La sección viaja sin
    sus citas: llevan el texto citado y ninguno de estos listados las muestra.
    """

    output_structured = serializers.SerializerMethodField()

    class Meta(SkillExecutionSummarySerializer.Meta):
        fields = SkillExecutionSummarySerializer.Meta.fields + ("output_structured",)
        read_only_fields = fields

    def get_output_structured(self, obj) -> dict:
        return {
            "steps": [
                {key: value for key, value in step.items() if key != "citations"}
                for step in obj.requested_steps or []
            ]
        }


class SkillDefinitionVersionSerializer(serializers.ModelSerializer):
    """Una versión de la definición, para poder leer con qué se corrió."""

    skill_slug = serializers.SlugField(source="skill.slug", read_only=True)
    executions_count = serializers.SerializerMethodField()
    informed_by_organization_slug = serializers.SlugField(
        source="informed_by_organization.slug", read_only=True, allow_null=True, default=None,
    )

    class Meta:
        model = SkillDefinitionVersion
        fields = (
            "id", "skill_slug", "version_number", "fingerprint",
            "schema", "definition", "executions_count",
            "informed_by_organization_slug", "created_at",
        )
        read_only_fields = fields

    def get_executions_count(self, obj) -> int:
        return obj.executions.count()


class RerunExecutionSerializer(serializers.Serializer):
    """Input para POST /api/skills/executions/{id}/rerun/"""

    # Por defecto se hereda de la corrida original. Para una comparación de
    # reproducibilidad conviene apagarlo: nadie quiere aprobar diecisiete pasos
    # a mano para medir si el motor repite.
    review_each_step = serializers.BooleanField(required=False, allow_null=True, default=None)


class SkillExecutionVersionSerializer(serializers.ModelSerializer):
    created_by_email = serializers.EmailField(
        source="created_by.email", read_only=True, allow_null=True,
    )

    class Meta:
        model = SkillExecutionVersion
        fields = (
            "id",
            "version_number",
            "label",
            "content",
            "created_by_email",
            "created_at",
        )
        read_only_fields = fields


class SaveExecutionEditSerializer(serializers.Serializer):
    """Payload for POST /skill-executions/{id}/edit/."""

    content = serializers.CharField(allow_blank=False)
    label = serializers.CharField(required=False, allow_blank=True, max_length=120, default="")


class ExecutionSectionEditSerializer(serializers.ModelSerializer):
    """Una sección del informe: su borrador, lo publicado y quién lo tocó."""

    updated_by_email = serializers.EmailField(
        source="updated_by.email", read_only=True, allow_null=True,
    )
    published_by_email = serializers.EmailField(
        source="published_by.email", read_only=True, allow_null=True,
    )
    has_unpublished_changes = serializers.BooleanField(read_only=True)
    versions_count = serializers.SerializerMethodField()

    class Meta:
        model = ExecutionSectionEdit
        fields = (
            "step_id",
            "draft",
            "published",
            "has_unpublished_changes",
            "versions_count",
            "updated_by_email",
            "updated_at",
            "published_by_email",
            "published_at",
        )
        read_only_fields = fields

    def get_versions_count(self, obj) -> int:
        return obj.versions.count() if obj.pk else 0


class ExecutionSectionEditVersionSerializer(serializers.ModelSerializer):
    created_by_email = serializers.EmailField(
        source="created_by.email", read_only=True, allow_null=True,
    )

    class Meta:
        model = ExecutionSectionEditVersion
        fields = ("version_number", "content", "created_by_email", "created_at")
        read_only_fields = fields


class SaveSectionDraftSerializer(serializers.Serializer):
    """Cuerpo de PUT /skills/executions/{id}/sections/{step_id}/."""

    # Vacío es válido: borrar una sección entera es una decisión legítima del
    # ejecutivo, distinta de no haberla tocado nunca.
    content = serializers.CharField(allow_blank=True)


class ApproveStepSerializer(serializers.Serializer):
    """Input for POST /api/skills/executions/{id}/approve/"""
    override_content = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default=None,
        help_text=(
            "Optional replacement text for the current step's output. "
            "When provided, subsequent steps will use this edited version as context."
        ),
    )


class RunSkillSerializer(serializers.Serializer):
    """Input for POST /api/skills/{slug}/run/"""
    context_type = serializers.ChoiceField(
        choices=["repository", "project", "document"],
        required=True,
    )
    context_slug = serializers.SlugField(required=True)
    extra_instructions = serializers.CharField(required=False, allow_blank=True, default="")
    input_values = serializers.DictField(
        required=False,
        default=dict,
        help_text=(
            "Values for the skill's declared typed parameters, keyed by parameter key. "
            "Example: {\"framework\": \"GRI\", \"target_year\": \"2024\"}."
        ),
    )
    # Optional subset of documents to consider for this run. When provided, the
    # runner intersects this list with the context's accessible documents
    # (project linked docs / repository active docs). Omit to use the full
    # context — preserves existing behaviour.
    document_slugs = serializers.ListField(
        child=serializers.SlugField(),
        required=False,
        allow_empty=True,
        default=list,
    )
    output_mode = serializers.ChoiceField(
        choices=ExecutionOutputMode.choices,
        required=False,
    )
    # Per-step document overrides for copilot workflows.  Keys are step
    # positions (as strings), values are lists of document slugs that
    # override the step's definition-time document_slugs for this run.
    step_document_overrides = serializers.DictField(
        child=serializers.ListField(child=serializers.SlugField()),
        required=False,
        default=dict,
    )
    # Copilot only. When true, the workflow pauses after every step for human
    # review (block-by-block confirmation), regardless of each step's
    # definition-time approval_required flag. Per-step approval_required is
    # still honored on top of this.
    review_each_step = serializers.BooleanField(required=False, default=False)
    table_schema = serializers.DictField(required=False)
    table_columns = serializers.ListField(
        child=serializers.CharField(max_length=120),
        required=False,
        allow_empty=False,
    )

    def validate(self, attrs):
        context_type = attrs["context_type"]
        context_slug = attrs["context_slug"]
        user = self.context["request"].user

        if context_type == "repository":
            from apps.repository.models import Repository
            try:
                repository = Repository.objects.for_user(user).get(slug=context_slug)
            except Repository.DoesNotExist:
                raise serializers.ValidationError({"context_slug": "Repository not found."})
            if not repository.can_edit(user):
                raise serializers.ValidationError(
                    {"context_slug": "No tienes permisos de edición en este repositorio."}
                )
            attrs["repository"] = repository

        elif context_type == "project":
            from apps.project.models import Project
            try:
                project = Project.objects.for_user(user).get(slug=context_slug)
            except Project.DoesNotExist:
                raise serializers.ValidationError({"context_slug": "Project not found."})
            if not project.can_edit(user):
                raise serializers.ValidationError(
                    {"context_slug": "No tienes permisos de edición en este proyecto."}
                )
            attrs["project"] = project

        elif context_type == "document":
            doc_qs = accessible_documents_for(user, [context_slug])
            doc = doc_qs.filter(slug=context_slug).first()
            if doc is None:
                raise serializers.ValidationError({"context_slug": "Document not found."})
            if not doc.can_edit(user):
                raise serializers.ValidationError(
                    {"context_slug": "No tienes permisos de edición en este documento."}
                )
            attrs["document"] = doc

        # Override or fallback: the runner is the source of truth for resolving the
        # *effective* output mode and schema. Here we only validate user-provided
        # overrides for shape, leaving the merge with skill defaults to the view.
        output_mode = attrs.get("output_mode")
        table_schema = attrs.get("table_schema") or {}
        table_columns = attrs.get("table_columns") or []

        if table_schema and not table_columns and isinstance(table_schema.get("columns"), list):
            attrs["table_columns"] = [
                c.get("key") if isinstance(c, dict) else c
                for c in table_schema["columns"]
            ]

        if output_mode == ExecutionOutputMode.TABLE:
            if table_schema:
                attrs["table_schema"] = _normalize_table_schema_or_raise(
                    table_schema, field="table_schema"
                )
            elif table_columns:
                attrs["table_schema"] = _normalize_table_schema_or_raise(
                    {"columns": [{"key": c, "label": c, "type": "text"} for c in table_columns]},
                    field="table_schema",
                )
        elif output_mode == ExecutionOutputMode.TEXT:
            if schema_has_columns(table_schema) or table_columns:
                raise serializers.ValidationError(
                    {"table_schema": "table schema fields can only be used with output_mode='table'."}
                )

        return attrs
