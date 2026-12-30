from __future__ import annotations

import re
from typing import Any

from jarvis.core.contracts import DataSensitivity, Intent, Plan, PlanStep
from jarvis.core.router import ModelRouter
from jarvis.memory.indexing import fold_accents
from jarvis.providers.llm import (
    _FIND_ON_SCREEN_RE,
    _LIVE_SCREEN_INSPECT_RE,
    _NEGATED_BROWSER_RE,
    _RESEARCH_THEN_ACT_RE,
    LocalHeuristicPlannerProvider,
    _filter_negated_steps,
    _strip_negated_action_clauses,
    extract_negated_action_categories,
    has_desktop_app_operation_intent,
    is_explicit_resume_mission_request,
    is_pure_consultation_request,
    parse_screen_guidance_request,
)
from jarvis.tools.registry import InMemoryToolRegistry

_LOCAL_VISUAL_PARSERS: tuple[Any, ...] | None = None


def _get_local_visual_parsers() -> tuple[Any, ...]:
    """Lazily imports and caches local visual goal parsers once to keep planner hot-path sub-millisecond."""
    global _LOCAL_VISUAL_PARSERS
    if _LOCAL_VISUAL_PARSERS is None:
        from jarvis.tools.local_approved_action import (
            is_local_approved_action_request,
            is_local_approved_dialog_request,
            is_local_approved_form_request,
        )
        from jarvis.tools.local_button import is_local_button_request, is_local_menu_request
        from jarvis.tools.local_controls import parse_local_control_goal
        from jarvis.tools.local_reorder import is_local_reorder_request
        from jarvis.tools.local_temporal import is_local_temporal_request
        from jarvis.tools.local_text_edit import (
            is_local_draft_form_request,
            is_local_draft_sequence_request,
            parse_local_text_goal,
        )
        from jarvis.tools.visual_agent import _explicit_local_selection

        _LOCAL_VISUAL_PARSERS = (
            is_local_reorder_request,
            is_local_approved_dialog_request,
            is_local_approved_form_request,
            is_local_approved_action_request,
            is_local_draft_form_request,
            is_local_draft_sequence_request,
            is_local_button_request,
            is_local_menu_request,
            is_local_temporal_request,
            parse_local_control_goal,
            parse_local_text_goal,
            _explicit_local_selection,
        )
    return _LOCAL_VISUAL_PARSERS

