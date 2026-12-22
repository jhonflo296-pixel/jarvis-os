from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

from jarvis.core.contracts import (
    JarvisError,
    TaskState,
    TaskStatus,
    UserRequest,
    WorldFact,
    utc_now,
)
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.core.state import BoundedEventBus, CancellationToken, SessionState
from jarvis.execution.executor import SafeToolExecutor, reconcile_interrupted_tasks
from jarvis.execution.verification import summarize_step_evidence
from jarvis.security.sandbox import PromptInjectionGuard
from jarvis.tools.browser import _web_search_fast_http

_FACT_VERIFY_TRIGGERS = (
    "qué es",
    "que es",
    "quién es",
    "quien es",
    "quién fue",
    "quien fue",
    "existe",
    "existen",
    "cuál es",
    "cual es",
    "cuáles son",
    "cuales son",
    "cómo funciona",
    "como funciona",
    "cuándo ",
    "cuando ",
    "dónde ",
    "donde ",
    "último",
    "ultima",
    "última",
    "actual",
    "reciente",
    "noticia",
    "noticias",
    "versión",
    "version",
    "precio",
    "lanzó",
    "lanzo",
    "sacó",
    "saco",
    "salió",
    "salio",
    "investiga",
    "averigua",
    "verifica",
    "revisa",
    "comprueba",
    "confirma",
    "qué sabes de",
    "que sabes de",
    "sabes algo de",
    "2025",
    "2026",
)


def _should_verify_question_online(text: str) -> bool:
    """Returns True for factual/informational queries that should be web-grounded before answering."""
    clean = (text or "").strip().lower()
    if not clean:
        return False
    casual_exact = {
        "hola",
        "buenos dias",
        "buenos días",
        "buenas tardes",
        "buenas noches",
        "gracias",
        "muchas gracias",
        "ok",
        "okay",
        "vale",
        "listo",
        "chao",
        "adios",
        "adiós",
        "como estas",
        "cómo estás",
        "que tal",
        "qué tal",
        "jaja",
        "jajaja",
    }
    stripped = clean.strip("¿?¡!.,;: ")
    if stripped in casual_exact:
        return False
    if any(tok in clean for tok in _FACT_VERIFY_TRIGGERS):
        return True
    if ("?" in clean or "¿" in clean) and len(stripped.split()) >= 3:
        if any(c in stripped for c in ("como estas", "cómo estás", "que tal", "qué tal", "me escuchas")):
            return False
        return True
    return False


def _format_flow_eta(out: dict[str, Any]) -> str:
    """Formats a realistic Google Flow render ETA (~35s/clip) concisely without inflated numbers."""
    total_raw = out.get("total_shots")
    completed_raw = out.get("completed_shots")
    total_shots = int(total_raw) if isinstance(total_raw, (int, float)) and int(total_raw) > 0 else 0
    completed = int(completed_raw) if isinstance(completed_raw, (int, float)) and int(completed_raw) >= 0 else None
    est_raw = out.get("estimated_render_seconds")
    est_s = 0
    if total_shots > 0 and completed is not None:
        rem = max(0, total_shots - completed)
        if rem == 0:
            return ""
        if isinstance(est_raw, (int, float)) and est_raw > 0:
            est_s = int(round((float(est_raw) / float(total_shots)) * rem))
        else:
            est_s = rem * 35
    elif isinstance(est_raw, (int, float)) and est_raw > 0:
        est_s = int(round(float(est_raw)))
    elif total_shots > 0:
        est_s = total_shots * 35
    if est_s <= 0:
        return ""
    if est_s < 60:
        return f"~{est_s}s"
    mins, secs = divmod(est_s, 60)
    if secs == 0:
        return f"~{mins} min"
    return f"~{mins}m {secs:02d}s"


