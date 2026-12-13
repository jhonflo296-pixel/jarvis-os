from __future__ import annotations

from typing import Any

from jarvis.core.contracts import DataSensitivity, Intent, Plan, PlanStep
from jarvis.core.router import ModelRouter
from jarvis.providers.llm import LocalHeuristicPlannerProvider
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
- Para abrir un sitio web en Chrome, emite UNA sola llamada a open_browser_url con la URL directa del sitio solicitado (NUNCA abras https://www.google.com primero ni abras dos ventanas/pestañas para el mismo sitio).
- Si es conversación simple sin acción en PC, devuelve `"steps": []`.
"""


class CognitivePlanner:
    """Transforms user requests + world facts into validated acyclic DAG Plans."""

    def __init__(self, router: ModelRouter, registry: InMemoryToolRegistry) -> None:
        self.router = router
        self.registry = registry
        self._fast_heuristic = LocalHeuristicPlannerProvider()

    def classify_intent(self, text: str) -> Intent:
        low = text.lower()
        sens = DataSensitivity.PRIVATE if any(w in low for w in ("secreto", "contraseña", "privado", "dpapi")) else DataSensitivity.WORKSPACE
        requires_tools = any(
            k in low
            for k in (
                "abre ", "abrir ", "enfoca ", "crea ", "crear ", "escribe ", "lee ", "borra ", "elimina ",
                "nota de voz", "mensaje de voz", "mensaje de audio", "audio ",
                "hardware", "cpu", "ram", "disco", "proceso", "memoria", "busca ", "recuerda",
                "proyecto", "compila", "pruebas", "pytest", "ventana", "pantalla", "recordatorio",
                "avísame", "avisame", "programa", "chrome", "perfil", "analiza", "análisis",
                "analisis", "inversión", "inversion", "invertir", "financier", "decisión",
                "decision", "mercado", "trading", "portafolio", "cartera", "acciones", "cripto",
                "btc", "eth", "oro", "nvda", "comprar", "vender", "deuda", "flujo", "van",
                "tir", "rentabilidad", "escanea", "organiza", "selecciona", "clic", "click",
                "mouse", "gráfico", "grafico", "pestaña", "pestana", "predicción",
                "prediccion", "escenario", "qué podría pasar", "que podria pasar", "cambia",
                "whatsapp", "messenger", "facebook", "instagram", "telegram", "twitter",
                "discord", "linkedin", "tiktok", "red social", "redes sociales",
                "mensaje", "escribe en",
                "en qué pestaña", "en que pestana", "qué pestaña", "que pestana",
                "aprende", "capta", "captura esto", "guarda esta regla", "ten en cuenta",
                "por tu cuenta", "por ti mismo", "aprende cosas nuevas", "aprende algo",
                "qué aprendiste", "que aprendiste", "qué has aprendido", "que has aprendido",
                "qué sabes sobre", "que sabes sobre", "recuerda siempre",
                "skill", "habilidad", "habilidades", "hermes", "sesiones pasadas",
                "qué hicimos", "que hicimos", "perfil de usuario", "mi perfil",
                "subagente", "delega",
                "meet", "zoom", "teams", "jitsi", "webex", "whereby", "videollamada",
                "únete", "unete", "entra a la llamada", "entra a la reunión",
                "entra a la reunion", "levanta la mano", "sal de la llamada",
                "resume la reunión", "resume la reunion",
                "participante", "cuenta aparte", "integrantes",
                "de qué estábamos hablando", "de que estabamos hablando",
                "de qué hablamos", "de que hablamos", "qué hablamos", "que hablamos",
                "qué platicamos", "que platicamos", "hablamos hace un rato", "platicamos hace un rato",
                "autoaprendizaje", "auto aprendizaje", "aprendizaje profundo", "modelo causal",
                "razona a fondo", "razonamiento profundo", "segundo orden", "contrafactual", "comprensión del mundo",
                "pronóstico cuantitativo", "pronostico cuantitativo", "cvar", "hurst", "anticipa el precio",
                "dataset", "grandes volúmenes", "grandes volumenes", "anomalías", "anomalias", "correlaciones",
                "investigación académica", "investigacion academica", "texto científico", "texto cientifico",
                "sintetiza estudios", "arxiv", "bibliografía", "bibliografia",
                "resuelve y automatiza", "automatiza el flujo", "integra el flujo", "problema complejo",
                "bayes", "teorema de bayes", "lógica", "logica", "alucinación", "alucinacion", "ecuación", "ecuacion",
                "integral", "graphrag", "consolida memoria", "corrige memoria", "autobiográf",
                "recompensa", "few-shot", "fraude", "benford", "demanda", "sentimiento", "competidor",
                "experimento científico", "experimento cientifico", "hipótesis", "hipotesis",
                "audita tu código", "audita tu codigo", "automejora", "automejoramiento",
                "automejórate", "automejorate", "aprendizaje continuo",
                "aprueba la mejora", "aplica la mejora", "rechaza la mejora", "revierte la mejora",
                "propuestas de mejora",
                "autoevoluciona", "auto-evoluciona", "autoprográmate", "autoprogramate",
                "implémentate", "implementate", "nueva habilidad", "habilidades evolucionadas",
                "mejora tu razonamiento",
                "nivel cognitivo", "benchmark cognitivo",
                "arc-agi", "gpqa", "gobernador de recursos", "costo de api",
                "dónde estoy", "donde estoy", "qué acabo de abrir", "que acabo de abrir",
                "qué tengo en la pantalla", "que tengo en la pantalla", "software instalado",
                "inventario del sistema", "pausar observación", "pausar observacion",
                "pausar percepción", "pausar percepcion", "reanudar observación", "reanudar observacion",
                "reanudar percepción", "reanudar percepcion", "android", "adb", "portapapeles",
                "clipboard",
                "evalúa", "evalua", "laptop", "mi pc", "computadora", "consumo", "rendimiento",
                "segundo plano", "barra de tareas", "administrador de tareas", "task manager",
                "desactiva", "desactivar", "cierra ", "cerrar ", "inicio automático", "inicio automatico",
                "arranque", "configuración", "configuracion", "panel de control", "batería", "bateria",
                "ajustes", "monitor de recursos",
                "google flow", "flow.google", "scenebuilder", "ingredients to video", "frames to video",
                "video de anime", "videos de anime", "video anime", "videos anime", "corto de anime",
                "corto anime", "guion anime", "guión anime", "storyboard anime", "veo 3", "veo3",
                "extiende el video", "extender el video", "extiende la escena", "extender la escena",
                "extiende el clip", "extender el clip",
                "página web", "pagina web", "sitio web", "entra a ", "entra en ", "ve a ",
                "busca en la web", "busca en internet", "buscar en la web", "buscar en internet",
                "investiga en la web", "investiga en internet", "revisa en la web",
                "verifica en internet", "averigua en internet",
            )
        )
        return Intent(name="task_execution" if requires_tools else "conversation", goal=text.strip(), sensitivity=sens, requires_tools=requires_tools)

    def _steps_from_raw(self, raw_steps: list[dict[str, Any]]) -> list[PlanStep]:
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
        return steps

    def build_plan(self, task_id: str, goal: str, context: dict[str, Any], *, sensitivity: DataSensitivity = DataSensitivity.WORKSPACE) -> Plan:
        # Ultra-fast deterministic fast-path (<1 ms) for unambiguous or compound commands
        fast_steps = self._fast_heuristic.try_fast_plan(goal, self.registry)
        if fast_steps is not None:
            return Plan(task_id=task_id, goal=goal, steps=self._steps_from_raw(fast_steps))

        catalog = [
            {
                "n": s.name,
                "d": s.description[:95],
                "r": s.risk_level.value,
                "p": list(s.parameters_schema.keys()),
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

        return Plan(task_id=task_id, goal=goal, steps=self._steps_from_raw(raw_steps))
