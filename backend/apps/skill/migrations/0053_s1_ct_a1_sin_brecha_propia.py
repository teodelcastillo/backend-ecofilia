"""
El CT A1 deja de generar brecha en el Objetivo 1.

Con «Indeterminado» o «Sin análisis de riesgos (AR)» el análisis sigue en los CT
A2 y A3, igual que con riesgo medio o alto (``caf_criteria.determinar_objetivo_1``).
La síntesis por criterio (S.1) repite las reglas en sus instrucciones: se corrigen
en todos los pasos que las tengan, incluidas las copias hechas desde el Studio.
Sólo se reemplazan esas líneas; el resto del paso queda como esté. Reversible.
"""
from django.db import migrations

REEMPLAZOS = (
    (
        "- CT A1 «Riesgo medio» o «Riesgo alto» con CT A2 «No suficientes» o "
        "«Información insuficiente» → Con brechas por CT A2; con CT A2 «Suficientes» "
        "y CT A3 «Consistencia» → Alineada.\n"
        "- CT A1 «Indeterminado» o «Sin análisis de riesgos (AR)» (y CT A2 sin brecha) "
        "→ Con brechas por CT A1.\n",
        "- CT A1 «Riesgo medio», «Riesgo alto», «Indeterminado» o «Sin análisis de "
        "riesgos (AR)» → se evalúa el CT A2: «No suficientes» o «Información "
        "insuficiente» → Con brechas por CT A2; «Suficientes» con CT A3 «Consistencia» "
        "→ Alineada. El CT A1 por sí solo no genera brecha.\n",
    ),
    (
        "CT A3 Potencialmente inconsistente, CT A2, CT A1, Alineada.",
        "CT A3 Potencialmente inconsistente, CT A2, Alineada.",
    ),
    (
        "Alineada / Con brechas por CT A1 / Con brechas por CT A2",
        "Alineada / Con brechas por CT A2",
    ),
)


def _reemplazar(apps, pares):
    SkillStep = apps.get_model("skill", "SkillStep")
    for step in SkillStep.objects.filter(instructions__contains="CT A").iterator():
        texto = step.instructions
        for viejo, nuevo in pares:
            texto = texto.replace(viejo, nuevo)
        if texto != step.instructions:
            step.instructions = texto
            step.save(update_fields=["instructions"])


def aplicar(apps, schema_editor):
    _reemplazar(apps, REEMPLAZOS)


def revertir(apps, schema_editor):
    _reemplazar(apps, [(nuevo, viejo) for viejo, nuevo in REEMPLAZOS])


class Migration(migrations.Migration):
    dependencies = [("skill", "0052_s2_por_actividad_mision_y_lectura_verde")]

    operations = [migrations.RunPython(aplicar, revertir)]