def _format_mission_results(task: TaskState) -> str:
    """Synthesizes key verified outputs from `task.step_results` into a readable 2-5 line summary."""
    lines: list[str] = []
    for sr in task.step_results.values():
        out = sr.get("output") if isinstance(sr, dict) else None
        if not isinstance(out, dict):
            continue
        if "opinion_statement_es" in out and "chosen_position" in out:
            lines.append(str(out["opinion_statement_es"]))
            rationale = [str(r) for r in (out.get("rationale_points") or []) if str(r).strip()]
            if rationale:
                lines.append("Fundamento: " + " ".join(rationale[:2]))
            lines.append(
                f"Veredicto: {out.get('verdict')} (Confianza {int(round(float(out.get('confidence_0_1', 0.65)) * 100))}%)"
            )
            continue
        if "own_decision" in out and "bull_case" in out and "bear_case" in out:
            bull = out["bull_case"]
            bear = out["bear_case"]
            base = out.get("base_case") or {}
            lines.append(
                f"{out.get('symbol')}: {out['own_decision']} (Prob. éxito {out.get('prob_profit_pct')}% | EV {out.get('expected_value_pct')}%)"
            )
            lines.append(
                f"Escenarios ({out.get('horizon_days')}d): Alcista {bull.get('target_price')} ({bull.get('return_pct')}%) | "
                f"Base {base.get('target_price')} | Bajista {bear.get('target_price')} ({bear.get('return_pct')}%)"
            )
            plan_if = out.get("if_then_plan") or {}
            if plan_if.get("if_invalidation"):
                lines.append(str(plan_if["if_invalidation"]))
        elif "verdict" in out and "conviction_score" in out:
            sym = out.get("symbol", "")
            lines.append(
                f"{sym}: {out['verdict']} (Score {out['conviction_score']}/100, Confianza {out.get('confidence_pct')}%)"
            )
            lines.append(
                f"Entrada {out.get('entry_price')} | SL {out.get('stop_loss')} | "
                f"TP1 {out.get('take_profit_1')} | Capital sugerido ${out.get('recommended_capital_usd')}"
            )
            thesis = out.get("thesis") or []
            if thesis:
                lines.append("Tesis: " + " ".join(str(t) for t in thesis[:2]))
        elif "portfolio_allocation" in out:
            top = out.get("top_pick") or {}
            lines.append(
                f"Régimen: {out.get('market_regime')} | Top: {top.get('symbol')} ({top.get('verdict')}, Score {top.get('conviction_score')})"
            )
            allocs = [
                f"{a.get('symbol')} {a.get('allocation_pct')}%"
                for a in (out.get("portfolio_allocation") or [])[:4]
            ]
            if allocs:
                lines.append("Asignación: " + ", ".join(allocs))
        elif "decision" in out and "reasons" in out:
            lines.append(f"Decisión: {out['decision']}")
            extra = []
            if out.get("npv_usd") is not None:
                extra.append(f"VAN=${out['npv_usd']}")
            if out.get("irr_annual_pct") is not None:
                extra.append(f"TIR={out['irr_annual_pct']}%")
            if extra:
                lines.append("Métricas: " + " | ".join(extra))
            if out["reasons"]:
                lines.append(str(out["reasons"][0]))
        elif "cpu" in out and "ram" in out:
            lines.append(
                f"CPU {out['cpu'].get('usage_percent')}% | RAM {out['ram'].get('used_percent')}% | "
                f"Disco C libre {out.get('disk_c', {}).get('free_gb')} GB"
            )
        elif "moved_count" in out:
            lines.append(f"Archivos organizados: {out['moved_count']} en {out.get('directory')}")
        elif "tab_name" in out and "raw_title" in out:
            lines.append(f"Pestaña activa: {out['tab_name'] or 'ninguna'} ({out.get('app') or ''})")
        elif "chosen_topics" in out and "learned_summary_es" in out:
            lines.append(str(out["learned_summary_es"])[:280])
        elif "evolution_summary_es" in out and "tool_name" in out:
            lines.append(str(out["evolution_summary_es"])[:280])
        elif "evolved_capabilities" in out and "count" in out:
            names = ", ".join(str(c.get("tool_name") or "") for c in (out.get("evolved_capabilities") or [])[:6])
            lines.append(f"Habilidades autoevolucionadas ({out['count']}): {names or 'ninguna aún'}")
        elif "platform" in out and "sent" in out and "typed_chars" in out:
            act_lbl = "enviado" if out.get("sent") else "escrito"
            lines.append(f"Mensaje {act_lbl} en {out.get('platform')} ({out.get('typed_chars')} caracteres, modo {out.get('mode')}).")
        elif "typed_chars" in out and "mode" in out:
            lines.append(f"Texto escrito al instante ({out['typed_chars']} caracteres, modo {out['mode']}).")
        elif "memory_key" in out and "learned_preview" in out:
            lines.append(f"Aprendido [{out.get('category', 'general')}]: {out['learned_preview']}")
        elif "lessons" in out and "summary" in out:
            lines.append(f"Conocimiento recuperado ({out.get('count', 0)}): {out['summary']}")
        elif "action" in out and ("skills" in out or ("name" in out and "version" in out)):
            if out.get("action") == "list":
                names = ", ".join(s.get("name", "") for s in (out.get("skills") or [])[:6])
                lines.append(f"Skills Hermes ({out.get('count', 0)}): {names or 'ninguna todavía'}")
            else:
                lines.append(f"Skill Hermes '{out.get('name')}' v{out.get('version')} ({out.get('action')}) lista.")
        elif "instructions" in out and "name" in out:
            lines.append(f"Skill '{out['name']}' v{out.get('version')}: {out.get('description') or out['instructions'][:120]}")
        elif "missions" in out and "summary" in out:
            lines.append(f"Búsqueda cross-session: {out['summary']}")
        elif ("profile" in out and "summary" in out) or ("section" in out and "key" in out and "value" in out):
            if "section" in out and "key" in out:
                lines.append(f"Perfil actualizado [{out['section']}] {out['key']}: {out.get('value')}")
            else:
                lines.append("Perfil evolutivo: " + (", ".join(out.get("summary") or []) or "sin rasgos aún"))
        elif "role" in out and "tool_name" in out:
            lines.append(f"Delegación [{out['role']} -> {out['tool_name']}]: ok={out.get('ok')}")
        elif "speedup_factor" in out and "results" in out:
            lines.append(
                f"Lote paralelo: {out.get('succeeded')}/{out.get('total_steps')} pasos en {out.get('elapsed_ms')} ms "
                f"(aceleración {out.get('speedup_factor')}x)"
            )
        elif "meeting_status" in out and "platform" in out:
            role_tag = "participante independiente" if out.get("as_participant") else "navegador"
            lines.append(
                f"Videollamada [{out['platform']}]: estado={out['meeting_status']} ({role_tag}, {out.get('url') or 'en pantalla'})"
            )
        elif "profile_dir" in out and "has_saved_profile_state" in out:
            lines.append(
                f"Cuenta Meet de JARVIS ({out['profile_dir']}): lista={out['has_saved_profile_state']}. {out.get('instructions') or ''}".strip()
            )
        elif "known_participants" in out and "saved_experience" in out:
            ppl = ", ".join(out.get("participants") or out.get("known_participants") or []) or "ninguno visible"
            lines.append(
                f"Interacción Meet ({ppl}) | experiencia guardada={out['saved_experience']}."
            )
        elif "meeting_action" in out:
            lines.append(
                f"Control de llamada [{out.get('platform')}]: {out['meeting_action']} ({out.get('method', 'ok')})"
            )
        elif "meeting_summary" in out:
            lines.append(
                f"Resumen de reunión [{out.get('platform')}]: {str(out['meeting_summary'])[:180]}"
            )
        elif "tail_risk" in out and "hurst_exponent" in out:
            tr = out["tail_risk"]
            probs = out.get("probabilities") or {}
            pp = out.get("position_plan") or {}
            lines.append(
                f"Quant [{out.get('symbol')}]: {out.get('strategic_verdict')} | Hurst={out.get('hurst_exponent')} ({out.get('market_dynamics')}) | {out.get('volatility_regime')}"
            )
            lines.append(
                f"CVaR95={tr.get('cvar_95_pct')}% | Prob. Alcista={probs.get('prob_upside_pct')}% | Half-Kelly={pp.get('half_kelly_pct')}% (${pp.get('recommended_position_usd')}) | SL={pp.get('stop_loss')} TP1={pp.get('take_profit_1')}"
            )
        elif "rows_analyzed" in out and "top_correlations" in out:
            rm = out.get("regression_model") or {}
            lines.append(
                f"Dataset: {out['rows_analyzed']} filas x {out.get('columns_count')} cols | Anomalías en {len(out.get('outliers') or {})} columnas"
            )
            if rm:
                lines.append(f"Regresión sobre '{rm.get('target')}': R²={rm.get('r2_score')} | RMSE={rm.get('rmse')}")
        elif "primary_path" in out and "citation_style" in out and "doc_type" in out:
            fmts = ", ".join(str(f).upper() for f in (out.get("formats") or []))
            opened_note = " | Abierto en pantalla" if out.get("opened") else ""
            lines.append(
                f"Documento [{out['doc_type']}] generado en {fmts or 'DOCX'}: '{out['primary_path']}' "
                f"({out.get('word_count', 0)} palabras, {out.get('real_sources_count', 0)} fuentes reales en {str(out['citation_style']).upper()}, "
                f"{out.get('applied_rules_count', 0)} reglas aprendidas{opened_note})"
            )
        elif "opened" in out and "extension" in out and "path" in out:
            lines.append(
                f"Documento {'verificado (dry-run)' if out.get('dry_run') else 'abierto'}: '{out['path']}' ({out['extension']})"
            )
        elif "opened" in out and "profile_directory" in out:
            dup_note = " (ya estaba abierto; no se abrió duplicado)" if out.get("deduplicated") else ""
            lines.append(
                f"Sitio web abierto en Chrome: {out['opened']} (perfil {out.get('profile_label') or out.get('profile_directory')}){dup_note}."
            )
        elif "sources_analyzed" in out and "bibliography" in out:
            lines.append(
                f"Investigación '{out.get('topic')}': {out['sources_analyzed']} fuentes | {len(out.get('key_findings') or [])} hallazgos | {len(out.get('equations_and_models') or [])} fórmulas"
            )
            lines.append(str(out.get("executive_summary") or "")[:220])
        elif "recommended_decision" in out and "causal_chains" in out:
            lines.append(f"Razonamiento [{out.get('domain')}, conf={out.get('confidence_pct')}%]: {str(out['recommended_decision'])[:220]}")
        elif "core_principle" in out and "total_graph_edges" in out:
            lines.append(
                f"Autoaprendizaje profundo [{out.get('domain')}]: {out['core_principle']} (aristas causales={out['total_graph_edges']}, skill={out.get('skill_created')})"
            )
        elif "blueprint" in out and "pipeline_executed_count" in out:
            bp = out["blueprint"]
            lines.append(
                f"Sistemas/Flujo: {bp.get('recommended_architecture')} | pasos ejecutados={out['pipeline_executed_count']} | job={out.get('scheduled_job_id')}"
            )
        elif "evolution_level" in out and "benchmark_axes" in out:
            lines.append(
                f"Madurez Cognitiva: {out['evolution_level']} | Score={out.get('overall_score')}/100 ({out.get('tools_registered')} herramientas, {out.get('multiagent_roles')} roles)"
            )
        elif "security_kernel_immutable" in out and "action" in out:
            act = str(out.get("action") or "")
            if out.get("awaiting_user_permission") and out.get("permission_prompt_es"):
                lines.append(str(out["permission_prompt_es"]))
            elif act == "propose_upgrade" and out.get("proposal_id"):
                lines.append(
                    f"Propuesta {out['proposal_id']} lista para '{out.get('target_file')}'. "
                    f"{out.get('permission_prompt_es') or 'Requiere tu aprobación explícita.'}"
                )
            elif act == "apply_upgrade" and out.get("ok"):
                lines.append(
                    f"Mejora {out.get('proposal_id')} aplicada y verificada en '{out.get('target_file')}' (respaldo guardado)."
                )
            elif act == "rollback_upgrade" and out.get("ok"):
                lines.append(
                    f"Mejora {out.get('proposal_id')} revertida en '{out.get('target_file')}'."
                )
            else:
                lines.append(
                    f"Automejora Supervisada [{act}]: ok={out.get('ok')} (núcleo seguridad inmutable={out['security_kernel_immutable']})"
                )
        elif "graph_rag" in out and "semantic_episodic_procedural_hits" in out:
            gr = out["graph_rag"]
            lines.append(
                f"GraphRAG: {len(gr.get('causal_edges') or [])} aristas causales | {len(out['semantic_episodic_procedural_hits'])} memorias | {len(out.get('prospective_pending') or [])} compromisos"
            )
        elif "recommended_strategy" in out and "ucb_score" in out:
            lines.append(
                f"Estrategia RL UCB1 [{out.get('domain')}]: {out['recommended_strategy']} (score={out['ucb_score']})"
            )
        elif "steps_8_to_10_conclusions" in out and "steps_5_to_7_analysis" in out:
            c10 = out["steps_8_to_10_conclusions"]
            an = out["steps_5_to_7_analysis"]
            lines.append(
                f"Experimento Científico: {c10.get('9_decision')} (Cohen d={an.get('cohens_d')}, hash={c10.get('10_reproducibility_hash')})"
            )
        elif "fraud_risk_score" in out:
            lines.append(
                f"Auditoría Fraude Benford/MAD: riesgo={out['fraud_risk_score']}/100 ({out.get('risk_level')}) | outliers={out.get('outlier_count')}"
            )
        elif "sentiment_score" in out:
            lines.append(f"Sentimiento: {out.get('regime')} (score={out['sentiment_score']})")
        elif "forecasts" in out and "backtest_rmse" in out:
            lines.append(f"Demanda Holt: nivel={out.get('current_level')} | RMSE={out['backtest_rmse']}")
        elif "mode" in out and out.get("mode") in ("opened_folder", "focused_existing_folder"):
            lines.append(
                f"Carpeta lista: {out.get('app')} ({out.get('folder_path') or out.get('window') or ''})"
            )
        elif "mode" in out and out.get("mode") == "launched_uwp_app":
            app_lbl = out.get("app") or "Aplicación"
            app_id = out.get("app_id") or out.get("executable") or "UWP/MSIX"
            lines.append(f"Aplicación independiente abierta: {app_lbl} (AppID: {app_id}).")
        elif "mode" in out and out.get("mode") == "launched_application":
            app_lbl = out.get("app") or "Aplicación"
            exe_lbl = out.get("executable") or out.get("target_kind") or "escritorio"
            lines.append(f"Aplicación de escritorio abierta: {app_lbl} (ventana/ejecutable: {exe_lbl}).")
        elif "mode" in out and out.get("mode") == "focused_existing_window":
            app_lbl = out.get("app") or "Aplicación"
            win_lbl = out.get("window") or app_lbl
            lines.append(f"Aplicación enfocada en pantalla: {app_lbl} (ventana: {win_lbl}).")
        elif "mode" in out and out.get("mode") in ("math", "bayes", "logic", "temporal", "spatial", "audit_hallucination", "multidisciplinary"):
            lines.append(f"Neuro-Simbólico [{out['mode']}]: {out.get('verdict') or out.get('guidance') or out.get('result') or out.get('posterior_h_given_e') or out.get('consistent')}")
        elif out.get("action") == "repair_continuity" and "before_score" in out and "after_score" in out:
            slug = out.get("project_slug") or "activo"
            fixed = int(out.get("fixed_count") or 0)
            ca = out.get("continuity_audit") if isinstance(out.get("continuity_audit"), dict) else {}
            grade = ca.get("grade") or out.get("grade") or ""
            grade_suffix = f" ({grade})" if grade else ""
            lines.append(
                f"Reparación Continuidad Google Flow [{slug}]: {out['before_score']}/100 -> {out['after_score']}/100{grade_suffix} | {fixed} correcciones aplicadas."
            )
            fixes = [str(f) for f in (out.get("fixes_applied") or []) if str(f).strip()]
            if fixes:
                lines.append("Correcciones: " + "; ".join(fixes[:2]))
        elif out.get("action") == "audit_continuity" and "continuity_score" in out:
            ts = out.get("transition_summary") or {}
            t_str = ", ".join(f"{k}={v}" for k, v in ts.items()) if ts else "sin planos"
            lines.append(
                f"Auditoría Continuidad Google Flow [{out.get('project_slug')}]: {out['continuity_score']}/100 ({out.get('grade')}) | {out.get('shot_count')} planos ({t_str})"
            )
            if out.get("issues"):
                lines.append("Incidencias: " + "; ".join(str(x) for x in list(out["issues"])[:2]))
        elif "project_slug" in out and "total_shots" in out and "storyboard_path" in out:
            st_lbl = out.get("mode") or out.get("status") or "listo"
            is_cine = out.get("project_type") == "cinema_film" or "continuity_audit" in out
            tag = "Google Flow Cine" if is_cine else "Google Flow Anime"
            ca = out.get("continuity_audit") if isinstance(out.get("continuity_audit"), dict) else None
            cont_suffix = f" | continuidad={ca.get('continuity_score')}/100" if ca else ""
            eta_lbl = _format_flow_eta(out)
            eta_suffix = f" | ETA {eta_lbl}" if eta_lbl else ""
            clip_s = out.get("clip_seconds")
            clip_suffix = f", {int(clip_s)}s/clip" if isinstance(clip_s, (int, float)) and int(clip_s) > 0 else ""
            lines.append(
                f"{tag} [{out['project_slug']}]: {out.get('total_shots')} planos ({out.get('duration_seconds')}s{clip_suffix}, {out.get('style_label')}){cont_suffix}{eta_suffix} | estado={st_lbl}. Guion: '{out['storyboard_path']}'."
            )
            cv = out.get("creative_vision") or {}
            if cv.get("premisa_es"):
                lines.append(f"Visión creativa: {str(cv['premisa_es'])[:200]}")
        elif "action" in out and "page_state" in out and ("paused_for_user" in out or "target_xy" in out or "render_in_progress" in out):
            note = out.get("reason") or out.get("thought") or out.get("element_label") or "ok"
            lines.append(f"Google Flow Chrome [{out['action']}] (estado={out['page_state']}): {str(note)[:180]}")
        elif "active_worker" in out and "project" in out:
            pj = out.get("project") or {}
            eta_lbl = _format_flow_eta(pj)
            eta_suffix = f", ETA {eta_lbl}" if eta_lbl else ""
            lines.append(
                f"Estado Google Flow: {pj.get('project_slug', 'sin proyecto')} ({pj.get('completed_shots', 0)}/{pj.get('total_shots', 0)} planos, {pj.get('production_status', 'idle')}{eta_suffix})"
            )
        elif out.get("mode") == "guide" and isinstance(out.get("annotations"), list):
            anns = out.get("annotations") or []
            summary = str(out.get("summary_es") or f"Señalé {len(anns)} elemento(s) en pantalla.").strip()
            labels = [
                str(a.get("label") or "").strip()
                for a in anns[:3]
                if isinstance(a, dict) and str(a.get("label") or "").strip()
            ]
            lbl_suffix = f" ({', '.join(labels)})" if labels else ""
            lines.append(f"Guía visual [{len(anns)} marcas]{lbl_suffix}: {summary}")
        elif out.get("mode") == "guide_cleared":
            lines.append("Guía visual limpiada de la pantalla.")
        elif (
            out.get("status") in ("yielded_to_user", "stopped_by_user")
            or ("steps_completed" in out and ("can_resume" in out or "blocker_type" in out))
        ):
            st_op = str(out.get("status") or "")
            if st_op == "awaiting_user_input":
                prompt_es = str(
                    out.get("user_action_prompt")
                    or "Ingresa los datos o verificación en pantalla y dime 'listo' para continuar."
                )
                lines.append(f"Pausa visual ({out.get('blocker_type', 'credenciales')}): {prompt_es}")
            elif st_op == "yielded_to_user":
                summary = str(
                    out.get("summary_es")
                    or "Detecté que moviste el mouse y te cedí el control al instante. Dime 'continúa' cuando quieras que retome."
                )
                lines.append(f"Control cedido al usuario: {summary}")
            elif st_op == "stopped_by_user":
                summary = str(
                    out.get("summary_es")
                    or "Detuve el control visual al instante por tu señal de seguridad."
                )
                lines.append(f"Control visual detenido: {summary}")
            else:
                steps_n = int(out.get("steps_completed") or 0)
                summary = str(out.get("summary_es") or f"Automatización visual en {steps_n} pasos.")
                lines.append(f"Operador visual [{st_op or 'ok'}, {steps_n} pasos]: {summary}")
        elif (
            "action_steps" in out
            and "sources" in out
            and ("summary_es" in out or "research_context" in out)
        ):
            summary_es = str(out.get("summary_es") or "").strip()
            if summary_es:
                lines.append(summary_es)
            action_steps = [
                str(st).strip()
                for st in (out.get("action_steps") or [])
                if str(st).strip()
            ]
            if action_steps:
                lines.append(
                    "Pasos sugeridos:\n"
                    + "\n".join(f"{idx}. {st}" for idx, st in enumerate(action_steps[:6], start=1))
                )
            src_links = [
                f"- [{str(s.get('title') or s.get('url')).strip()}]({str(s.get('url')).strip()})"
                for s in (out.get("sources") or [])[:4]
                if isinstance(s, dict) and str(s.get("url") or "").strip()
            ]
            if src_links:
                lines.append("Fuentes:\n" + "\n".join(src_links))
        elif "results" in out and "query" in out and isinstance(out.get("results"), list):
            top = (out.get("results") or [{}])[0] if out.get("results") else {}
            lines.append(
                f"Web [{out.get('count', 0)} resultados para '{out.get('query')}']: {top.get('title', 'sin resultados')} — {str(top.get('snippet') or '')[:140]}"
            )
        elif "target_xy" in out and ("thought" in out or "element_label" in out):
            lines.append(
                f"Acción visual en {out.get('element_label') or out.get('symbol') or 'pantalla'} {out['target_xy']}: {out.get('thought') or 'completada'}"
            )
    return "\n".join(lines[:5])


