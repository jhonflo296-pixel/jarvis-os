# Reporte Técnico JARVIS v6.4 — Fluidez de Voz, Timbre Estable y Comprensión en Español

## Comparativa Antes vs Después (Mediciones en los 4 Escenarios)

| Escenario | Métrica | Antes (v6.3) | Después (v6.4) |
|---|---|---:|---:|
| 1. Conversación normal | Silencio de fin de turno / corte en pausa 450ms | `260 ms` / Sí cortaba | `720 ms (LOW)` / Esperando (`False`) |
| 2. Ruido / Tos / Altavoces | Cortes falsos por tos (de 5) / tope ganancia sala ruidosa | `5` / `3.8x` | `0` / `2.4x` |
| 3. Interrupción y corrección | Frames pre-roll primera palabra / orden reparada | `0` / N/A | `1` (`0.268 ms`) / `abre la carpeta Documentos` |
| 4. Reconexión | Handle con voz distinta rechazado / cruce y repetición bloqueados | No / No | Sí (`True`) / Sí (`True` / `True`) |

```json
{
  "normal_conversation": {
    "before": {
      "live_silence_ms": 260,
      "premature_cut_at_450ms_pause": true
    },
    "after": {
      "live_silence_ms": 720,
      "end_sensitivity": "LOW",
      "premature_cut_at_450ms_pause": false,
      "turn_eval_p95_ms": 0.011
    }
  },
  "background_noise_and_speakers": {
    "before": {
      "cough_false_cuts_of_5": 5,
      "ambient_gain_cap": 3.8
    },
    "after": {
      "cough_false_cuts_of_5": 0,
      "non_vocal_rejected": 5,
      "noisy_room_gain_cap": 2.4,
      "input_rms_vs_filtered_rms": [
        154.7,
        0.0
      ]
    }
  },
  "interruption_and_repair": {
    "before": {
      "first_frame_preroll_recovered": 0,
      "repair_effective_command": "desconocido"
    },
    "after": {
      "barge_in_gate_ms": 0.268,
      "first_frame_preroll_recovered": 1,
      "repair_effective_command": "abre la carpeta Documentos"
    }
  },
  "reconnection_and_single_voice": {
    "before": {
      "stale_handle_voice_mismatch_rejected": false,
      "overlap_prevented_on_live_return": false,
      "duplicate_phrase_blocked": false
    },
    "after": {
      "stale_handle_voice_mismatch_rejected": true,
      "overlap_prevented_on_live_return": true,
      "duplicate_phrase_blocked": true,
      "configured_fallback_voice": "Microsoft Sabina Desktop"
    }
  }
}
```