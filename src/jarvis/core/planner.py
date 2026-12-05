from __future__ import annotations

from typing import Any

from jarvis.core.contracts import DataSensitivity, Intent, Plan, PlanStep
from jarvis.core.router import ModelRouter
from jarvis.tools.registry import InMemoryToolRegistry

SYSTEM_PLANNER_PROMPT = """Eres el planificador cognitivo DAG de JARVIS v2.0.
Devuelve SOLO un JSON válido con formato:
{
  "goal": "resumen del objetivo",
  "steps": [
    {
      "step_id": "s1",
      "title": "descripción breve",
      "tool_name": "nombre exacto de herramienta o null",
      "arguments": {},
      "depends_on": [],
      "expected_outcome": "evidencia verificable",
      "idempotent": true
    }
  ]
}
Reglas:
- Usa SOLO herramientas existentes en el catálogo entregado.
- Nunca inventes rutas fuera del workspace salvo que la herramienta no dependa de rutas.
- Si es conversación simple sin acción en PC, devuelve `"steps": []`.
"""


class CognitivePlanner:
    """Transforms user requests + world facts into validated acyclic DAG Plans."""

    def __init__(self, router: ModelRouter, registry: InMemoryToolRegistry) -> None:
        self.router = router
        self.registry = registry

    def classify_intent(self, text: str) -> Intent:
        low = text.lower()
        sens = DataSensitivity.PRIVATE if any(w in low for w in ("secreto", "contraseña", "privado", "dpapi")) else DataSensitivity.WORKSPACE
        requires_tools = any(
            k in low
            for k in (
                "abre ", "abrir ", "crea ", "crear ", "escribe ", "lee ", "borra ", "elimina ",
                "hardware", "cpu", "ram", "disco", "proceso", "memoria", "busca ", "recuerda",
                "proyecto", "compila", "pruebas", "pytest", "ventana", "pantalla", "recordatorio",
                "avísame", "avisame", "programa", "chrome", "perfil", "analiza", "análisis",
                "analisis", "inversión", "inversion", "invertir", "financier", "decisión",
                "decision", "mercado", "trading", "portafolio", "cartera", "acciones", "cripto",
                "btc", "eth", "oro", "nvda", "comprar", "vender", "deuda", "flujo", "van",
                "tir", "rentabilidad", "escanea", "organiza", "selecciona", "clic", "click",
                "mouse", "gráfico", "grafico", "pestaña", "pestana", "predicción",
                "prediccion", "escenario", "qué podría pasar", "que podria pasar", "cambia",
                "whatsapp", "messenger", "facebook", "mensaje", "escribe en",
                "en qué pestaña", "en que pestana", "qué pestaña", "que pestana",
                "aprende", "capta", "captura esto", "guarda esta regla", "ten en cuenta",
                "qué aprendiste", "que aprendiste", "qué has aprendido", "que has aprendido",
                "qué sabes sobre", "que sabes sobre", "recuerda siempre",
                "skill", "habilidad", "habilidades", "hermes", "sesiones pasadas",
                "qué hicimos", "que hicimos", "perfil de usuario", "mi perfil",
                "subagente", "delega",
            )
        )
        return Intent(name="task_execution" if requires_tools else "conversation", goal=text.strip(), sensitivity=sens, requires_tools=requires_tools)

    def build_plan(self, task_id: str, goal: str, context: dict[str, Any], *, sensitivity: DataSensitivity = DataSensitivity.WORKSPACE) -> Plan:
        catalog = [
            {
                "name": s.name,
                "description": s.description,
                "risk": s.risk_level.value,
                "params": s.parameters_schema,
            }
            for s in self.registry.list_specs()
        ]
        prompt = (
            f"OBJETIVO DEL USUARIO: {goal}\n"
            f"CONTEXTO ACTUAL: {context}\n"
            f"CATÁLOGO DE HERRAMIENTAS: {catalog}\n"
        )
        res = self.router.route_and_generate(
            prompt,
            sensitivity=sensitivity,
            system=SYSTEM_PLANNER_PROMPT,
            json_schema={"type": "object"},
        )
        raw_steps: list[dict[str, Any]] = []
        if res.get("ok") and isinstance(res.get("json"), dict):
            raw_steps = list(res["json"].get("steps") or [])

        # Validate & drop unknown tools safely, falling back cleanly if needed
        steps: list[PlanStep] = []
        for idx, rs in enumerate(raw_steps[:12], start=1):
            tname = rs.get("tool_name")
            if tname and self.registry.get_spec(str(tname)) is None:
                continue
            steps.append(
                PlanStep(
                    step_id=str(rs.get("step_id") or f"s{idx}"),
                    title=str(rs.get("title") or f"Paso {idx}"),
                    tool_name=str(tname) if tname else None,
                    arguments=dict(rs.get("arguments") or {}),
                    depends_on=[str(d) for d in (rs.get("depends_on") or [])],
                    expected_outcome=str(rs.get("expected_outcome") or ""),
                    idempotent=bool(rs.get("idempotent", True)),
                    resource_key=str(rs.get("resource_key")) if rs.get("resource_key") else None,
                )
            )
        return Plan(task_id=task_id, goal=goal, steps=steps)