_INTENT_WORD_RE = re.compile(
    r"\b(?:"
    r"abre|abrir|abreme|enfoca|crea|crear|escribe|escribir|lee|leer|borra|borrar|elimina|eliminar|"
    r"cierra|cerrar|busca|buscar|audio|cpu|ram|disco|btc|eth|oro|nvda|tir|adb|rag"
    r")\b"
)
_INTENT_VAN_UPPER_RE = re.compile(r"\bVAN\b")
_INTENT_VAN_LOWER_RE = re.compile(r"\bvan\b")
_INTENT_VAN_FINANCIAL_CUES: tuple[str, ...] = (
    "calcula", "evalua", "tasa", "descuento", "inversion", "capital",
    "rentabilidad", "financier", "proyecto", "flujo", "tir", "valor actual",
)
_INTENT_TOOL_PHRASES: tuple[str, ...] = (
    "nota de voz", "mensaje de voz", "mensaje de audio",
    "hardware", "proceso", "memoria", "recuerda",
    "proyecto", "compila", "pruebas", "pytest", "ventana", "pantalla", "recordatorio",
    "avisame", "programa", "chrome", "perfil", "analiza", "analisis",
    "inversion", "invertir", "financier", "decision",
    "mercado", "trading", "portafolio", "cartera", "acciones", "cripto",
    "comprar", "vender", "deuda", "flujo",
    "rentabilidad", "escanea", "organiza", "selecciona", "clic", "click",
    "mouse", "grafico", "pestana", "prediccion",
    "escenario", "que podria pasar", "cambia",
    "whatsapp", "messenger", "facebook", "instagram", "telegram", "twitter",
    "discord", "linkedin", "tiktok", "red social", "redes sociales",
    "mensaje", "escribe en",
    "en que pestana", "que pestana",
    "aprende", "capta", "captura esto", "guarda esta regla", "ten en cuenta",
    "por tu cuenta", "por ti mismo", "aprende cosas nuevas", "aprende algo",
    "que aprendiste", "que has aprendido", "que sabes sobre", "recuerda siempre",
    "skill", "habilidad", "habilidades", "hermes", "sesiones pasadas",
    "que hicimos", "perfil de usuario", "mi perfil",
    "subagente", "delega",
    "meet", "zoom", "teams", "jitsi", "webex", "whereby", "videollamada",
    "unete", "entra a la llamada", "entra a la reunion",
    "levanta la mano", "sal de la llamada", "resume la reunion",
    "participante", "cuenta aparte", "integrantes",
    "de que estabamos hablando", "de que hablamos", "que hablamos",
    "que platicamos", "hablamos hace un rato", "platicamos hace un rato",
    "autoaprendizaje", "auto aprendizaje", "aprendizaje profundo", "modelo causal",
    "razona a fondo", "razonamiento profundo", "segundo orden", "contrafactual", "comprension del mundo",
    "pronostico cuantitativo", "cvar", "hurst", "anticipa el precio",
    "dataset", "grandes volumenes", "anomalias", "correlaciones",
    "investigacion academica", "texto cientifico", "sintetiza estudios", "arxiv", "bibliografia",
    "resuelve y automatiza", "automatiza el flujo", "integra el flujo", "problema complejo",
    "bayes", "teorema de bayes", "logica", "alucinacion", "ecuacion",
    "integral", "graphrag", "consolida memoria", "corrige memoria", "autobiograf",
    "recompensa", "few-shot", "fraude", "benford", "demanda", "sentimiento", "competidor",
    "experimento cientifico", "hipotesis",
    "audita tu codigo", "automejora", "automejoramiento", "automejorate", "aprendizaje continuo",
    "aprueba la mejora", "aplica la mejora", "rechaza la mejora", "revierte la mejora", "propuestas de mejora",
    "autoevoluciona", "auto-evoluciona", "autoprogramate",
    "implementate", "nueva habilidad", "habilidades evolucionadas", "mejora tu razonamiento",
    "nivel cognitivo", "benchmark cognitivo",
    "arc-agi", "gpqa", "gobernador de recursos", "costo de api",
    "donde estoy", "que acabo de abrir", "que tengo en la pantalla", "software instalado",
    "inventario del sistema", "pausar observacion", "pausar percepcion",
    "reanudar observacion", "reanudar percepcion", "reanuda la observacion", "reanuda la percepcion",
    "android", "portapapeles", "clipboard",
    "evalua", "laptop", "mi pc", "computadora", "consumo", "rendimiento",
    "segundo plano", "barra de tareas", "administrador de tareas", "task manager",
    "desactiva", "desactivar", "inicio automatico", "arranque",
    "configuracion", "panel de control", "bateria", "ajustes", "monitor de recursos",
    "google flow", "flow.google", "scenebuilder", "ingredients to video", "frames to video",
    "video de anime", "videos de anime", "video anime", "videos anime", "corto de anime",
    "corto anime", "guion anime", "storyboard anime", "veo 3", "veo3",
    "pelicula", "cortometraje", "video cinematografico", "video consistente", "videos consistentes",
    "transiciones impecables", "director de cine", "audita continuidad", "continuidad cinematografica", "google flow cine",
    "repara continuidad", "repara la continuidad", "corrige continuidad", "corrige la continuidad",
    "arregla transiciones", "arregla la continuidad",
    "video de un minuto", "video de 1 minuto", "video de 60 segundos", "video de 2 minutos", "video de 3 minutos",
    "estilo anime", "un anime", "pelicula de anime", "pelicula anime", "video estilo anime",
    "extiende el video", "extender el video", "extiende la escena", "extender la escena",
    "extiende el clip", "extender el clip",
    "pagina web", "sitio web", "entra a ", "entra en ", "ve a ",
    "busca en la web", "busca en internet", "buscar en la web", "buscar en internet",
    "investiga en la web", "investiga en internet", "revisa en la web",
    "verifica en internet", "averigua en internet",
    "tu cursor", "propio cursor", "haz clic", "dar clic", "dale clic", "cliquear",
    "presiona el boton", "pulsa el boton", "enlaza", "enlazar", "vincula", "vincular",
    "registrate", "registrarte", "registrarse", "crea una cuenta", "crear cuenta",
    "llena el formulario", "rellena el formulario", "completa el formulario",
    "ya inicie sesion", "ya puse mis datos", "ya ingrese",
    "continua con la tarea", "continua la tarea", "sigue con la tarea",
    "aplicacion de escritorio", "app de escritorio", "aplicativo",
    "menu inicio", "menu de inicio", "ventana independiente", "codex",
    "muestrame donde", "donde hago clic", "senala en pantalla", "resalta el boton",
    "guiame en pantalla", "hazlo por mi", "hazlo tu", "clicalo tu",
    "borra las guias", "limpia las guias", "limpia la pantalla",
    "cambia el objetivo", "suelta el mouse", "modo skydive",
    "skydive", "skydrive", "suscripcion", "suscripciones",
    "salir del modo skydive", "desactiva modo skydive", "modo skydive silencioso",
    "modo skydrive", "vuelve a hablar", "habla normal", "modo voz normal",
    "solo escucha y escribe", "desactiva el modo voz", "desactivar el modo voz",
    "desactiva la voz", "apaga tu voz", "apaga la voz", "sin voz",
    "solo texto", "no hables", "modo silencioso", "activa el modo voz",
    "activa tu voz", "activa la voz",
    "mira si tengo", "revisa mi ", "revisa mis ",
    "en mi cuenta", "en mi facebook", "en mi perfil",
    "desliza", "deslizar", "desplaza", "desplazar",
    "haz scroll", "hacer scroll", "scroll",
    "baja la lista", "sube la lista",
    "pon musica", "pon una musica", "ponme musica", "reproduce", "reproducir",
    "pausa el video", "pausa la musica", "pausalo", "pausala", "pausa los videos",
    "pausar el video", "reanuda el video", "reanuda la musica", "reanuda la cancion", "despausa",
    "reclamacion", "reclamo", "reembolso", "devolucion", "ticket", "soporte",
    "centro de ayuda", "atencion al cliente", "libro de reclamaciones", "queja", "disputa",
    "cancelar suscripcion", "cancela mi suscripcion", "dar de baja", "facturacion",
    "formulario", "llena este", "rellena este", "completa este",
    "llena los datos", "rellena los datos", "llena los campos", "llena el campo",
    "completa los datos", "completa los campos", "envia el formulario",
    "cambia a ", "pasate a ", "ordena esta tabla", "ordena la tabla",
    "hoja de calculo", "excel", "word", "powerpoint",
    "investiga como", "averigua como", "investiga en chrome",
    "resuelve este error", "soluciona este error", "arregla este error",
    "barra lateral", "menu izquierdo", "panel izquierdo",
    "en la pantalla", "en pantalla", "sube arriba", "baja y busca", "sube y busca",
)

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
- No asumas "no puedo llenar formularios" ni "no puedo acceder". Comprueba la aplicación, los permisos y el modo Guía o Actuar. Si hay un bloqueo, explica el motivo concreto sin eludirlo.
- Para operar aplicaciones nativas de Windows (como calcular en la Calculadora con `operate_desktop_app(app="calculadora", action="calculate", expression=...)` o escribir texto en Bloc de notas con `operate_desktop_app(app="bloc de notas", action="type_text", text=...)`), usa directamente `operate_desktop_app`; para formularios, reclamaciones, tickets de soporte, reembolsos, hojas de cálculo, apps de escritorio complejas, ajustes de Windows o consultas en cuentas/sitios abiertos, planifica directamente con `operate_screen_and_web` (o `open_or_focus_app` para solo abrir una app) si tienes autorización para actuar. Cede el control ante intervención de la persona y pausa ante login, 2FA, CAPTCHA, pagos nuevos o envíos finales irreversibles.
- Para responder preguntas visuales sobre la pantalla actual ("mira la pantalla", "qué texto aparece en el botón rojo arriba", "qué ves en mi pantalla"), planifica directamente `analyze_screen_and_uia` (`with_ocr=True`, `include_screenshot=True`, `question=<pregunta>`).
- Para integraciones técnicas desconocidas, vinculación de apps o resolución de errores ("vincula X con Y", "investiga cómo ... y hazlo", "resuelve este error en mi app"), planifica en 2 pasos: primero `research_and_prepare_solution` (con `return_to_origin=True`, y `open_in_chrome=True` solo si el usuario menciona Chrome o quiere verlo) y después `operate_screen_and_web` dependiente del paso 1.
- Para buscar o encontrar un elemento/texto en la pantalla actual o haciendo scroll en la barra lateral ("busca X en pantalla", "encuentra X en la barra lateral", "sube arriba y busca X"), planifica directamente `find_on_screen` (`query`, `direction`, `region`, `click_when_found`, `highlight=True`).
- NUNCA fuerces `target_app="Chrome"` cuando el usuario esté operando una aplicación de escritorio distinta o no haya pedido Chrome explícitamente.
- Para abrir un sitio web en Chrome, emite UNA sola llamada a open_browser_url con la URL directa del sitio solicitado (NUNCA abras https://www.google.com primero ni abras dos ventanas/pestañas para el mismo sitio).
- Si es conversación simple sin acción en PC, devuelve `"steps": []`.
"""


class CognitivePlanner:
    """Transforms user requests + world facts into validated acyclic DAG Plans."""

    def __init__(self, router: ModelRouter, registry: InMemoryToolRegistry) -> None:
        self.router = router
        self.registry = registry
        self._fast_heuristic = LocalHeuristicPlannerProvider()

    @staticmethod
    def _filter_negated_steps(goal: str, steps: list[Any]) -> list[Any]:
        return _filter_negated_steps(goal, steps)

    def classify_intent(self, text: str) -> Intent:
        raw_folded = fold_accents(text)
        sens = (
            DataSensitivity.PRIVATE
            if any(w in raw_folded for w in ("secreto", "contrasena", "privado", "dpapi"))
            else DataSensitivity.WORKSPACE
        )
        if is_pure_consultation_request(text):
            return Intent(
                name="conversation",
                goal=text.strip(),
                sensitivity=sens,
                requires_tools=False,
            )

        if is_explicit_resume_mission_request(text):
            return Intent(
                name="resume_mission",
                goal=text.strip(),
                sensitivity=sens,
                requires_tools=True,
            )

        cleaned_text, _neg_cats = _strip_negated_action_clauses(text)
        folded = fold_accents(cleaned_text)
        if "chrome" in folded or "navegador" in folded:
            folded = _NEGATED_BROWSER_RE.sub(" ", folded)
        if not folded.strip(" .,:;!?¿¡"):
            return Intent(
                name="conversation",
                goal=text.strip(),
                sensitivity=sens,
                requires_tools=False,
            )

        has_financial_van = bool(_INTENT_VAN_UPPER_RE.search(cleaned_text or "")) or (
            bool(_INTENT_VAN_LOWER_RE.search(folded)) and any(c in folded for c in _INTENT_VAN_FINANCIAL_CUES)
        )
        requires_tools = (
            parse_screen_guidance_request(text) is not None
            or bool(_INTENT_WORD_RE.search(folded))
            or has_financial_van
            or bool(_RESEARCH_THEN_ACT_RE.search(folded))
            or bool(_FIND_ON_SCREEN_RE.search(folded))
            or ("screen" not in _neg_cats and bool(_LIVE_SCREEN_INSPECT_RE.search(folded)))
            or has_desktop_app_operation_intent(text)
            or any(k in folded for k in _INTENT_TOOL_PHRASES)
        )
        return Intent(
            name="task_execution" if requires_tools else "conversation",
            goal=text.strip(),
            sensitivity=sens,
            requires_tools=requires_tools,
        )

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

    def try_local_visual_plan(self, task_id: str, goal: str) -> Plan | None:
        """Only explicit, locally verified visual commands; no model or generic fallback."""
        if is_pure_consultation_request(goal) or "any_action" in extract_negated_action_categories(goal):
            return None

        (
            is_local_reorder_request,
            is_local_approved_dialog_request,
            is_local_approved_form_request,
            is_local_approved_action_request,
            is_local_draft_form_request,
            is_local_draft_sequence_request,
            is_local_button_request,
            is_local_menu_request,
            is_local_temporal_request,
            parse_local_control_goal,
            parse_local_text_goal,
            _explicit_local_selection,
        ) = _get_local_visual_parsers()

        get_spec = self.registry.get_spec
        raw_step: dict[str, Any] | None = None
        if get_spec("local_list_reorder") is not None and is_local_reorder_request(goal):
            raw_step = {
                "tool_name": "local_list_reorder",
                "title": "Reordenar lista ordinaria y verificar su orden completo",
                "arguments": {"goal": goal},
                "idempotent": False,
                "resource_key": "visual_desktop",
            }
        elif get_spec("local_approved_dialog") is not None and is_local_approved_dialog_request(goal):
            raw_step = {
                "tool_name": "local_approved_dialog",
                "title": "Abrir, editar y verificar diálogo local con autorización puntual",
                "arguments": {"goal": goal},
                "idempotent": False,
                "resource_key": "visual_desktop",
            }
        elif get_spec("local_approved_form") is not None and is_local_approved_form_request(goal):
            raw_step = {
                "tool_name": "local_approved_form",
                "title": "Preparar y validar formulario local con autorización puntual",
                "arguments": {"goal": goal},
                "idempotent": False,
                "resource_key": "visual_desktop",
            }
        elif get_spec("local_approved_action") is not None and is_local_approved_action_request(goal):
            raw_step = {
                "tool_name": "local_approved_action",
                "title": "Acción local explícita con aprobación puntual",
                "arguments": {"goal": goal},
                "idempotent": False,
                "resource_key": "visual_desktop",
            }
        elif get_spec("local_draft_form") is not None and is_local_draft_form_request(goal):
            raw_step = {
                "tool_name": "local_draft_form",
                "title": "Preparar y comprobar borrador de varios campos",
                "arguments": {"goal": goal},
                "idempotent": False,
                "resource_key": "visual_desktop",
            }
        elif get_spec("local_draft_sequence") is not None and is_local_draft_sequence_request(goal):
            raw_step = {
                "tool_name": "local_draft_sequence",
                "title": "Editar borrador en ventana explícita y comprobar ambos pasos",
                "arguments": {"goal": goal},
                "idempotent": False,
                "resource_key": "visual_desktop",
            }
        elif get_spec("local_view_button") is not None and (is_local_button_request(goal) or is_local_menu_request(goal)):
            raw_step = {
                "tool_name": "local_view_button",
                "title": "Mostrar vista y comprobar transición de estado visible",
                "arguments": {"goal": goal},
                "idempotent": False,
                "resource_key": "visual_desktop",
            }
        elif get_spec("local_temporal") is not None and is_local_temporal_request(goal):
            raw_step = {
                "tool_name": "local_temporal",
                "title": "Editar y comprobar fecha u hora de un campo ordinario",
                "arguments": {"goal": goal},
                "idempotent": False,
                "resource_key": "visual_desktop",
            }
        elif get_spec("local_set_control") is not None and parse_local_control_goal(goal) is not None:
            raw_step = {
                "tool_name": "local_set_control",
                "title": "Ajustar y comprobar control local",
                "arguments": {"goal": goal},
                "idempotent": False,
                "resource_key": "visual_desktop",
            }
        elif get_spec("local_edit_text") is not None and parse_local_text_goal(goal) is not None:
            raw_step = {
                "tool_name": "local_edit_text",
                "title": "Editar y comprobar campo local",
                "arguments": {"goal": goal},
                "idempotent": False,
                "resource_key": "visual_desktop",
            }
        elif get_spec("operate_screen_and_web") is not None and _explicit_local_selection(goal) is not None:
            raw_step = {
                "tool_name": "operate_screen_and_web",
                "title": "Seleccionar y comprobar el control local",
                "arguments": {"goal": goal, "local_selection_only": True, "focus_browser": False, "speed": "turbo", "max_steps": 3},
                "idempotent": False,
                "resource_key": "visual_desktop",
            }

        if raw_step is None:
            return None
        steps = self._filter_negated_steps(goal, self._steps_from_raw([raw_step]))
        if not steps:
            return None
        return Plan(task_id=task_id, goal=goal, steps=steps)

    def try_fast_build_plan(self, task_id: str, goal: str) -> Plan | None:
        """Fast deterministic path without RAG/world-model context."""
        if is_pure_consultation_request(goal):
            return Plan(task_id=task_id, goal=goal, steps=[])
        cleaned_goal, neg_cats = _strip_negated_action_clauses(goal)
        if neg_cats:
            rem = fold_accents(cleaned_goal)
            if "chrome" in rem or "navegador" in rem:
                rem = _NEGATED_BROWSER_RE.sub(" ", rem)
            if not rem.strip(" .,:;!?¿¡"):
                return Plan(task_id=task_id, goal=goal, steps=[])

        local_plan = self.try_local_visual_plan(task_id, goal)
        if local_plan is not None:
            return local_plan
        fast_steps = self._fast_heuristic.try_fast_plan(goal, self.registry)
        if fast_steps is None:
            return None
        steps = self._filter_negated_steps(goal, self._steps_from_raw(fast_steps))
        return Plan(task_id=task_id, goal=goal, steps=steps)

    def build_plan(self, task_id: str, goal: str, context: dict[str, Any], *, sensitivity: DataSensitivity = DataSensitivity.WORKSPACE) -> Plan:
        fast_plan = self.try_fast_build_plan(task_id, goal)
        if fast_plan is not None:
            return fast_plan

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
            task_tier="plan",
        )
        raw_steps: list[dict[str, Any]] = []
        if res.get("ok") and isinstance(res.get("json"), dict):
            raw_steps = list(res["json"].get("steps") or [])

        steps = self._filter_negated_steps(goal, self._steps_from_raw(raw_steps))
        return Plan(task_id=task_id, goal=goal, steps=steps)