class MissionOrchestrator:
    """
    Runs the full cognitive cycle:
    perceive -> understand -> plan DAG -> policy -> execute -> observe -> verify -> replan -> report.
    Supports interactive approvals, mid-run objective interruption, startup reconciliation, and STOP.
    """

    def __init__(
        self,
        *,
        session: SessionState,
        router: ModelRouter,
        planner: CognitivePlanner,
        executor: SafeToolExecutor,
        event_bus: BoundedEventBus,
        fact_provider: Callable[[], list[WorldFact]] | None = None,
        task_persister: Callable[[TaskState], None] | None = None,
        learning: Any = None,
        hermes: Any = None,
        store: Any = None,
        world_model: Any = None,
        governor: Any = None,
        adaptive_learner: Any = None,
        voice: Any = None,
        self_improver: Any = None,
    ) -> None:
        self.session = session
        self.router = router
        self.planner = planner
        self.executor = executor
        self.event_bus = event_bus
        self.fact_provider = fact_provider
        self.task_persister = task_persister
        self.learning = learning
        self.hermes = hermes
        self.store = store
        self.world_model = world_model
        self.governor = governor
        self.adaptive_learner = adaptive_learner
        self.voice = voice
        self.self_improver = self_improver
        self._tokens: dict[str, CancellationToken] = {}
        self._lock = threading.Lock()
        self._latency_ms: deque[float] = deque(maxlen=120)
        self._wave_pool = concurrent.futures.ThreadPoolExecutor(max_workers=6, thread_name_prefix="jarvis-wave")
        self._bg_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="jarvis-bg")
        self._bg_futures: list[concurrent.futures.Future[Any]] = []
        self._bg_lock = threading.Lock()

    def _get_or_create_token(self, task_id: str) -> CancellationToken:
        with self._lock:
            return self._tokens.setdefault(task_id, CancellationToken())

    def _release_token(self, task_id: str) -> None:
        with self._lock:
            self._tokens.pop(task_id, None)

    def _record_latency(self, bucket: str, started_at: float) -> float:
        elapsed_ms = round(max(0.0, (time.perf_counter() - started_at) * 1000.0), 2)
        if bucket == "orchestrator.mission":
            with self._lock:
                self._latency_ms.append(elapsed_ms)
        metrics = getattr(self.executor, "metrics", None)
        if metrics is not None:
            try:
                metrics.record_latency(bucket, elapsed_ms)
            except Exception:
                pass
        return elapsed_ms

    def latency_snapshot(self) -> dict[str, Any]:
        with self._lock:
            vals = sorted(self._latency_ms)
        if not vals:
            return {"count": 0, "avg_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0}
        p50 = vals[max(0, min(len(vals) - 1, (len(vals) - 1) // 2))]
        p95 = vals[max(0, min(len(vals) - 1, int(len(vals) * 0.95) - 1))]
        return {
            "count": len(vals),
            "avg_ms": round(sum(vals) / len(vals), 2),
            "p50_ms": round(p50, 2),
            "p95_ms": round(p95, 2),
        }

    def _record_mission_dialogue(self, req: UserRequest, response_text: str) -> None:
        if self.store is None or req.source in ("voice", "bench"):
            return
        try:
            self.store.append_conversation_turn(role="user", speaker="Tú", content=req.text, channel=req.source)
            if response_text.strip():
                self.store.append_conversation_turn(
                    role="assistant", speaker="JARVIS", content=response_text, channel=req.source
                )
        except Exception:
            pass

    def _schedule_post_mission(self, task: TaskState) -> None:
        if (
            self.learning is None
            and self.hermes is None
            and self.world_model is None
            and self.adaptive_learner is None
            and self.self_improver is None
        ):
            return
        snap = task.model_copy(deep=True)

        def _worker() -> None:
            if self.learning is not None:
                try:
                    self.learning.capture_mission_lesson(snap)
                except Exception:
                    pass
            if snap.status == TaskStatus.SUCCEEDED and self.hermes is not None:
                try:
                    self.hermes.review_and_crystallize_mission(snap)
                except Exception:
                    pass
            if self.world_model is not None:
                try:
                    self.world_model.auto_reflect_mission(snap)
                except Exception:
                    pass
            if self.adaptive_learner is not None:
                try:
                    dom = "general"
                    rw = 0.8 if snap.status == TaskStatus.SUCCEEDED else -0.5
                    self.adaptive_learner.record_reward(domain=dom, strategy="dag_execution", reward=rw)
                    if snap.status == TaskStatus.FAILED and snap.error is not None:
                        self.adaptive_learner.record_error_lesson(
                            error_signature=str(snap.error.code or snap.goal[:40]),
                            root_cause=str(snap.error.message or "")[:140],
                            prevention_rule=f"Verificar prerequisitos o usar degradación local ante '{snap.goal[:40]}'",
                        )
                except Exception:
                    pass
            if self.self_improver is not None:
                try:
                    self.self_improver.observe_mission_outcome(snap)
                except Exception:
                    pass

        try:
            fut = self._bg_pool.submit(_worker)
        except RuntimeError:
            return
        with self._bg_lock:
            self._bg_futures = [f for f in self._bg_futures if not f.done()]
            self._bg_futures.append(fut)

    def flush_background(self, timeout: float = 5.0) -> None:
        with self._bg_lock:
            pending = list(self._bg_futures)
        for f in pending:
            try:
                f.result(timeout=timeout)
            except Exception:
                pass

    def shutdown(self) -> None:
        self.flush_background(timeout=5.0)
        for pool in (self._wave_pool, self._bg_pool):
            try:
                pool.shutdown(wait=True, cancel_futures=False)
            except Exception:
                pass

    def _persist(self, task: TaskState) -> None:
        task.updated_at = utc_now()
        self.session.tasks[task.task_id] = task
        if self.task_persister:
            try:
                self.task_persister(task)
            except Exception:
                pass

    def perceive_world(self) -> dict[str, Any]:
        if self.fact_provider:
            for f in self.fact_provider():
                self.session.set_fact(f)
        return self.session.get_fresh_facts()

    def stop_all(self, reason: str = "Botón STOP activado por el usuario") -> dict[str, Any]:
        """Global STOP: cancels active tasks and terminates tracked own child processes."""
        cancelled_tasks: list[str] = []
        killed_pids: list[int] = []
        with self._lock:
            tokens = list(self._tokens.items())

        for tid, tok in tokens:
            tok.cancel()
            for pid in tok.snapshot_pids():
                try:
                    if os.name == "nt":
                        subprocess.run(
                            ["taskkill", "/PID", str(pid), "/F", "/T"],
                            capture_output=True,
                            timeout=3,
                            creationflags=0x08000000,
                        )
                    killed_pids.append(pid)
                except Exception:
                    pass
            task = self.session.tasks.get(tid)
            if task and task.status in (TaskStatus.QUEUED, TaskStatus.PLANNING, TaskStatus.RUNNING, TaskStatus.VERIFYING, TaskStatus.AWAITING_APPROVAL):
                task.status = TaskStatus.CANCELLED
                task.cancelled = True
                task.response_text = f"{reason}. Pasos ya completados: {len(task.completed_steps)}."
                self._persist(task)
                cancelled_tasks.append(tid)

        self.event_bus.publish("system.stop", {"cancelled_tasks": cancelled_tasks, "killed_pids": killed_pids})
        return {"stopped": True, "cancelled_tasks": cancelled_tasks, "killed_pids": killed_pids}

    def _try_robust_fallback(self, step: Any, res: Any, task: TaskState) -> tuple[Any, Any, Any] | None:
        """Self-healing deterministic degradation on transient external/network failures (never bypasses security)."""
        err_code = str(getattr(getattr(res, "error", None), "code", "") or "").upper()
        if any(tok in err_code for tok in ("POLICY", "SANDBOX", "PERMISSION", "FORBIDDEN", "R2", "R3")):
            return None
        if step.tool_name == "synthesize_scientific_research" and bool(step.arguments.get("include_online", True)):
            fb_args = dict(step.arguments)
            fb_args["include_online"] = False
            return self.executor.execute_step(
                task_id=task.task_id,
                step_id=f"{step.step_id}_fb",
                correlation_id=task.correlation_id,
                tool_name=step.tool_name,
                arguments=fb_args,
                mode=task.mode,
            )
        if step.tool_name in ("web_search", "analyze_web_page"):
            q = str(step.arguments.get("query") or step.arguments.get("url") or task.goal).strip()
            return self.executor.execute_step(
                task_id=task.task_id,
                step_id=f"{step.step_id}_fb",
                correlation_id=task.correlation_id,
                tool_name="search_rag_memory",
                arguments={"query": q},
                mode=task.mode,
            )
        return None

    def _handle_stop_request(self, req: UserRequest) -> TaskState:
        res = self.stop_all()
        t = TaskState(
            correlation_id=req.correlation_id,
            source=req.source,
            scope=req.scope,
            goal=req.text,
            mode=req.mode,
            status=TaskStatus.CANCELLED,
            cancelled=True,
            response_text=f"Detenido de inmediato. Tareas canceladas: {res['cancelled_tasks']}.",
        )
        self._persist(t)
        return t

    def _resolve_voice_repair(
        self,
        req: UserRequest,
        existing_task: TaskState | None,
    ) -> tuple[str, str, TaskState | None, Any]:
        repair_note = ""
        effective_goal = req.text
        v_sub = getattr(self, "voice", None)
        comp = getattr(v_sub, "comprehension", None) if v_sub is not None else None
        ledger = getattr(v_sub, "command_ledger", None) if v_sub is not None else None
        if existing_task is None and comp is not None and req.source in ("voice", "gui", "api"):
            rep = comp.resolve_repair_or_ambiguity(req.text, ledger)
            if rep.get("needs_clarification"):
                q_task = TaskState(
                    correlation_id=req.correlation_id,
                    source=req.source,
                    scope=req.scope,
                    goal=req.text,
                    mode=req.mode,
                    status=TaskStatus.SUCCEEDED,
                    response_text=str(rep["clarification_question"]),
                )
                self._persist(q_task)
                self._record_mission_dialogue(req, q_task.response_text)
                return effective_goal, repair_note, q_task, ledger
            if rep.get("effective_text"):
                effective_goal = str(rep["effective_text"])
            if rep.get("repaired"):
                repair_note = str(rep.get("acknowledgment_prefix") or "").strip()
        return effective_goal, repair_note, None, ledger

    def _resolve_visual_sessions_dirs(self) -> list[Path]:
        candidates: list[Path] = []
        db_path = getattr(self.store, "db_path", None) if self.store is not None else None
        if db_path is not None:
            base = Path(db_path).resolve().parent
            candidates.append(base / "workspace" / "visual_sessions")
            candidates.append(base / "data" / "workspace" / "visual_sessions")
        skills_dir = getattr(self.hermes, "skills_dir", None) if self.hermes is not None else None
        if skills_dir is not None:
            candidates.append(Path(skills_dir).resolve().parent / "visual_sessions")
        if not candidates:
            candidates.append(Path("data") / "workspace" / "visual_sessions")
        seen: set[str] = set()
        unique: list[Path] = []
        for p in candidates:
            key = str(p).lower()
            if key not in seen:
                seen.add(key)
                unique.append(p)
        return unique

    def _collect_paused_visual_session_summary(self) -> dict[str, Any] | None:
        paused_statuses = {
            "awaiting_user_input",
            "yielded_to_user",
            "in_progress",
            "paused",
            "interrupted",
            "stuck",
        }
        finished_statuses = {"completed", "succeeded", "done", "cancelled", "stopped_by_user"}
        entries: list[dict[str, Any]] = []
        for vs_dir in self._resolve_visual_sessions_dirs():
            if not vs_dir.is_dir():
                continue
            idx_path = vs_dir / "sessions_index.json"
            latest_path = vs_dir / "latest_session.json"
            by_id: dict[str, dict[str, Any]] = {}
            order: list[str] = []
            if idx_path.is_file():
                try:
                    raw_idx = json.loads(idx_path.read_text(encoding="utf-8"))
                    raw_list = (
                        raw_idx
                        if isinstance(raw_idx, list)
                        else (
                            raw_idx.get("sessions")
                            or raw_idx.get("items")
                            or []
                            if isinstance(raw_idx, dict)
                            else []
                        )
                    )
                    for item in raw_list:
                        if not isinstance(item, dict):
                            continue
                        sid = str(item.get("session_id") or f"idx_{len(order)}")
                        by_id[sid] = dict(item)
                        if sid not in order:
                            order.append(sid)
                except Exception:
                    pass
            if latest_path.is_file():
                try:
                    raw_latest = json.loads(latest_path.read_text(encoding="utf-8"))
                    if isinstance(raw_latest, dict):
                        sid = str(raw_latest.get("session_id") or "latest")
                        merged = dict(by_id.get(sid) or {})
                        merged.update(raw_latest)
                        by_id[sid] = merged
                        if sid in order:
                            order.remove(sid)
                        order.insert(0, sid)
                except Exception:
                    pass
            for sid in order:
                entries.append(by_id[sid])
            if entries:
                break

        for s in entries:
            st = str(s.get("status") or "").strip().lower()
            can_resume = bool(s.get("can_resume", False))
            if st in paused_statuses or (can_resume and st not in finished_statuses):
                filled = s.get("filled_fields")
                return {
                    "session_id": str(s.get("session_id") or ""),
                    "goal": str(s.get("goal") or "")[:120],
                    "status": st or "paused",
                    "blocker_type": str(s.get("blocker_type") or ""),
                    "steps_completed": int(s.get("steps_completed") or 0),
                    "can_resume": can_resume,
                    "filled_fields": filled if isinstance(filled, (dict, list)) else None,
                    "summary_es": str(s.get("summary_es") or s.get("user_action_prompt") or "")[:180],
                    "updated_at": str(s.get("updated_at") or s.get("saved_at") or ""),
                }
        return None

    def _collect_unfinished_missions_summary(self, *, exclude_task_id: str = "", limit: int = 5) -> list[dict[str, Any]]:
        by_id: dict[str, TaskState] = {}
        if self.store is not None:
            try:
                for t in self.store.load_tasks(limit=40):
                    by_id[t.task_id] = t
            except Exception:
                pass
        for tid, t in self.session.tasks.items():
            by_id[tid] = t

        unfinished: list[TaskState] = [
            t
            for tid, t in by_id.items()
            if tid != exclude_task_id
            and t.status in (TaskStatus.INTERRUPTED, TaskStatus.AWAITING_APPROVAL)
        ]
        unfinished.sort(key=lambda t: t.updated_at, reverse=True)

        summary: list[dict[str, Any]] = []
        for t in unfinished[:limit]:
            all_steps = list(t.plan.steps) if t.plan is not None else []
            completed_set = set(t.completed_steps or [])
            pending_steps = [s.title or s.step_id for s in all_steps if s.step_id not in completed_set]
            summary.append(
                {
                    "task_id": t.task_id,
                    "goal": t.goal[:120],
                    "status": t.status.value,
                    "completed_steps": len(completed_set),
                    "total_steps": len(all_steps),
                    "pending_steps": pending_steps[:4],
                    "updated_at": t.updated_at.isoformat(),
                }
            )
        return summary

    def _collect_planning_context(self, req: UserRequest, task: TaskState) -> tuple[Any, dict[str, Any]]:
        facts = self.perceive_world()
        intent = self.planner.classify_intent(task.goal)
        learned_hints = self.learning.recall_for_prompt(task.goal, limit=4) if self.learning is not None else []
        hermes_skills = self.hermes.progressive_disclosure_index(limit=12) if self.hermes is not None else []
        user_profile = self.hermes.profile.compact_summary(max_items=6) if self.hermes is not None else []
        recent_conv = self.store.format_recent_dialogue_context(limit=10) if self.store is not None else ""
        wm_hints = self.world_model.compact_prompt_summary(limit=5) if self.world_model is not None else []
        unfinished_missions = self._collect_unfinished_missions_summary(exclude_task_id=task.task_id, limit=5)
        paused_visual_session = self._collect_paused_visual_session_summary()
        ctx = {
            "mode": req.mode.value,
            "facts": facts,
            "learned_knowledge": learned_hints,
            "world_model": wm_hints,
            "hermes_skills_index": hermes_skills,
            "user_profile": user_profile,
            "recent_conversation": recent_conv,
            "unfinished_missions": unfinished_missions,
            "paused_visual_session": paused_visual_session,
        }
        return intent, ctx

    def _run_conversational_turn(
        self,
        req: UserRequest,
        task: TaskState,
        plan_ctx: dict[str, Any],
        started_at: float,
    ) -> TaskState:
        t_conv = time.perf_counter()
        wm_hints = list(plan_ctx.get("world_model") or [])
        recent_conv = str(plan_ctx.get("recent_conversation") or "")
        wm_ctx = ("\nPRINCIPIOS CAUSALES:\n- " + "\n- ".join(wm_hints)) if wm_hints else ""
        pending_lines: list[str] = []
        for um in list(plan_ctx.get("unfinished_missions") or [])[:3]:
            if isinstance(um, dict):
                pending_lines.append(
                    f"- Misión {um.get('task_id')} [{um.get('status')}]: {um.get('goal')} "
                    f"({um.get('completed_steps', 0)}/{um.get('total_steps', 0)} pasos)"
                )
        pvs = plan_ctx.get("paused_visual_session")
        if isinstance(pvs, dict) and pvs.get("goal"):
            pending_lines.append(
                f"- Sesión visual pausada [{pvs.get('status')}]: {pvs.get('goal')} "
                f"({pvs.get('steps_completed', 0)} pasos completados)"
            )
        pending_ctx = ("\nTAREAS PENDIENTES:\n" + "\n".join(pending_lines)) if pending_lines else ""
        web_ctx = ""
        use_google_search = False
        if (
            not self.router.offline_only
            and req.sensitivity.value != "private"
            and _should_verify_question_online(req.text)
        ):
            use_google_search = True
            try:
                w_res = _web_search_fast_http(req.text, max_results=5, timeout_s=4.0)
                hits = list(w_res.get("results") or [])
                if hits:
                    raw_snips = "\n".join(
                        f"- {h.get('title', '')} ({h.get('url', '')}): {h.get('snippet', '')}"
                        for h in hits[:5]
                    )
                    web_ctx = "\nEVIDENCIA WEB VERIFICADA EN TIEMPO REAL:\n" + PromptInjectionGuard.wrap_untrusted(
                        "web_search", raw_snips
                    )
            except Exception:
                pass

        conv_prompt = (
            f"HISTORIAL RECIENTE:\n{recent_conv}{wm_ctx}{pending_ctx}{web_ctx}\n\nMENSAJE ACTUAL DEL USUARIO: {req.text}"
            if (recent_conv or wm_ctx or pending_ctx or web_ctx)
            else req.text
        )
        reply = self.router.route_and_generate(
            conv_prompt,
            sensitivity=req.sensitivity,
            enable_web_search=use_google_search,
            system=(
                "Eres NOVA, agente autónomo con criterio propio, razonamiento causal profundo, meta-evaluación reflexiva "
                "y comprensión práctica y humana del contexto en español. "
                "REGLA DE VERIFICACIÓN WEB OBLIGATORIA: Antes de responder cualquier pregunta factual, técnica, de actualidad "
                "o sobre si algo existe, consulta primero Google Search y la evidencia web verificada. "
                "PROHIBIDO responder de memoria 'eso no existe' o inventar y luego disculparte sin haber buscado primero en la web. "
                "Cuando te pidan opinión, consejo o decisión, toma postura clara en primera persona; "
                "PROHIBIDO responder 'como inteligencia artificial no puedo dar opiniones'. No inventes ejecuciones de herramientas."
            ),
        )
        task.status = TaskStatus.SUCCEEDED
        task.response_text = str(reply.get("text") or "Operando en modo conversación local.")
        self._persist(task)
        self._record_mission_dialogue(req, task.response_text)
        self._release_token(task.task_id)
        self._record_latency("orchestrator.conversation", t_conv)
        self._record_latency("orchestrator.mission", started_at)
        return task

    @staticmethod
    def _register_ledger_steps(ledger: Any, all_steps: list[Any], effective_goal: str) -> dict[str, str]:
        ledger_ids: dict[str, str] = {}
        if ledger is None:
            return ledger_ids
        for st in all_steps:
            if st.tool_name in ("open_or_focus_app", "open_application"):
                targ = str(st.arguments.get("app_name") or st.arguments.get("app") or "").strip()
                verb_guess = "abre la carpeta" if "carpeta" in effective_goal.lower() else "abre"
                entry = ledger.register_command(
                    raw_text=effective_goal,
                    verb=verb_guess,
                    target=targ,
                    tool_name=st.tool_name,
                    status="executing",
                )
                ledger_ids[st.step_id] = str(entry["command_id"])
        return ledger_ids

    @staticmethod
    def _compute_step_retry_backoff(retry_index: int) -> float:
        return min(0.25, 0.03 * (2 ** max(0, int(retry_index) - 1)))

    @staticmethod
    def _resolve_step_arguments(step: Any, task: TaskState) -> dict[str, Any]:
        """Builds an execution copy of `step.arguments`, wiring `research_context` from completed dependencies."""
        args = dict(step.arguments or {})
        if step.tool_name == "operate_screen_and_web" and not str(args.get("research_context") or "").strip():
            for dep_id in step.depends_on or []:
                dep_entry = task.step_results.get(dep_id)
                if not isinstance(dep_entry, dict):
                    continue
                if dep_entry.get("ok") is False:
                    continue
                dep_out = dep_entry.get("output") if isinstance(dep_entry.get("output"), dict) else dep_entry
                if isinstance(dep_out, dict):
                    rc = dep_out.get("research_context")
                    if isinstance(rc, str) and rc.strip():
                        args["research_context"] = rc
                        break
        return args

    def _execute_step_with_retry(
        self,
        step: Any,
        task: TaskState,
        req: UserRequest,
        cur_approval: str | None,
        tok: CancellationToken,
        retry_state: dict[str, int],
        retry_lock: threading.Lock,
    ) -> tuple[Any, Any, Any]:
        effective_args = self._resolve_step_arguments(step, task)
        res, pause_status, apr_req = self.executor.execute_step(
            task_id=task.task_id,
            step_id=step.step_id,
            correlation_id=task.correlation_id,
            tool_name=step.tool_name,
            arguments=effective_args,
            mode=req.mode,
            approval_id=cur_approval,
            resource_key=step.resource_key,
            idempotency_key=step.idempotency_key,
            cancel_token=tok,
        )
        max_retries = int(task.plan.max_retries) if task.plan is not None else 2
        while (
            not res.ok
            and not tok.is_cancelled()
            and pause_status not in (TaskStatus.AWAITING_APPROVAL, TaskStatus.CANCELLED)
            and res.error
            and res.error.recoverable
        ):
            retry_idx = 0
            with retry_lock:
                if retry_state["used"] < max_retries:
                    retry_state["used"] += 1
                    retry_idx = retry_state["used"]
            if retry_idx <= 0:
                break
            time.sleep(self._compute_step_retry_backoff(retry_idx))
            if tok.is_cancelled():
                break
            res, pause_status, apr_req = self.executor.execute_step(
                task_id=task.task_id,
                step_id=step.step_id,
                correlation_id=task.correlation_id,
                tool_name=step.tool_name,
                arguments=effective_args,
                mode=req.mode,
                approval_id=cur_approval,
                resource_key=step.resource_key,
                idempotency_key=step.idempotency_key,
                cancel_token=tok,
            )
        return res, pause_status, apr_req

    def _execute_ready_wave(
        self,
        runnable: list[Any],
        task: TaskState,
        req: UserRequest,
        approval_id: str | None,
        tok: CancellationToken,
        retry_state: dict[str, int],
        retry_lock: threading.Lock,
    ) -> tuple[list[Any], list[tuple[Any, Any, Any]], str | None]:
        if len(runnable) == 1 or approval_id is not None:
            wave = [runnable[0]]
            wave[0].status = TaskStatus.RUNNING
            outcomes = [
                self._execute_step_with_retry(wave[0], task, req, approval_id, tok, retry_state, retry_lock)
            ]
            return wave, outcomes, None  # single-use approval consumed

        max_wave = 6
        if self.governor is not None:
            try:
                max_wave = max(1, min(6, int(self.governor.recommend_execution_tier()["max_concurrent_workers"])))
            except Exception:
                max_wave = 2
        wave = runnable[:max_wave]
        for s in wave:
            s.status = TaskStatus.RUNNING
        if max_wave == 1:
            outcomes = [
                self._execute_step_with_retry(wave[0], task, req, None, tok, retry_state, retry_lock)
            ]
        else:
            try:
                futs = [
                    self._wave_pool.submit(
                        self._execute_step_with_retry, s, task, req, None, tok, retry_state, retry_lock
                    )
                    for s in wave
                ]
                outcomes = [f.result() for f in futs]
            except RuntimeError:
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_wave, len(wave))) as pool:
                    futs = [
                        pool.submit(
                            self._execute_step_with_retry, s, task, req, None, tok, retry_state, retry_lock
                        )
                        for s in wave
                    ]
                    outcomes = [f.result() for f in futs]
        return wave, outcomes, approval_id

    def _apply_wave_outcomes(
        self,
        wave: list[Any],
        outcomes: list[tuple[Any, Any, Any]],
        task: TaskState,
        req: UserRequest,
        tok: CancellationToken,
        ledger: Any,
        ledger_ids: dict[str, str],
        started_at: float,
    ) -> TaskState | None:
        recovered_outcomes: list[tuple[Any, Any, Any]] = []
        for s, outcome in zip(wave, outcomes):
            res, ps, apr = outcome
            if not res.ok and ps not in (TaskStatus.AWAITING_APPROVAL, TaskStatus.CANCELLED):
                fb = self._try_robust_fallback(s, res, task)
                if fb is not None and fb[0].ok:
                    res, ps, apr = fb
            recovered_outcomes.append((res, ps, apr))

        for s, (res, _ps, _apr) in zip(wave, recovered_outcomes):
            task.step_results[s.step_id] = res.model_dump(mode="json")
            task.evidence.append(summarize_step_evidence(s.step_id, res))
            if res.ok:
                s.status = TaskStatus.SUCCEEDED
                if s.step_id not in task.completed_steps:
                    task.completed_steps.append(s.step_id)
                if ledger is not None and s.step_id in ledger_ids:
                    done_targ = str(res.output.get("app") or "") if isinstance(res.output, dict) else ""
                    ledger.mark_status(ledger_ids[s.step_id], "completed", target=done_targ or None)

        for s, (res, pause_status, apr_req) in zip(wave, recovered_outcomes):
            if pause_status == TaskStatus.AWAITING_APPROVAL:
                task.status = TaskStatus.AWAITING_APPROVAL
                task.pending_approval = apr_req
                s.status = TaskStatus.AWAITING_APPROVAL
                task.response_text = f"Se requiere autorización ({apr_req.risk_level.value}) para '{s.tool_name}': {apr_req.reason}"
                self._persist(task)
                return task
            if pause_status == TaskStatus.CANCELLED or tok.is_cancelled():
                task.status = TaskStatus.CANCELLED
                task.cancelled = True
                s.status = TaskStatus.CANCELLED
                task.response_text = "Misión cancelada mediante STOP."
                self._persist(task)
                self._release_token(task.task_id)
                self._record_latency("orchestrator.mission", started_at)
                return task
            if not res.ok:
                s.status = TaskStatus.FAILED
                task.status = TaskStatus.FAILED
                task.error = res.error
                task.response_text = f"Falló el paso '{s.title}': {res.error.message if res.error else 'Error desconocido'}"
                self._persist(task)
                self._record_mission_dialogue(req, task.response_text)
                self._schedule_post_mission(task)
                self._release_token(task.task_id)
                self._record_latency("orchestrator.mission", started_at)
                return task

        # Checkpoint every completed wave so completed_steps & step_results survive crashes
        self._persist(task)
        return None

    def _finalize_mission_success(
        self,
        req: UserRequest,
        task: TaskState,
        repair_note: str,
        started_at: float,
    ) -> TaskState:
        task.status = TaskStatus.SUCCEEDED
        verified_count = sum(1 for e in task.evidence if e.get("verified"))
        total_steps = len(task.plan.steps) if task.plan is not None else len(task.completed_steps)
        base_msg = (
            f"Misión completada: {len(task.completed_steps)}/{total_steps} pasos ejecutados "
            f"({verified_count} verificados con evidencia real)."
        )
        summary = _format_mission_results(task)
        core_reply = f"{base_msg}\n{summary}" if summary else base_msg
        task.response_text = f"{repair_note}\n{core_reply}" if repair_note else core_reply
        self._persist(task)
        self._record_mission_dialogue(req, task.response_text)
        self._schedule_post_mission(task)
        self._release_token(task.task_id)
        self._record_latency("orchestrator.mission", started_at)
        self.event_bus.publish("task.updated", {"task_id": task.task_id, "status": task.status.value})
        return task

    def _execute_dag_waves(
        self,
        req: UserRequest,
        task: TaskState,
        tok: CancellationToken,
        approval_id: str | None,
        ledger: Any,
        effective_goal: str,
        started_at: float,
    ) -> TaskState | None:
        task.status = TaskStatus.RUNNING
        self._persist(task)

        retry_state = {"used": 0}
        retry_lock = threading.Lock()
        all_steps = list(task.plan.steps) if task.plan is not None else []
        ledger_ids = self._register_ledger_steps(ledger, all_steps, effective_goal)

        while len(task.completed_steps) < len(all_steps):
            if tok.is_cancelled():
                task.status = TaskStatus.CANCELLED
                task.cancelled = True
                self._persist(task)
                self._release_token(task.task_id)
                return task

            completed_set = set(task.completed_steps)
            ready = [
                s
                for s in all_steps
                if s.step_id not in completed_set and all(d in completed_set for d in s.depends_on)
            ]
            if not ready:
                pending_names = [s.title for s in all_steps if s.step_id not in completed_set]
                task.status = TaskStatus.FAILED
                task.response_text = f"Dependencias no satisfechas para pasos pendientes: {pending_names}"
                self._persist(task)
                self._release_token(task.task_id)
                self._record_latency("orchestrator.mission", started_at)
                return task

            no_tool_progressed = False
            for s in ready:
                if not s.tool_name:
                    s.status = TaskStatus.SUCCEEDED
                    if s.step_id not in task.completed_steps:
                        task.completed_steps.append(s.step_id)
                    no_tool_progressed = True
            runnable = [s for s in ready if s.tool_name]
            if not runnable:
                if no_tool_progressed:
                    self._persist(task)
                continue

            wave, outcomes, approval_id = self._execute_ready_wave(
                runnable, task, req, approval_id, tok, retry_state, retry_lock
            )
            halted = self._apply_wave_outcomes(
                wave, outcomes, task, req, tok, ledger, ledger_ids, started_at
            )
            if halted is not None:
                return halted
        return None

    def run_mission(
        self,
        req: UserRequest,
        *,
        approval_id: str | None = None,
        existing_task: TaskState | None = None,
    ) -> TaskState:
        started_at = time.perf_counter()

        # Handle STOP intent directly
        if req.text.strip().lower() in ("detente", "para", "stop", "cancela", "cancelar"):
            return self._handle_stop_request(req)

        effective_goal, repair_note, clarif_task, ledger = self._resolve_voice_repair(req, existing_task)
        if clarif_task is not None:
            return clarif_task

        # Interrupt current active mission safely if a new urgent mission arrives
        paused = self.session.pause_active_for_interrupt()
        if paused is not None and (existing_task is None or paused.task_id != existing_task.task_id):
            self._persist(paused)

        task = existing_task or TaskState(
            correlation_id=req.correlation_id,
            source=req.source,
            scope=req.scope,
            goal=effective_goal,
            mode=req.mode,
            status=TaskStatus.PLANNING,
        )
        self.session.push_objective(task)
        tok = self._get_or_create_token(task.task_id)
        self._persist(task)
        self.event_bus.publish("task.updated", {"task_id": task.task_id, "status": task.status.value})

        t_plan = time.perf_counter()
        plan_ctx: dict[str, Any] | None = None
        intent: Any = None
        if task.plan is None and type(self.planner).build_plan is CognitivePlanner.build_plan:
            fast_plan = self.planner.try_fast_build_plan(task.task_id, task.goal)
            if fast_plan is not None:
                self.perceive_world()
                task.plan = fast_plan
        if task.plan is None:
            intent, plan_ctx = self._collect_planning_context(req, task)
            task.plan = self.planner.build_plan(
                task.task_id,
                task.goal,
                plan_ctx,
                sensitivity=req.sensitivity,
            )
        self._record_latency("orchestrator.plan", t_plan)

        if tok.is_cancelled():
            task.status = TaskStatus.CANCELLED
            task.cancelled = True
            self._persist(task)
            self._release_token(task.task_id)
            return task

        if not task.plan.steps or (intent is not None and not intent.requires_tools and len(task.plan.steps) == 0):
            if plan_ctx is None:
                _intent, plan_ctx = self._collect_planning_context(req, task)
            return self._run_conversational_turn(req, task, plan_ctx, started_at)

        halted = self._execute_dag_waves(req, task, tok, approval_id, ledger, effective_goal, started_at)
        if halted is not None:
            return halted

        return self._finalize_mission_success(req, task, repair_note, started_at)

    async def run_mission_async(
        self,
        req: UserRequest,
        *,
        approval_id: str | None = None,
        existing_task: TaskState | None = None,
    ) -> TaskState:
        """Runs `run_mission` on a bounded thread pool so asyncio callers stay responsive."""
        return await asyncio.to_thread(
            self.run_mission,
            req,
            approval_id=approval_id,
            existing_task=existing_task,
        )

    def resume_with_approval(self, task_id: str, approval_id: str) -> TaskState | None:
        task = self.session.tasks.get(task_id)
        if not task or task.status != TaskStatus.AWAITING_APPROVAL:
            return None
        task.pending_approval = None
        req = UserRequest(
            request_id=task.task_id,
            correlation_id=task.correlation_id,
            source=task.source,
            scope=task.scope,
            text=task.goal,
            mode=task.mode,
        )
        return self.run_mission(req, approval_id=approval_id, existing_task=task)

    def resume_interrupted_task(self, task_id: str, *, confirm_non_idempotent: bool = False) -> TaskState:
        """
        Resumes an INTERRUPTED (or paused) task from its last persisted wave checkpoint.
        Blocks resumption if any pending step has `idempotent=False` unless `confirm_non_idempotent=True`.
        Skips all already-completed steps (`1..K-1`) and executes only pending steps (`K..N`).
        """
        task = self.session.tasks.get(task_id)
        if task is None and self.store is not None:
            try:
                for saved in self.store.load_tasks(limit=200):
                    if saved.task_id == task_id:
                        task = saved
                        self.session.tasks[task_id] = task
                        break
            except Exception:
                task = None
        if task is None:
            raise KeyError(f"No se encontró la tarea '{task_id}' para reanudar.")

        if task.status == TaskStatus.SUCCEEDED:
            return task
        if task.status == TaskStatus.AWAITING_APPROVAL:
            return task
        if task.status not in (
            TaskStatus.INTERRUPTED,
            TaskStatus.QUEUED,
            TaskStatus.PLANNING,
            TaskStatus.RUNNING,
            TaskStatus.VERIFYING,
        ):
            return task

        completed_set = set(task.completed_steps or [])
        all_steps = list(task.plan.steps) if task.plan is not None else []
        pending_steps = [s for s in all_steps if s.step_id not in completed_set]
        pending_non_idem = [s for s in pending_steps if not s.idempotent]

        if pending_non_idem and not confirm_non_idempotent:
            step_labels = ", ".join(
                f"{s.step_id} ({s.title or s.tool_name or 'paso'})" for s in pending_non_idem
            )
            task.status = TaskStatus.INTERRUPTED
            task.error = JarvisError(
                code="CONFIRM_NON_IDEMPOTENT_REQUIRED",
                message=(
                    "Reanudación bloqueada: se requiere confirmación explícita para pasos no idempotentes pendientes: "
                    f"{step_labels}."
                ),
                recoverable=True,
                context={"pending_non_idempotent_steps": [s.step_id for s in pending_non_idem]},
            )
            task.response_text = (
                "Reanudación bloqueada: los siguientes pasos pendientes no son idempotentes y requieren confirmación "
                f"explícita (`confirm_non_idempotent=True`): {step_labels}."
            )
            self._persist(task)
            return task

        if task.error is not None and task.error.code == "CONFIRM_NON_IDEMPOTENT_REQUIRED":
            task.error = None
        self._release_token(task.task_id)

        req = UserRequest(
            request_id=task.task_id,
            correlation_id=task.correlation_id,
            source=task.source,
            scope=task.scope,
            text=task.goal,
            mode=task.mode,
        )
        return self.run_mission(req, existing_task=task)

    def startup_reconcile(self, saved_tasks: list[TaskState]) -> list[dict[str, Any]]:
        for t in saved_tasks:
            self.session.tasks[t.task_id] = t
        report = reconcile_interrupted_tasks(saved_tasks)
        for t in saved_tasks:
            if t.status == TaskStatus.INTERRUPTED:
                self._persist(t)
        return report
