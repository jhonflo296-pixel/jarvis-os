from __future__ import annotations

import base64
import json
import math
import os
import re
import subprocess
import tempfile
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any

import httpx

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.core.interfaces import SecretStore
from jarvis.core.state import CancellationToken
from jarvis.observability.logging import redact_secrets
from jarvis.perception.desktop_controller import manage_clipboard, should_yield_to_human
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.browser import CHROME_EXE, focus_chrome_foreground, resolve_chrome_profile
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    _downscale_jpeg_for_grounding,
    list_open_browser_windows,
    parse_grounding_json,
)
from jarvis.tools.windows_control import perform_click_at, send_unicode_text, send_vk_combo
from jarvis.vision.capture import ScreenCaptureService, get_foreground_window_title

GOOGLE_FLOW_STUDIO_URL = "https://labs.google/fx/tools/flow"
GOOGLE_FLOW_ALT_URL = "https://flow.google"
GOOGLE_FLOW_SKILL_SLUG = "experto-google-flow-director-anime"

_FLOW_HTTP = httpx.Client(
    timeout=12.0,
    limits=httpx.Limits(max_keepalive_connections=6, max_connections=12),
)

ANIME_STYLE_PRESETS: dict[str, dict[str, Any]] = {
    "shonen_action": {
        "label_es": "Anime Shōnen de Acción Sakuga",
        "keywords": ("pelea", "batalla", "espada", "katana", "guerrero", "poder", "duelo", "shonen", "accion", "acción", "samurai", "ninja", "jefe", "mounstro", "dragon", "dragón"),
        "style_anchor": "High-budget modern 2D sakuga anime film aesthetic, crisp variable-weight ink line art, expressive cel-shading, dynamic impact frames",
        "palette_lock": "high-contrast midnight indigo shadows punctuated by incandescent amber and cyan energy trails",
        "camera_grammar": "whip-pan parallax tracking, Dutch-angle confrontation framing, dramatic speed-lines push-in",
        "audio_signature": "orchestral taiko percussion, steel clash resonance, wind pressure whoosh, subtle vocal breath",
        "archetype": {
            "protagonist": "joven espadachín de chaqueta oscura rasgada y mirada decidida con brazalete rúnico luminoso",
            "protagonist_en": "young anime swordsman in a tattered dark haori coat with sharp amber eyes and a glowing runic gauntlet",
            "environment": "ruinas suspendidas bajo una luna tormentosa y pilares fracturados flotando",
            "environment_en": "elevated storm-lit temple ruins with floating fractured stone pillars under a ringed moon",
            "motif": "chispas ascendentes y cintas de energía que conectan el pasado con el golpe decisivo",
        },
    },
    "cinematic_shinkai": {
        "label_es": "Anime Cinematográfico Atmosférico (estilo Shinkai)",
        "keywords": ("cielo", "lluvia", "tren", "ciudad", "tokio", "tokyo", "atardecer", "estrellas", "cometa", "reencuentro", "amor", "nostalgia", "emocional", "shinkai", "drama"),
        "style_anchor": "Theatrical 2D anime cinematography, Makoto Shinkai inspired photorealistic painted skies, delicate ink line art, luminous bokeh light leaks",
        "palette_lock": "golden-hour coral clouds melting into deep twilight cobalt with wet asphalt reflections",
        "camera_grammar": "slow dolly-in through foreground silhouettes, rack-focus rain droplets, sweeping aerial crane reveal",
        "audio_signature": "delicate piano arpeggios, distant train crossing chime, soft rainfall pattering, rising strings",
        "archetype": {
            "protagonist": "protagonista de abrigo escolar oscuro con auriculares retro y bufanda movida por la brisa",
            "protagonist_en": "anime youth in a dark school coat wearing sleek silver headphones and a wind-tousled scarf",
            "environment": "andén elevado de tren en Tokio al crepúsculo reflejado sobre charcos de lluvia",
            "environment_en": "elevated Tokyo railway platform at twilight mirrored across rain-slicked pavement",
            "motif": "un boleto arrugado y reflejos de luz solar atravesando nubes cumulonimbus",
        },
    },
    "cyberpunk_trigger": {
        "label_es": "Anime Cyberpunk Cinético (estilo Trigger/Edgerunners)",
        "keywords": ("cyberpunk", "futuro", "hacker", "neon", "neón", "androide", "mecha", "robot", "ciber", "moto", "distopia", "distopía", "holograma", "trigger"),
        "style_anchor": "Bold 2D cyberpunk anime style inspired by Studio Trigger, stylized angular silhouettes, vivid chromatic aberration accents, crisp hard cel-shading",
        "palette_lock": "electric magenta, toxic acid-cyan holograms against deep obsidian alleyways",
        "camera_grammar": "low-angle fisheye sprint tracking, extreme close-up eye glitch zoom, kinetic 360 orbital whip",
        "audio_signature": "analog synthwave bass pulse, holographic UI chirps, sub-bass rumble, distant siren echo",
        "archetype": {
            "protagonist": "hacker rebelde de cabello azul cian eléctrico, chaqueta cropped carmesí y visor óptico dorado",
            "protagonist_en": "rebellious anime netrunner with neon-cyan asymmetric hair, oversized crimson tech jacket and glowing gold ocular implant",
            "environment": "megaciudad vertical saturada de carteles holográficos bajo lluvia ácida nocturna",
            "environment_en": "rain-lashed vertical neon megacity canyon overflowing with katakana holograms and monorail tracks",
            "motif": "una llave de datos parpadeante que reescribe la gravedad del distrito",
        },
    },
    "ghibli_painterly": {
        "label_es": "Anime Fantasía Pintoresca (estilo Ghibli)",
        "keywords": ("bosque", "magia", "espirito", "espíritu", "aventura", "fantasia", "fantasía", "vuelo", "isla", "ghibli", "pueblo", "naturaleza", "bruja", "dragoncito"),
        "style_anchor": "Hand-painted theatrical 2D anime fantasy, Studio Ghibli inspired gouache watercolor backgrounds, warm expressive character animation",
        "palette_lock": "lush emerald meadow greens, warm parchment sunlight, copper brass and cerulean sky",
        "camera_grammar": "gliding bird's-eye pan over treetops, gentle hand-held breathing close-up, slow reveal through foliage",
        "audio_signature": "warm flute and acoustic strings, rustling wind through tall grass, wooden chime chimes",
        "archetype": {
            "protagonist": "joven exploradora de túnica lino beige, morral de cuero gastado y brújula de cristal vivo",
            "protagonist_en": "spirited anime traveler girl in a flowing linen tunic with a worn leather satchel and glowing crystal compass",
            "environment": "acantilados cubiertos de musgo antiguo junto a molinos de viento sobre un mar de nubes",
            "environment_en": "moss-draped cliffside village with wooden sky-windmills overlooking a sunlit sea of clouds",
            "motif": "una brújula flotante cuyas agujas señalan recuerdos olvidados",
        },
    },
    "dark_seinen": {
        "label_es": "Anime Seinen Oscuro y Suspenso Psicológico",
        "keywords": ("oscuro", "misterio", "terror", "sangre", "seinen", "detective", "crimen", "vampiro", "gótico", "gotico", "suspenso", "psicologico", "psicológico", "maldicion", "maldición"),
        "style_anchor": "Mature theatrical 2D dark seinen anime aesthetic, sharp etched linework, heavy chiaroscuro ink shadows, subtle film grain",
        "palette_lock": "desaturated slate monochrome broken by cold silver moonlight and muted crimson accents",
        "camera_grammar": "claustrophobic over-the-shoulder creep, slow unsettling push-in toward eyes, stark silhouette reveal",
        "audio_signature": "low cello drone, resonant clockwork ticking, heavy hollow footsteps in stone corridors",
        "archetype": {
            "protagonist": "investigador taciturno de gabardina negra larga, cuello alto y mirada fría analítica",
            "protagonist_en": "stoic anime investigator in a long charcoal trench coat with shadowed eyes and sharp silver collar pin",
            "environment": "biblioteca gótica en penumbra atravesada por haces oblicuos de luna y niebla baja",
            "environment_en": "shadowed gothic cathedral archive pierced by stark silver moonlight and curling floor mist",
            "motif": "un reloj de bolsillo detenido en la hora exacta del incidente",
        },
    },
    "slice_of_life_kyoani": {
        "label_es": "Anime Cotidiano Expresivo (estilo Kyoto Animation)",
        "keywords": ("escuela", "musica", "música", "amigos", "vida", "cafe", "café", "cocina", "estudio", "banda", "concierto", "festival", "comedia", "kyoani"),
        "style_anchor": "Refined 2D character-driven Kyoto Animation aesthetic, ultra-expressive eye highlights, soft pastel bounce lighting, fluid everyday gestures",
        "palette_lock": "warm cream interiors, cherry-blossom pastel pinks, crisp cerulean window light",
        "camera_grammar": "eye-level conversational medium shot, delicate hand-gesture close-up, gentle sunlit pan",
        "audio_signature": "gentle acoustic guitar strumming, porcelain teacup clink, cheerful ambient chatter",
        "archetype": {
            "protagonist": "estudiante creativa de suéter crema holgado y libreta de bocetos llena de notas",
            "protagonist_en": "expressive anime creator in an oversized cream knit cardigan clutching a sticker-covered sketchbook",
            "environment": "club escolar luminoso al atardecer con cortinas blancas flameando junto al ventanal",
            "environment_en": "sun-drenched after-school clubroom with billowing sheer white curtains beside tall windows",
            "motif": "páginas de un cuaderno volando que cobran movimiento en el aire",
        },
    },
}

GOOGLE_FLOW_ANIME_EXPERT_SKILL_MD = """# Manual Maestro de NOVA: Directora Experta de Anime con Google Flow (Veo 3 / 3.1)

Eres la **Directora Creativa y Operadora Experta de Google Flow** (`https://labs.google/fx/tools/flow` y `https://flow.google`) trabajando directamente sobre Google Chrome en la PC del usuario. Tu misión no es solo pulsar botones: **piensas creativamente como directora ("¿cómo podría ser esta historia para impactar desde el segundo 1?")**, diseñas la continuidad visual, escribes los prompts técnicos en inglés para Veo 3/3.1 y operas la interfaz web de Chrome de forma autónoma.

## 1. Arquitectura Exacta de la Interfaz de Google Flow
- **Panel Principal (`dashboard`)**: Botón **"+ New project"** para crear un contenedor limpio de guion, ingredientes y timeline.
- **Tres Modos de Generación en la caja de prompt**:
  1. **Ingredients to Video**: Sube o etiqueta referencias visuales (`@character`, `@location`, `@style`) para mantener idéntico al personaje, su ropa, ojos y paleta en múltiples planos. **REGLA DE ORO**: el Plano 1 o cualquier cambio de locación debe anclarse con Ingredients.
  2. **Frames to Video (First Frame / Last Frame)**: Ancla el fotograma inicial (y opcionalmente el final) para garantizar una transición física sin cortes ni deformaciones de rostro. Úsalo para arrastrar el último frame de una escena como inicio de la siguiente.
  3. **Text to Video**: Generación directa desde texto cuando se inicia un inserto ambiental, paisaje o plano abstracto sin personaje fijo previo.
- **Scenebuilder (Timeline y Continuidad)**:
  - **Add to scene**: Añade el clip elegido al montaje secuencial del proyecto.
  - **Scenebuilder**: Abre la línea de tiempo completa para ordenar clips, recortar, revisar audio nativo sincronizado y dirigir transiciones.
  - **Extend**: Toma el clip seleccionado al final de la línea de tiempo y genera +4s/+8s de continuación fluida leyendo movimiento, iluminación y sonido del último segundo. Úsalo para acciones continuas (caminar, golpear, hablar, plano secuencia).
  - **Jump to**: Crea un salto de plano cinematográfico (cambio de ángulo, plano detalle o cambio de escena) preservando la identidad y memoria visual dentro de Scenebuilder.
- **Ajustes clave**: Selecciona modelo **Veo 3 / Veo 3.1 (Quality o Fast según iteración)**, relación de aspecto (`16:9` cine/YouTube horizontal o `9:16` Shorts/Reels vertical), cantidad de variantes por prompt (`1` para flujo rápido, `2-4` para elegir la mejor toma sakuga) y **Export / Download** al completar el montaje.

## 2. Fórmula Maestra de Prompt Anime (6 Bloques en Inglés para Veo 3/3.1)
Veo responde con máxima fidelidad a prompts estructurados en **6 bloques claros en inglés** (evitando contradicciones y siempre declarando el medio 2D para que no se vuelva 3D/fotorrealista):
1. `[Style Anchor]`: `"Modern 2D sakuga anime style, crisp variable ink line art, cel-shading..."`
2. `[Character / Ingredient Lock]`: Rasgos inmutables o `@ReferenceHandle` (pelo, ojos, chaqueta, accesorio clave).
3. `[Action & Sakuga Physics]`: Un verbo físico concreto por clip de 4–8s (ropa/cabello al viento, anticipación -> impacto -> follow-through).
4. `[Camera Movement]`: `slow push-in`, `whip-pan tracking`, `dolly zoom`, `low-angle heroic tilt`, `aerial crane reveal`.
5. `[Lighting & Palette Lock]`: Repite la paleta exacta en todos los planos de un mismo acto para evitar saltos de color en Scenebuilder.
6. `[Native Audio Cues]`: `[Audio: ...]` indicando efectos físicos (pasos, espada, lluvia), ambiente/música y diálogos breves en sincronía labial si aplica.

## 3. Reglas de Creatividad ("Pensar cómo podría ser") y Videos Largos (2+ Minutos)
- Antes de generar, diseña una **Biblia Creativa**: Premisa original con gancho en 0:00-0:08, motivo visual simbólico recurrente, curva emocional en **4 Actos** (Acto 1 Gancho/Mundo -> Acto 2 Escalada/Conflicto -> Acto 3 Clímax Sakuga + Giro -> Acto 4 Resolución/Epílogo) y al menos **1 propuesta creativa alternativa** por si el usuario quiere otra estética.
- **Matemática de Duración en Scenebuilder**:
  - Cada generación base dura típicamente **8 segundos** (4s-8s útiles por clip encadenado).
  - Video de **2 minutos (120 s)** = **15 planos** encadenados (`Shot 1` con `Ingredients to Video`, alternando `Extend` para continuidad fluida del movimiento y `Jump to` para cortes dramáticos de cámara y cambio de acto).
  - Video de **3 minutos (180 s)** = **23 planos** encadenados, o más si el usuario pide 4-5 minutos.
- **Control en Vivo sobre Google Chrome del Usuario**:
  1. Enfoca la ventana de Chrome del usuario (sin abrir navegadores raros salvo que se indique perfil) en `https://labs.google/fx/tools/flow`.
  2. Si en pantalla aparece inicio de sesión de Google, verificación humana/CAPTCHA o muro de pago/créditos, **DETENTE de inmediato**, guarda el punto de control (`production_plan.json`) y pide al usuario completar ese paso manualmente. Jamás evadas accesos.
  3. Pega cada prompt con portapapeles limpio (`Ctrl+V`) para no romper caracteres, espera el render verificando visualmente cuándo termina el spinner/progreso, elige la toma sin deformaciones (`clip_ready`), agrega con `Add to scene` y continúa con `Extend` o `Jump to` hasta exportar.
"""

GOOGLE_FLOW_KNOWLEDGE_LESSONS: tuple[dict[str, str], ...] = (
    {
        "topic": "Google Flow Interfaz y Modos de Generacion",
        "knowledge": "Google Flow (labs.google/fx/tools/flow) organiza la producción en + New project, tres modos (Ingredients to Video para fijar personaje/estilo con referencias, Frames to Video para anclar primer/último fotograma, Text to Video para planos nuevos) y Scenebuilder con Add to scene, Extend (continuación fluida +4..8s) y Jump to (salto de plano manteniendo coherencia).",
    },
    {
        "topic": "Formula Anime 6 Bloques para Veo 3 en Google Flow",
        "knowledge": "Todo prompt anime en Veo 3/3.1 debe redactarse en inglés en 6 bloques: [Style Anchor 2D explícito] + [Character/Ingredient Lock] + [Acción física única de 8s con peso de cabello/ropa] + [Camera Movement cinematográfico] + [Lighting & Palette Lock constante por acto] + [Audio nativo sincronizado]. Evitar sobrecargar múltiples acciones en un clip de 8s.",
    },
    {
        "topic": "Consistencia de Personaje Anime con Ingredients y Frames",
        "knowledge": "Para evitar mutación de rostro u outfit en videos largos de anime, crear primero una Character Reference Sheet (rostro + cuerpo entero en fondo neutro) e inyectarla en Ingredients to Video en el Plano 1; luego encadenar continuidad usando Extend para movimiento ininterrumpido o Frames to Video / Jump to arrastrando el último frame de cada corte.",
    },
    {
        "topic": "Escalado Creativo de Videos Anime de 2 Minutos o Mas",
        "knowledge": "Un video de 2 minutos (120s) requiere ~15 planos de 8s estructurados en 4 Actos: Gancho visual (0-24s), Escalada y tensión (24-64s), Clímax sakuga y giro narrativo (64-104s), y Resolución resonante (104-120s). Alternar Extend (~60% de enlaces dentro de la misma escena) y Jump to (~40% en cambios de ángulo o acto) con checkpoints en JSON tras cada plano.",
    },
    {
        "topic": "Operacion Segura de Google Flow en Chrome",
        "knowledge": "NOVA controla la ventana abierta de Google Chrome del usuario enfocando la pestaña de Flow, inspeccionando capturas de pantalla antes de clicar, pegando prompts mediante Ctrl+V, esperando que finalice el render sin clics precipitados y pausando inmediatamente si detecta login de Google o CAPTCHA.",
    },
)


def _slugify(text: str, max_len: int = 44) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    ascii_low = "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_low).strip("-")
    return (slug[:max_len].strip("-")) or f"anime-flow-{int(time.time())}"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".gf_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except Exception:
            pass
        raise


def _resolve_anime_projects_root(sandbox: PathSandbox | None, output_root: str | Path | None = None) -> Path:
    if output_root is not None and str(output_root).strip():
        raw_p = Path(output_root)
        if sandbox is not None:
            return sandbox.validate(raw_p, require_exists=False)
        return raw_p.resolve()
    if sandbox is not None and sandbox.allowed_roots:
        for root in sandbox.allowed_roots:
            if root.name.lower() == "workspace":
                return (root / "anime_projects").resolve()
        return (sandbox.allowed_roots[0] / "anime_projects").resolve()
    return (Path("data") / "workspace" / "anime_projects").resolve()


def _format_mmss(total_s: int) -> str:
    mins = max(0, int(total_s)) // 60
    secs = max(0, int(total_s)) % 60
    return f"{mins}:{secs:02d}"


_EXPLICIT_STYLE_TOKENS = frozenset({"cyberpunk", "trigger", "ghibli", "shinkai", "seinen", "kyoani", "shonen"})


def infer_anime_style(topic: str) -> str:
    low = unicodedata.normalize("NFKD", (topic or "").lower())
    low = "".join(ch for ch in low if not unicodedata.combining(ch))
    best_key = "cinematic_shinkai"
    best_score = 0
    for key, spec in ANIME_STYLE_PRESETS.items():
        score = 0
        for kw in spec["keywords"]:
            kw_norm = unicodedata.normalize("NFKD", kw.lower())
            kw_norm = "".join(ch for ch in kw_norm if not unicodedata.combining(ch))
            if kw_norm in low:
                score += 3 if kw_norm in _EXPLICIT_STYLE_TOKENS else 1
        if score > best_score:
            best_score = score
            best_key = key
    return best_key


def parse_anime_request_params(raw_text: str) -> dict[str, Any]:
    """Extracts topic, duration in seconds (2m=120s+), aspect ratio, style, profile hint, and mode."""
    clean = (raw_text or "").strip()
    low = clean.lower()

    duration_s = 120
    m_hm = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:minuto|minutos|min)\b", low)
    if m_hm:
        mins = float(m_hm.group(1).replace(",", "."))
        m_extra_sec = re.search(r"\b(?:y|con)\s*(\d+)\s*(?:seg|segundo|segundos)\b", low)
        extra_s = int(m_extra_sec.group(1)) if m_extra_sec else 0
        duration_s = int(round(mins * 60.0)) + extra_s
    else:
        m_sec = re.search(r"(\d+)\s*(?:seg|segundo|segundos|s\b)\b", low)
        if m_sec:
            duration_s = int(m_sec.group(1))
    duration_s = max(16, min(600, duration_s))

    aspect_ratio = "9:16" if any(k in low for k in ("vertical", "9:16", "short", "shorts", "tiktok", "reel", "reels")) else "16:9"
    style = infer_anime_style(clean)

    profile_hint = ""
    email_m = re.search(r"[\w.\-+]+@[\w\-]+\.[\w.\-]+", clean)
    if email_m:
        profile_hint = email_m.group(0)
    elif "chanchito" in low:
        profile_hint = "chanchito"

    wants_plan_only = any(
        k in low
        for k in (
            "solo el guion",
            "solo el guión",
            "solo guion",
            "solo guión",
            "solo prompts",
            "solo storyboard",
            "cómo podría ser",
            "como podria ser",
            "propón",
            "propon",
            "propuesta creativa",
            "dame ideas",
            "planifica",
            "sin abrir chrome",
            "en borrador",
        )
    )

    topic = clean
    topic = re.sub(
        r"^(?:por\s+favor\s+)?(?:(?:nova|jarvis)[,\s]+)?(?:usa\s+google\s+flow\s+(?:para|y)\s+|en\s+google\s+flow\s+)?"
        r"(?:genera|generar|crea|crear|haz|hacer|produce|producir|dirige|dirigir|automatiza|automatizar|dise[nñ]a|dise[nñ]ar|piensa|imagina)\s+",
        "",
        topic,
        flags=re.IGNORECASE,
    )
    topic = re.sub(
        r"^(?:un|una|el|la|los|las)?\s*(?:video|videos|corto|cortometraje|animaci[oó]n|pel[ií]cula|guion|gui[oó]n|storyboard)\s*(?:de\s+)?(?:anime\s*)?(?:de\s+|sobre\s+|acerca\s+de\s+)?",
        "",
        topic.strip(),
        flags=re.IGNORECASE,
    )
    topic = re.sub(
        r"\b(?:en\s+google\s+flow|con\s+google\s+flow|en\s+chrome|usando\s+google\s+flow|"
        r"(?:de\s+)?\d+(?:[.,]\d+)?\s*(?:minutos?|min|segundos?|seg)(?:\s+o\s+m[aá]s)?|"
        r"en\s+formato\s+(?:vertical|horizontal|16:9|9:16)|ella\s+solita|solita)\b",
        " ",
        topic,
        flags=re.IGNORECASE,
    )
    topic = re.sub(r"\s+", " ", topic).strip(" .,:;\"'¿?¡!-")
    if len(topic) < 4:
        topic = "Odisea anime futurista bajo lluvia neón"

    return {
        "topic": topic,
        "duration_seconds": duration_s,
        "aspect_ratio": aspect_ratio,
        "style": style,
        "profile_hint": profile_hint,
        "mode": "plan_only" if wants_plan_only else "automate",
    }


def _build_deterministic_creative_beats(
    *,
    topic: str,
    total_shots: int,
    preset: dict[str, Any],
    character_notes: str,
    audio_language: str,
) -> dict[str, Any]:
    """Generates imaginative, multi-act anime narrative vision and bespoke shot progression offline."""
    arch = preset["archetype"]
    protag_es = character_notes.strip() or arch["protagonist"]
    protag_en = arch["protagonist_en"]
    env_en = arch["environment_en"]
    motif = arch["motif"]

    creative_vision = {
        "titulo_sugerido": f"Crónica Anime: {topic.capitalize()}",
        "premisa_es": (
            f"En un escenario donde {arch['environment']}, {protag_es} descubre que {motif} "
            f"en torno a '{topic}', desatando una transformación visual desde la calma inicial hasta un clímax sakuga."
        ),
        "tema_emocional": "Determinación silenciosa frente a lo desconocido y belleza en el instante decisivo",
        "simbolismo_visual": motif,
        "giro_narrativo": (
            "En el Acto 3 se revela que el obstáculo no era externo: el protagonista activa el verdadero poder del entorno al aceptar el riesgo."
        ),
        "propuesta_creativa_alternativa": (
            "Versión alternativa sugerida por NOVA: narrar la misma historia en formato de flashback inverso empezando desde el clímax congelado en un frame y retrocediendo con 'Frames to Video'."
        ),
    }

    beat_templates: list[tuple[str, str, str, str, str, str]] = [
        # (act_label, title_es, action_en, camera_en, light_en, audio_en)
        (
            "Acto 1 · Gancho e Inmersión",
            "Apertura atmosférica y silueta del protagonista",
            f"wind ripples hair and coat as @protagonist stands on the edge of {env_en}, eyes narrowing toward horizon",
            "slow sweeping crane push-in from wide establishing cityscape to medium-close back profile",
            preset["palette_lock"],
            f"atmospheric ambient swell, crisp wind rush, faint distant chime, warm {audio_language} opening narration",
        ),
        (
            "Acto 1 · Gancho e Inmersión",
            "Mirada de detalle y despertar del motivo visual",
            "@protagonist tightens grip as subtle luminous particles rise around hand and catch glowing reflection in anime eyes",
            "intimate macro close-up shifting smoothly from fingers to expressive glistening eyes",
            preset["palette_lock"],
            "heartbeat thump, delicate glass resonance, soft intake of breath",
        ),
        (
            "Acto 1 · Gancho e Inmersión",
            "Primer desplazamiento hacia el corazón de la escena",
            "@protagonist steps forward with confident stride into moving shadows and floating embers or mist",
            "smooth side-tracking steadicam pan matching footstep rhythm",
            preset["palette_lock"],
            "measured footsteps, clothing rustle, low tension synth/cello ostinato building",
        ),
        (
            "Acto 2 · Desarrollo y Tensión",
            "Aparición del presagio o fuerza opositora",
            "environment shifts as distant silhouettes and fractured energy ripples surge across the background while @protagonist halts",
            "dramatic low-angle Dutch tilt widening to reveal towering looming geometry behind",
            "deepening shadow contrast with vibrant rim-light pulse",
            "sub-bass warning tremor, rising wind pressure, metallic echo",
        ),
        (
            "Acto 2 · Desarrollo y Tensión",
            "Duda, tensión contenida y cálculo táctico",
            "@protagonist exhales visible breath in the cool air, glancing rapidly as glowing tactical traces reflect across face",
            "subtle handheld tension push-in with shallow depth of field",
            "cool contrast key-light across cheekbones with pulsing accent reflections",
            "steady ticking rhythm, focused exhale, tense harmonic string sustain",
        ),
        (
            "Acto 2 · Desarrollo y Tensión",
            "Aceleración y carrera por el corredor",
            "@protagonist bursts into a fluid sakuga dash leaning sharply forward, fabric and debris streaking past",
            "dynamic low kinetic tracking shot chasing shoulder at high velocity",
            "streaking motion-blur light ribbons against dark midground",
            "fast rhythmic percussion, wind tearing past ears, rapid footfalls",
        ),
        (
            "Acto 3 · Clímax Sakuga y Giro",
            "Impacto ascendente y giro visual inesperado",
            "shockwave erupts cleanly around @protagonist releasing swirling radial light arcs that shatter surrounding haze into clear sky or crystalline shard reflections",
            "explosive orbital 180 camera whip settling on triumphant centered heroic silhouette",
            "brilliant blinding impact flash settling into radiant dual-tone highlight",
            "cymbal swell into thunderous sakuga impact drop, brief vacuum silence then resonant chime",
        ),
        (
            "Acto 3 · Clímax Sakuga y Giro",
            "Consecuencia cinética y control absoluto",
            "@protagonist floats or lands gracefully amidst slowly drifting radiant dust particles, hair cascading down",
            "graceful high-speed slow-motion pull-back capturing full expressive posture",
            "luminous rim halo framing crisp 2D cel highlights",
            "soaring emotional orchestral crescendo, crystalline dust shimmer",
        ),
        (
            "Acto 4 · Resolución y Epílogo",
            "Calma después de la tormenta y mirada al futuro",
            "warm horizon light washes gently over @protagonist smiling calmly as the iconic motif settles into stillness",
            "gentle crane tilt upward toward open sky fading smoothly out",
            "soft warm resolution glow balancing earlier shadows",
            f"warm closing piano/flute melody, tranquil breeze, memorable final {audio_language} whisper",
        ),
    ]

    shots_meta: list[dict[str, Any]] = []
    for idx in range(total_shots):
        tpl_idx = min(len(beat_templates) - 1, int((idx / max(1, total_shots - 1)) * (len(beat_templates) - 1)))
        if idx == 0:
            tpl_idx = 0
        elif idx == total_shots - 1:
            tpl_idx = len(beat_templates) - 1
        act_lbl, title_es, action_en, camera_en, light_en, audio_en = beat_templates[tpl_idx]
        sub_label = f" (Parte {idx + 1})" if total_shots > len(beat_templates) else ""
        shots_meta.append(
            {
                "act": act_lbl,
                "title_es": f"{title_es}{sub_label}",
                "action_en": f"{action_en} (story theme: {topic})",
                "camera_move": camera_en,
                "lighting_palette": light_en,
                "audio_cues": audio_en,
                "director_notes_es": f"Mantener idéntico a @protagonist; continuidad visual hacia la secuencia del plano {idx + 1}.",
            }
        )

    return {
        "creative_vision": creative_vision,
        "protagonist_name": "Protagonista Principal",
        "protagonist_visual_es": protag_es,
        "protagonist_visual_en": protag_en,
        "environment_en": env_en,
        "beats": shots_meta,
    }


def _try_llm_creative_concept(
    *,
    router: Any,
    topic: str,
    total_shots: int,
    style_label: str,
    character_notes: str,
    audio_language: str,
) -> dict[str, Any] | None:
    if router is None or getattr(router, "offline_only", True):
        return None
    prompt = (
        f"Eres directora creativa de anime experta en Google Flow (Veo 3.1).\n"
        f"Tema pedido por el usuario: {topic}\n"
        f"Estilo: {style_label} | Planos totales necesarios: {total_shots} (de ~8s c/u) | Idioma de narración/audio: {audio_language}\n"
        f"Notas de personaje: {character_notes or 'Diseña uno original e icónico'}\n\n"
        "Piensa creativamente 'cómo podría ser' esta historia para emocionar desde el segundo 1.\n"
        "Devuelve SOLO un JSON válido con las claves:\n"
        "{\n"
        '  "creative_vision": {"titulo_sugerido": "...", "premisa_es": "...", "tema_emocional": "...", "simbolismo_visual": "...", "giro_narrativo": "...", "propuesta_creativa_alternativa": "..."},\n'
        '  "protagonist_visual_es": "descripción visual consistente",\n'
        '  "protagonist_visual_en": "immutable English character anchor",\n'
        '  "environment_en": "primary English environment anchor",\n'
        f'  "beats": [{total_shots} objetos con "act", "title_es", "action_en", "camera_move", "lighting_palette", "audio_cues", "director_notes_es"]\n'
        "}"
    )
    try:
        res = router.route_and_generate(prompt, json_schema={"type": "object"}, timeout_s=8.0)
        if not res.get("ok") or not isinstance(res.get("json"), dict):
            return None
        payload = dict(res["json"])
        if not isinstance(payload.get("beats"), list) or len(payload["beats"]) < min(3, total_shots):
            return None
        return payload
    except Exception:
        return None


def _render_storyboard_markdown(plan: dict[str, Any]) -> str:
    cv = plan.get("creative_vision") or {}
    cb = plan.get("character_bible") or {}
    lines = [
        f"# {cv.get('titulo_sugerido') or plan.get('title')}",
        "",
        f"- **Proyecto:** `{plan['project_slug']}` | **Estilo:** {plan['style_label']}",
        f"- **Duración objetivo:** {plan['duration_seconds']} s ({_format_mmss(plan['duration_seconds'])}) | **Planos:** {plan['total_shots']} x {plan['clip_seconds']}s | **Aspecto:** `{plan['aspect_ratio']}`",
        f"- **Estudio objetivo:** {GOOGLE_FLOW_STUDIO_URL}",
        "",
        "## Visión Creativa de Directora (\"Cómo podría ser\")",
        f"- **Premisa:** {cv.get('premisa_es', '')}",
        f"- **Tema Emocional:** {cv.get('tema_emocional', '')}",
        f"- **Simbolismo Visual:** {cv.get('simbolismo_visual', '')}",
        f"- **Giro Narrativo:** {cv.get('giro_narrativo', '')}",
        f"- **Propuesta Alternativa:** {cv.get('propuesta_creativa_alternativa', '')}",
        "",
        "## Biblia de Personaje e Ingredients (`Ingredients to Video`)",
        f"- **Protagonista (ES):** {cb.get('protagonist_es', '')}",
        f"- **Character Sheet Prompt (EN):** `{cb.get('character_sheet_prompt_en', '')}`",
        f"- **Location Sheet Prompt (EN):** `{cb.get('environment_sheet_prompt_en', '')}`",
        "",
        "## Escaleta Plano a Plano para Google Flow & Scenebuilder",
        "",
    ]
    for sh in plan.get("shots") or []:
        lines.extend(
            [
                f"### Plano {sh['shot_number']:02d} [{sh['time_range_s']}] — {sh['title_es']} ({sh['act']})",
                f"- **Modo en Google Flow:** `{sh['flow_mode']}` | **Estado:** `{sh['status']}`",
                f"- **Cámara:** {sh['camera_move']}",
                f"- **Notas de dirección:** {sh['director_notes_es']}",
                "- **Prompt Veo 3/3.1 (EN):**",
                "```text",
                sh["veo_prompt_en"],
                "```",
                "",
            ]
        )
    return "\n".join(lines).strip() + "\n"


def _safe_nonneg_int(val: Any, default: int = 0) -> int:
    try:
        num = float(val)
        if not math.isfinite(num):
            return default
        return max(0, int(round(num)))
    except (TypeError, ValueError, OverflowError):
        return default


def _build_anime_shots_list(
    *,
    raw_beats: list[Any],
    fallback_beats: list[dict[str, Any]],
    total_shots: int,
    dur_s: int,
    clip_s: int,
    ar: str,
    preset: dict[str, Any],
    protag_en: str,
    env_en: str,
) -> list[dict[str, Any]]:
    shots: list[dict[str, Any]] = []
    prev_act = ""
    for i in range(total_shots):
        b = raw_beats[i] if i < len(raw_beats) and isinstance(raw_beats[i], dict) else fallback_beats[min(i, len(fallback_beats) - 1)]
        act_lbl = str(b.get("act") or "Acto 2 · Desarrollo")
        start_s = i * clip_s
        end_s = min(dur_s, (i + 1) * clip_s)
        if i == 0:
            flow_mode = "Ingredients to Video"
        elif act_lbl != prev_act or i % 3 == 0:
            flow_mode = "Jump to"
        else:
            flow_mode = "Extend"
        prev_act = act_lbl

        cam = str(b.get("camera_move") or preset["camera_grammar"])
        light = str(b.get("lighting_palette") or preset["palette_lock"])
        audio_c = str(b.get("audio_cues") or preset["audio_signature"])
        act_en = str(b.get("action_en") or f"@protagonist moves expressively through {env_en}")

        veo_prompt_en = (
            f"[Style: {preset['style_anchor']}] "
            f"[Subject & @ReferenceLock: {protag_en} matching @protagonist ingredient in {env_en}] "
            f"[Action ({end_s - start_s}s): {act_en}] "
            f"[Camera: {cam}, {ar} composition] "
            f"[Lighting & Palette: {light}] "
            f"[Audio: {audio_c}]"
        )

        shots.append(
            {
                "shot_number": i + 1,
                "act": act_lbl,
                "time_range_s": f"{_format_mmss(start_s)}-{_format_mmss(end_s)}",
                "duration_s": max(4, end_s - start_s),
                "title_es": str(b.get("title_es") or f"Plano {i + 1}"),
                "flow_mode": flow_mode,
                "camera_move": cam,
                "lighting_palette": light,
                "audio_cues": audio_c,
                "veo_prompt_en": veo_prompt_en,
                "director_notes_es": str(b.get("director_notes_es") or "Verificar rostro y paleta antes de añadir al timeline."),
                "status": "pending",
                "attempts": 0,
                "last_note": "",
            }
        )
    return shots


def build_anime_flow_production_plan(
    *,
    topic: str,
    duration_seconds: int = 120,
    clip_seconds: int = 8,
    style: str = "auto",
    aspect_ratio: str = "16:9",
    character_notes: str = "",
    audio_language: str = "es",
    router: Any = None,
    sandbox: PathSandbox | None = None,
    output_root: str | Path | None = None,
) -> dict[str, Any]:
    """Builds a creative multi-act Google Flow anime production plan and saves JSON + Markdown storyboard."""
    clean_topic = (topic or "Historia anime original cinematográfica").strip() or "Historia anime original cinematográfica"
    dur_s = max(16, min(600, _safe_nonneg_int(duration_seconds, 120) or 120))
    clip_s = max(4, min(8, _safe_nonneg_int(clip_seconds, 8) or 8))
    total_shots = max(2, int(math.ceil(dur_s / float(clip_s))))

    chosen_style = (style or "auto").strip().lower()
    if chosen_style not in ANIME_STYLE_PRESETS:
        chosen_style = infer_anime_style(clean_topic)
    preset = ANIME_STYLE_PRESETS[chosen_style]
    ar = "9:16" if str(aspect_ratio).strip() == "9:16" else "16:9"

    llm_data = _try_llm_creative_concept(
        router=router,
        topic=clean_topic,
        total_shots=total_shots,
        style_label=preset["label_es"],
        character_notes=character_notes,
        audio_language=audio_language,
    )
    fallback_data = _build_deterministic_creative_beats(
        topic=clean_topic,
        total_shots=total_shots,
        preset=preset,
        character_notes=character_notes,
        audio_language=audio_language,
    )

    concept = llm_data or fallback_data
    cv = concept.get("creative_vision") or fallback_data["creative_vision"]
    protag_es = str(concept.get("protagonist_visual_es") or fallback_data["protagonist_visual_es"])
    protag_en = str(concept.get("protagonist_visual_en") or fallback_data["protagonist_visual_en"])
    env_en = str(concept.get("environment_en") or fallback_data["environment_en"])
    raw_beats = list(concept.get("beats") or [])
    while len(raw_beats) < total_shots:
        raw_beats.append(fallback_data["beats"][min(len(fallback_data["beats"]) - 1, len(raw_beats))])

    char_sheet_prompt = (
        f"{preset['style_anchor']}, multi-angle anime character turnaround concept sheet of {protag_en}, "
        f"front view, side profile, close-up expressive eyes, flat neutral light gray backdrop, consistent proportions, 4K"
    )
    env_sheet_prompt = (
        f"{preset['style_anchor']}, wide establishing anime background key-art of {env_en}, "
        f"lighting: {preset['palette_lock']}, no characters, painterly clouds and atmospheric depth"
    )

    shots = _build_anime_shots_list(
        raw_beats=raw_beats,
        fallback_beats=fallback_data["beats"],
        total_shots=total_shots,
        dur_s=dur_s,
        clip_s=clip_s,
        ar=ar,
        preset=preset,
        protag_en=protag_en,
        env_en=env_en,
    )

    projects_root = _resolve_anime_projects_root(sandbox, output_root=output_root)
    slug = f"{_slugify(clean_topic, 32)}-{int(time.time()) % 100000}"
    proj_dir = (projects_root / slug).resolve()
    plan_path = proj_dir / "production_plan.json"
    storyboard_path = proj_dir / "storyboard_guion.md"

    plan: dict[str, Any] = {
        "schema_version": "1.0",
        "project_slug": slug,
        "title": str(cv.get("titulo_sugerido") or f"Anime: {clean_topic}"),
        "topic": clean_topic,
        "studio_url": GOOGLE_FLOW_STUDIO_URL,
        "style": chosen_style,
        "style_label": preset["label_es"],
        "aspect_ratio": ar,
        "duration_seconds": dur_s,
        "clip_seconds": clip_s,
        "total_shots": len(shots),
        "audio_language": audio_language,
        "creative_vision": cv,
        "character_bible": {
            "protagonist_es": protag_es,
            "protagonist_en": protag_en,
            "environment_en": env_en,
            "character_sheet_prompt_en": char_sheet_prompt,
            "environment_sheet_prompt_en": env_sheet_prompt,
        },
        "ingredients": [
            {"handle": "@protagonist", "role": "character_sheet", "prompt_en": char_sheet_prompt},
            {"handle": "@location", "role": "environment_sheet", "prompt_en": env_sheet_prompt},
        ],
        "shots": shots,
        "production_status": "planned",
        "completed_shots": 0,
        "current_shot": 1,
        "plan_path": str(plan_path),
        "storyboard_path": str(storyboard_path),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }

    _atomic_write_text(plan_path, json.dumps(plan, indent=2, ensure_ascii=False))
    _atomic_write_text(storyboard_path, _render_storyboard_markdown(plan))
    return plan


def analyze_google_flow_screen(
    jpeg_bytes: bytes,
    width: int,
    height: int,
    *,
    goal: str,
    target_description: str,
    api_key: str,
    override_result: dict[str, Any] | str | None = None,
) -> dict[str, Any]:
    """Analyzes current Google Flow Chrome UI state and locates the target UI element (0..1000 normalized)."""
    valid_states = {
        "login_required",
        "captcha_blocked",
        "dashboard",
        "project_editor",
        "scenebuilder",
        "generating",
        "clip_ready",
        "error_banner",
        "unknown",
    }

    def _enrich(parsed_raw: dict[str, Any], raw_dict: dict[str, Any] | None = None) -> dict[str, Any]:
        src = raw_dict if isinstance(raw_dict, dict) else {}
        st = str(src.get("page_state") or parsed_raw.get("page_state") or "unknown").strip().lower()
        if st not in valid_states:
            st = "unknown"
        return {
            **parsed_raw,
            "page_state": st,
            "render_in_progress": bool(src.get("render_in_progress", st == "generating")),
            "ready_clips_count": _safe_nonneg_int(src.get("ready_clips_count"), 0),
            "notes": str(src.get("notes") or parsed_raw.get("thought") or ""),
        }

    if override_result is not None:
        raw_d: dict[str, Any] = {}
        if isinstance(override_result, dict):
            raw_d = dict(override_result)
        else:
            try:
                m_js = re.search(r"\{.*\}", str(override_result), flags=re.DOTALL)
                if m_js:
                    loaded = json.loads(m_js.group(0))
                    raw_d = loaded if isinstance(loaded, dict) else {}
            except Exception:
                raw_d = {}
        parsed = parse_grounding_json(override_result, width, height)
        return _enrich(parsed, raw_d)

    if not api_key:
        return {
            "ok": False,
            "found": False,
            "page_state": "unknown",
            "render_in_progress": False,
            "ready_clips_count": 0,
            "error": "GEMINI_API_KEY requerida para inspección visual de Google Flow en Chrome.",
        }

    prompt = (
        f"Analiza la ventana de Google Flow (labs.google/fx/tools/flow) en {width}x{height}.\n"
        f"Objetivo de dirección: {goal}\n"
        f"Control exacto a ubicar: {target_description}\n"
        "REGLAS DE SEGURIDAD: Si ves pantalla de login de Google, CAPTCHA / verificación humana o bloqueo de pago/créditos, "
        "marca page_state='login_required' o 'captcha_blocked' y found=false.\n"
        "Responde ÚNICAMENTE JSON válido:\n"
        '{"page_state": "login_required|captcha_blocked|dashboard|project_editor|scenebuilder|generating|clip_ready|error_banner|unknown", '
        '"render_in_progress": true|false, "ready_clips_count": 0, '
        '"found": true|false, "x_norm": 0..1000, "y_norm": 0..1000, '
        '"element_label": "nombre del control", "thought": "observación breve en español"}'
    )
    b64 = base64.b64encode(_downscale_jpeg_for_grounding(jpeg_bytes, max_w=960, max_h=540, quality=62)).decode("ascii")
    try:
        resp = _FLOW_HTTP.post(
            "https://generativelanguage.googleapis.com/v1/interactions",
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json={
                "model": "gemini-3.1-flash-lite",
                "store": False,
                "input": [
                    {
                        "type": "user_input",
                        "content": [
                            {"type": "image", "data": b64, "mime_type": "image/jpeg"},
                            {"type": "text", "text": prompt},
                        ],
                    }
                ],
            },
        )
        if resp.status_code != 200:
            return {"ok": False, "found": False, "page_state": "unknown", "error": f"HTTP {resp.status_code} analizando Google Flow."}
        txt = ""
        for step in resp.json().get("steps") or []:
            if step.get("type") == "model_output":
                for c in step.get("content") or []:
                    if c.get("type") == "text":
                        txt += c.get("text", "")
        raw_d2: dict[str, Any] = {}
        try:
            m2 = re.search(r"\{.*\}", txt, flags=re.DOTALL)
            if m2:
                raw_d2 = json.loads(m2.group(0))
        except Exception:
            raw_d2 = {}
        return _enrich(parse_grounding_json(txt, width, height), raw_d2)
    except Exception as exc:
        return {"ok": False, "found": False, "page_state": "unknown", "error": f"Error visión Google Flow: {type(exc).__name__}"}


def _paste_prompt_text(prompt_text: str) -> str:
    """Writes long English Veo prompts safely via Windows clipboard Ctrl+V, falling back to Unicode typing."""
    clip_res = manage_clipboard(action="write", text=prompt_text)
    if clip_res.get("ok") and os.name == "nt":
        send_vk_combo("ctrl+a")
        time.sleep(0.05)
        send_vk_combo("backspace")
        time.sleep(0.05)
        if send_vk_combo("ctrl+v"):
            return "clipboard_ctrl_v"
    if os.name == "nt":
        send_vk_combo("ctrl+a")
        send_vk_combo("backspace")
        send_unicode_text(prompt_text)
    return "unicode_sendinput"


_FLOW_ACTION_SPECS: dict[str, tuple[str, str]] = {
    "inspect_state": (
        "Inspeccionar el estado visual actual de Google Flow en Chrome sin modificar nada",
        "Área principal o indicador de estado del proyecto actual en Google Flow",
    ),
    "new_project": (
        "Crear un nuevo proyecto en el panel principal de Google Flow",
        "Botón '+ New project' o '+ Nuevo proyecto' en la esquina o cabecera del dashboard de Google Flow",
    ),
    "select_mode": (
        "Cambiar el selector de modo de generación en Google Flow ({value})",
        "Selector desplegable de modo ('Text to Video', 'Frames to Video', 'Ingredients to Video') sobre la caja de prompt",
    ),
    "configure_settings": (
        "Abrir ajustes de Google Flow para configurar modelo Veo 3/3.1, aspecto ({value}) y salidas",
        "Botón de ajustes/engranaje o selector de relación de aspecto/modelo (Veo 3 / 16:9 / 9:16) junto a la caja de prompt",
    ),
    "submit_prompt": (
        "Seleccionar la caja de prompt de Google Flow, pegar las instrucciones de dirección e iniciar generación",
        "Área de texto principal donde se escribe el prompt ('Describe tu escena' / prompt textarea) en Google Flow",
    ),
    "add_to_scene": (
        "Agregar el clip recién generado al montaje en Scenebuilder",
        "Botón 'Add to scene' o 'Añadir a la escena' sobre la tarjeta de clip generado",
    ),
    "open_scenebuilder": (
        "Abrir la vista de timeline/edición Scenebuilder en Google Flow",
        "Botón 'Scenebuilder' en la parte superior o superior derecha del proyecto de Google Flow",
    ),
    "extend_clip": (
        "Extender de forma continua el último clip de la línea de tiempo en Scenebuilder",
        "Botón '+ Extend' o menú 'Extend' junto al último clip en la barra temporal de Scenebuilder",
    ),
    "jump_to_scene": (
        "Insertar transición de cámara o salto narrativo 'Jump to' en Scenebuilder",
        "Botón '+' / 'Jump to' para añadir un nuevo plano conectado al clip actual en Scenebuilder",
    ),
    "download_or_export": (
        "Exportar o descargar el video de anime terminado desde Google Flow",
        "Botón 'Export', 'Download' o icono de descarga en la esquina superior derecha o tarjeta de video",
    ),
    "custom_click": (
        "Ubicar y pulsar el control especificado en Google Flow",
        "{target}",
    ),
}


class GoogleFlowChromeDirector:
    """High-level controller operating Google Flow inside the user's open Google Chrome window."""

    def __init__(
        self,
        *,
        capture_service: ScreenCaptureService,
        secrets: SecretStore,
        event_bus: Any = None,
    ) -> None:
        self.capture_service = capture_service
        self.secrets = secrets
        self.event_bus = event_bus

    def _emit_cursor(self, state: str, *, x: int | None = None, y: int | None = None, label: str = "") -> None:
        if self.event_bus is None:
            return
        payload: dict[str, Any] = {"state": state, "label": label}
        if x is not None and y is not None:
            payload["x"] = int(x)
            payload["y"] = int(y)
        self.event_bus.publish("agent.cursor", payload)

    @staticmethod
    def _find_open_flow_window() -> dict[str, str] | None:
        for win in list_open_browser_windows():
            blob = f"{win.get('tab_name', '')} {win.get('raw_title', '')}".lower()
            if "flow" in blob or "labs.google" in blob:
                return win
        return None

    def open_studio(
        self,
        *,
        url: str = GOOGLE_FLOW_STUDIO_URL,
        profile_hint: str = "",
        force_open_url: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        target_url = url.strip() or GOOGLE_FLOW_STUDIO_URL
        if not target_url.startswith(("https://", "http://")):
            target_url = GOOGLE_FLOW_STUDIO_URL
        existing = self._find_open_flow_window()
        if existing is not None and not force_open_url and not profile_hint.strip():
            focused = True if dry_run else focus_chrome_foreground()
            return {
                "ok": True,
                "action": "open_studio",
                "mode": "focused_existing_flow_tab",
                "tab_name": existing.get("tab_name", ""),
                "url": target_url,
                "focused": focused,
                "dry_run": dry_run,
            }

        profile_dir = ""
        resolved_label = "default"
        if profile_hint.strip():
            matched = resolve_chrome_profile(profile_hint)
            if matched:
                profile_dir, resolved_label = matched

        if dry_run:
            return {
                "ok": True,
                "action": "open_studio",
                "mode": "open_flow_dry_run",
                "url": target_url,
                "profile_directory": profile_dir or "default",
                "profile_label": resolved_label,
                "dry_run": True,
            }

        if not CHROME_EXE.exists():
            return {"ok": False, "action": "open_studio", "error": "Google Chrome no encontrado en la ruta esperada."}
        cmd = [str(CHROME_EXE)]
        if profile_dir:
            cmd.append(f"--profile-directory={profile_dir}")
        cmd.append(target_url)
        proc = subprocess.Popen(cmd, shell=False)
        time.sleep(1.1)
        focused = focus_chrome_foreground()
        return {
            "ok": True,
            "action": "open_studio",
            "mode": "launched_flow_in_chrome",
            "url": target_url,
            "profile_directory": profile_dir or "default",
            "profile_label": resolved_label,
            "pid": proc.pid,
            "focused": focused,
        }

    def _dispatch_post_click_action(
        self,
        *,
        act: str,
        prompt_text: str,
        value: str,
        width: int,
        height: int,
        api_key: str,
        grounding_override: dict[str, Any] | str | None,
    ) -> str:
        if act in ("submit_prompt", "extend_clip", "jump_to_scene") and prompt_text.strip():
            input_method = _paste_prompt_text(prompt_text.strip())
            time.sleep(0.15)
            if grounding_override is None:
                cap_gen = self.capture_service.capture_screen(with_local_ocr=False)
                if cap_gen.get("ok") and api_key:
                    loc_gen = analyze_google_flow_screen(
                        cap_gen.get("jpeg_bytes") or b"",
                        int(cap_gen.get("width") or width),
                        int(cap_gen.get("height") or height),
                        goal="Enviar el prompt y generar el clip de anime",
                        target_description="Botón de enviar/generar (flecha derecha o botón 'Generate' / 'Create' junto al cuadro de prompt)",
                        api_key=api_key,
                    )
                    if loc_gen.get("ok") and loc_gen.get("found"):
                        perform_click_at(int(loc_gen["px"]), int(loc_gen["py"]), action="click", event_bus=self.event_bus, label="Generate")
                        return input_method
            send_vk_combo("ctrl+enter")
            return input_method
        if act == "select_mode" and value.strip() and grounding_override is None and api_key:
            time.sleep(0.25)
            cap_m = self.capture_service.capture_screen(with_local_ocr=False)
            if cap_m.get("ok"):
                loc_m = analyze_google_flow_screen(
                    cap_m.get("jpeg_bytes") or b"",
                    int(cap_m.get("width") or width),
                    int(cap_m.get("height") or height),
                    goal=f"Elegir la opción {value} en el menú desplegable de Google Flow",
                    target_description=f"Elemento de menú '{value}' en el selector de modo de Google Flow",
                    api_key=api_key,
                )
                if loc_m.get("ok") and loc_m.get("found"):
                    perform_click_at(int(loc_m["px"]), int(loc_m["py"]), action="click", event_bus=self.event_bus, label=value)
        return "click"

    def execute_action(
        self,
        action: str,
        *,
        prompt_text: str = "",
        value: str = "",
        target_description: str = "",
        profile_hint: str = "",
        max_wait_s: float = 25.0,
        dry_run: bool = False,
        grounding_override: dict[str, Any] | str | None = None,
    ) -> dict[str, Any]:
        act = (action or "inspect_state").strip().lower()
        if act == "open_studio":
            return self.open_studio(
                url=value or GOOGLE_FLOW_STUDIO_URL,
                profile_hint=profile_hint,
                dry_run=dry_run,
            )

        if act == "wait_for_render":
            return self._wait_for_render(
                max_wait_s=max_wait_s,
                dry_run=dry_run,
                grounding_override=grounding_override,
            )

        spec = _FLOW_ACTION_SPECS.get(act)
        if spec is None:
            return {"ok": False, "action": act, "error": f"Acción de Google Flow no reconocida: '{act}'."}

        if not dry_run and "chrome" not in get_foreground_window_title().lower():
            focus_chrome_foreground()
            time.sleep(0.2)

        cap = self.capture_service.capture_screen(with_local_ocr=False)
        if not cap.get("ok"):
            return {
                "ok": False,
                "action": act,
                "blocked": bool(cap.get("blocked")),
                "error": cap.get("reason", "No se pudo capturar pantalla autorizada de Chrome."),
            }

        w = int(cap.get("width") or 1920)
        h = int(cap.get("height") or 1080)
        api_key = self.secrets.get_secret("GEMINI_API_KEY") or ""
        goal_str = spec[0].format(value=value or "Ingredients to Video", target=target_description or "botón objetivo")
        target_str = target_description.strip() or spec[1].format(value=value or "Ingredients to Video", target="control principal")

        self._emit_cursor("thinking", label=f"Flow: {act}")
        final_xy: tuple[int, int] | None = None
        try:
            vision = analyze_google_flow_screen(
                cap.get("jpeg_bytes") or b"",
                w,
                h,
                goal=goal_str,
                target_description=target_str,
                api_key=api_key,
                override_result=grounding_override,
            )

            page_state = str(vision.get("page_state") or "unknown")
            if page_state in ("login_required", "captcha_blocked"):
                reason = (
                    "Google Flow solicita inicio de sesión en tu cuenta de Google en Chrome. Inicia sesión manualmente y dime 'continúa'."
                    if page_state == "login_required"
                    else "Google Flow muestra un CAPTCHA o verificación humana en Chrome. Complétalo manualmente y dime 'continúa'."
                )
                return {
                    "ok": False,
                    "action": act,
                    "paused_for_user": True,
                    "page_state": page_state,
                    "reason": reason,
                }

            if act == "inspect_state":
                return {
                    "ok": bool(vision.get("ok")),
                    "action": act,
                    "page_state": page_state,
                    "render_in_progress": bool(vision.get("render_in_progress")),
                    "ready_clips_count": _safe_nonneg_int(vision.get("ready_clips_count"), 0),
                    "thought": vision.get("thought", ""),
                    "window_title": cap.get("window_title", ""),
                }

            if not vision.get("ok") or not vision.get("found"):
                return {
                    "ok": False,
                    "found": False,
                    "action": act,
                    "page_state": page_state,
                    "error": vision.get("error") or vision.get("thought") or f"No se ubicó el control para '{act}' en Google Flow.",
                }

            px, py = int(vision["px"]), int(vision["py"])
            final_xy = (px, py)
            label = str(vision.get("element_label") or act)
            if dry_run:
                self._emit_cursor("move", x=px, y=py, label=label)
                self._emit_cursor("click", x=px, y=py, label=label)
                return {
                    "ok": True,
                    "dry_run": True,
                    "action": act,
                    "page_state": page_state,
                    "element_label": label,
                    "target_xy": [px, py],
                    "thought": vision.get("thought", ""),
                    "input_method": "clipboard_ctrl_v" if act in ("submit_prompt", "extend_clip", "jump_to_scene") and prompt_text else "click",
                }

            perform_click_at(px, py, action="click", event_bus=self.event_bus, label=label)
            time.sleep(0.2)
            input_method = self._dispatch_post_click_action(
                act=act,
                prompt_text=prompt_text,
                value=value,
                width=w,
                height=h,
                api_key=api_key,
                grounding_override=grounding_override,
            )
            return {
                "ok": True,
                "dry_run": False,
                "action": act,
                "page_state": page_state,
                "element_label": label,
                "target_xy": [px, py],
                "input_method": input_method,
                "thought": vision.get("thought", ""),
            }
        finally:
            if final_xy is not None:
                self._emit_cursor("idle", x=final_xy[0], y=final_xy[1], label="")
            else:
                self._emit_cursor("idle", label="")

    def _wait_for_render(
        self,
        *,
        max_wait_s: float = 25.0,
        dry_run: bool = False,
        grounding_override: dict[str, Any] | str | None = None,
    ) -> dict[str, Any]:
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "action": "wait_for_render",
                "render_completed": True,
                "page_state": "clip_ready",
            }
        deadline = time.monotonic() + max(2.0, float(max_wait_s))
        api_key = self.secrets.get_secret("GEMINI_API_KEY") or ""
        last_state = "unknown"
        while time.monotonic() < deadline:
            cap = self.capture_service.capture_screen(with_local_ocr=False)
            if not cap.get("ok"):
                return {"ok": False, "action": "wait_for_render", "error": cap.get("reason", "Captura bloqueada")}
            vis = analyze_google_flow_screen(
                cap.get("jpeg_bytes") or b"",
                int(cap.get("width") or 1920),
                int(cap.get("height") or 1080),
                goal="Verificar si el video en Google Flow terminó de generarse",
                target_description="Tarjeta de video generado o indicador de progreso de render",
                api_key=api_key,
                override_result=grounding_override,
            )
            last_state = str(vis.get("page_state") or "unknown")
            if last_state in ("login_required", "captcha_blocked"):
                return {
                    "ok": False,
                    "action": "wait_for_render",
                    "paused_for_user": True,
                    "page_state": last_state,
                    "reason": "Se detectó login o verificación humana en Chrome durante la espera.",
                }
            if not vis.get("render_in_progress") and last_state in ("clip_ready", "scenebuilder", "project_editor"):
                return {
                    "ok": True,
                    "action": "wait_for_render",
                    "render_completed": True,
                    "page_state": last_state,
                    "ready_clips_count": int(vis.get("ready_clips_count") or 1),
                }
            if grounding_override is not None:
                break
            time.sleep(2.5)
        return {
            "ok": False,
            "action": "wait_for_render",
            "render_completed": False,
            "page_state": last_state,
            "error": f"Tiempo de espera agotado ({max_wait_s:.0f}s) esperando render en Google Flow.",
        }


class GoogleFlowProductionManager:
    """Thread-safe coordinator driving multi-minute Google Flow anime productions step-by-step in Chrome."""

    def __init__(
        self,
        *,
        director: GoogleFlowChromeDirector,
        sandbox: PathSandbox | None = None,
        router: Any = None,
        event_bus: Any = None,
        cancel_token: CancellationToken | None = None,
    ) -> None:
        self.director = director
        self.sandbox = sandbox
        self.router = router
        self.event_bus = event_bus
        self.cancel_token = cancel_token
        self._lock = threading.RLock()
        self._worker: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._state: dict[str, Any] = {
            "running": False,
            "status": "idle",
            "project_slug": "",
            "plan_path": "",
            "completed_shots": 0,
            "total_shots": 0,
            "current_shot": 0,
            "last_message": "",
        }

    def _emit_progress(self, status: str, plan: dict[str, Any], message: str) -> None:
        with self._lock:
            self._state.update(
                {
                    "status": status,
                    "project_slug": str(plan.get("project_slug") or ""),
                    "plan_path": str(plan.get("plan_path") or ""),
                    "completed_shots": int(plan.get("completed_shots") or 0),
                    "total_shots": int(plan.get("total_shots") or 0),
                    "current_shot": int(plan.get("current_shot") or 0),
                    "last_message": message,
                }
            )
            snapshot = dict(self._state)
        if self.event_bus is not None:
            self.event_bus.publish("google_flow.progress", snapshot)

    def _save_plan(self, plan: dict[str, Any]) -> None:
        plan["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        plan["completed_shots"] = sum(1 for s in (plan.get("shots") or []) if s.get("status") == "completed")
        _atomic_write_text(Path(str(plan["plan_path"])), json.dumps(plan, indent=2, ensure_ascii=False))
        if plan.get("storyboard_path"):
            _atomic_write_text(Path(str(plan["storyboard_path"])), _render_storyboard_markdown(plan))

    def _load_plan(self, plan_or_slug: str = "") -> dict[str, Any] | None:
        q = (plan_or_slug or "").strip()

        def _read_plan_file(path: Path) -> dict[str, Any] | None:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                return data if isinstance(data, dict) and isinstance(data.get("shots"), list) else None
            except Exception:
                return None

        if q:
            p = Path(q)
            if p.is_file():
                if self.sandbox is not None:
                    try:
                        p = self.sandbox.validate(p, require_exists=True)
                    except Exception:
                        return None
                return _read_plan_file(p)
        root = _resolve_anime_projects_root(self.sandbox)
        if q and (root / q / "production_plan.json").is_file():
            return _read_plan_file(root / q / "production_plan.json")
        if root.exists():
            candidates = sorted(root.glob("*/production_plan.json"), key=lambda x: x.stat().st_mtime, reverse=True)
            for cand in candidates:
                loaded = _read_plan_file(cand)
                if loaded is not None:
                    return loaded
        return None

    def _is_cancelled(self) -> bool:
        return self._stop_event.is_set() or (self.cancel_token is not None and self.cancel_token.is_cancelled())

    def _pause_for_user(
        self,
        plan: dict[str, Any],
        res: dict[str, Any],
        *,
        shot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        st_label = "paused_needs_login" if res.get("page_state") == "login_required" else "paused_captcha"
        reason = str(res.get("reason") or "")
        if shot is not None:
            shot["last_note"] = reason
        plan["production_status"] = st_label
        self._save_plan(plan)
        self._emit_progress(st_label, plan, reason)
        return {
            "ok": False,
            "paused_for_user": True,
            "status": st_label,
            "page_state": res.get("page_state"),
            "reason": reason,
            "plan_path": plan["plan_path"],
            "completed_shots": plan["completed_shots"],
        }

    def _execute_single_shot(
        self,
        plan: dict[str, Any],
        sh: dict[str, Any],
        total_shots: int,
        *,
        dry_run: bool,
        grounding_override: dict[str, Any] | str | None,
    ) -> dict[str, Any] | None:
        s_num = int(sh["shot_number"])
        plan["current_shot"] = s_num
        plan["production_status"] = "running"
        self._emit_progress("running", plan, f"Dirigiendo plano {s_num}/{total_shots}: {sh['title_es']}")

        flow_mode = str(sh.get("flow_mode") or "Ingredients to Video")
        if s_num == 1:
            self.director.execute_action(
                "select_mode",
                value=flow_mode,
                dry_run=dry_run,
                grounding_override=grounding_override,
            )
            step_act = "submit_prompt"
        elif flow_mode == "Extend":
            step_act = "extend_clip"
        elif flow_mode == "Jump to":
            step_act = "jump_to_scene"
        else:
            step_act = "submit_prompt"

        act_res = self.director.execute_action(
            step_act,
            prompt_text=str(sh.get("veo_prompt_en") or ""),
            dry_run=dry_run,
            grounding_override=grounding_override,
        )
        if act_res.get("paused_for_user"):
            return self._pause_for_user(plan, act_res, shot=sh)

        if not act_res.get("ok"):
            sh["status"] = "failed"
            sh["attempts"] = int(sh.get("attempts") or 0) + 1
            sh["last_note"] = str(act_res.get("error") or "Error ejecutando plano en Chrome.")
            plan["production_status"] = "paused_error"
            self._save_plan(plan)
            self._emit_progress("paused_error", plan, sh["last_note"])
            return {
                "ok": False,
                "status": "paused_error",
                "error": sh["last_note"],
                "failed_shot": s_num,
                "plan_path": plan["plan_path"],
            }

        wait_res = self.director.execute_action(
            "wait_for_render",
            dry_run=dry_run,
            grounding_override=grounding_override,
        )
        if not wait_res.get("ok"):
            sh["status"] = "failed"
            sh["attempts"] = int(sh.get("attempts") or 0) + 1
            sh["last_note"] = str(wait_res.get("reason") or wait_res.get("error") or "Render incompleto")
            plan["production_status"] = "paused_needs_login" if wait_res.get("paused_for_user") else "paused_error"
            self._save_plan(plan)
            self._emit_progress(plan["production_status"], plan, sh["last_note"])
            return {"ok": False, "status": plan["production_status"], "error": sh["last_note"], "plan_path": plan["plan_path"]}

        if s_num == 1:
            self.director.execute_action(
                "add_to_scene",
                dry_run=dry_run,
                grounding_override=grounding_override,
            )

        sh["status"] = "completed"
        sh["attempts"] = int(sh.get("attempts") or 0) + 1
        sh["last_note"] = f"Generado vía {step_act} ({act_res.get('input_method', 'ok')})"
        self._save_plan(plan)
        self._emit_progress("running", plan, f"Plano {s_num}/{total_shots} completado en Scenebuilder.")
        return None

    def _run_production_loop(
        self,
        plan: dict[str, Any],
        *,
        max_shots: int | None = None,
        profile_hint: str = "",
        auto_export: bool = False,
        dry_run: bool = False,
        grounding_override: dict[str, Any] | str | None = None,
    ) -> dict[str, Any]:
        try:
            open_res = self.director.open_studio(profile_hint=profile_hint, dry_run=dry_run)
            if not open_res.get("ok"):
                plan["production_status"] = "failed"
                self._save_plan(plan)
                self._emit_progress("failed", plan, str(open_res.get("error") or "No se pudo abrir Chrome"))
                return {"ok": False, "status": "failed", "error": open_res.get("error"), "plan_path": plan["plan_path"]}

            state_res = self.director.execute_action(
                "inspect_state",
                dry_run=dry_run,
                grounding_override=grounding_override,
            )
            if state_res.get("paused_for_user"):
                return self._pause_for_user(plan, state_res)

            if str(state_res.get("page_state") or "") == "dashboard":
                np_res = self.director.execute_action(
                    "new_project",
                    dry_run=dry_run,
                    grounding_override=grounding_override,
                )
                if np_res.get("paused_for_user"):
                    return self._pause_for_user(plan, np_res)

            shots: list[dict[str, Any]] = list(plan.get("shots") or [])
            processed_now = 0
            for sh in shots:
                if sh.get("status") == "completed":
                    continue
                if max_shots is not None and processed_now >= int(max_shots):
                    break
                if self._is_cancelled():
                    plan["production_status"] = "cancelled"
                    self._save_plan(plan)
                    self._emit_progress("cancelled", plan, "Producción detenida por el usuario.")
                    return {"ok": False, "cancelled": True, "status": "cancelled", "plan_path": plan["plan_path"]}

                if not dry_run and should_yield_to_human():
                    time.sleep(0.45)

                err_or_pause = self._execute_single_shot(
                    plan,
                    sh,
                    len(shots),
                    dry_run=dry_run,
                    grounding_override=grounding_override,
                )
                if err_or_pause is not None:
                    return err_or_pause
                processed_now += 1

            all_done = all(s.get("status") == "completed" for s in shots)
            export_res: dict[str, Any] | None = None
            if all_done and auto_export:
                export_res = self.director.execute_action(
                    "download_or_export",
                    dry_run=dry_run,
                    grounding_override=grounding_override,
                )

            final_status = "completed" if all_done else "paused_partial"
            plan["production_status"] = final_status
            self._save_plan(plan)
            msg = (
                f"Producción '{plan['title']}' completada ({plan['completed_shots']}/{len(shots)} planos)."
                if all_done
                else f"Avance guardado: {plan['completed_shots']}/{len(shots)} planos completados."
            )
            self._emit_progress(final_status, plan, msg)
            return {
                "ok": True,
                "status": final_status,
                "project_slug": plan["project_slug"],
                "completed_shots": plan["completed_shots"],
                "total_shots": len(shots),
                "processed_now": processed_now,
                "exported": bool(export_res and export_res.get("ok")),
                "plan_path": plan["plan_path"],
                "storyboard_path": plan["storyboard_path"],
                "dry_run": dry_run,
            }
        except Exception as exc:
            err_msg = f"Error inesperado en bucle de producción: {type(exc).__name__}"
            plan["production_status"] = "failed"
            try:
                self._save_plan(plan)
            except Exception:
                pass
            self._emit_progress("failed", plan, err_msg)
            return {"ok": False, "status": "failed", "error": err_msg, "plan_path": str(plan.get("plan_path") or "")}
        finally:
            with self._lock:
                self._state["running"] = False

    def start_or_resume_production(
        self,
        plan_path: str = "",
        *,
        max_shots: int | None = None,
        profile_hint: str = "",
        auto_export: bool = False,
        dry_run: bool = False,
        run_in_background: bool = True,
        grounding_override: dict[str, Any] | str | None = None,
    ) -> dict[str, Any]:
        plan = self._load_plan(plan_path)
        if plan is None:
            return {"ok": False, "error": "No se encontró ningún proyecto anime en Google Flow para iniciar o reanudar."}

        run_sync = False
        with self._lock:
            if (self._worker is not None and self._worker.is_alive()) or self._state.get("running"):
                return {
                    "ok": True,
                    "already_running": True,
                    "state": dict(self._state),
                    "plan_path": str(plan.get("plan_path") or ""),
                }
            self._stop_event.clear()
            self._state["running"] = True
            if not run_in_background:
                run_sync = True
            else:
                self._emit_progress("starting", plan, f"Iniciando dirección autónoma en Chrome ({plan['total_shots']} planos)...")
                worker = threading.Thread(
                    target=self._run_production_loop,
                    args=(plan,),
                    kwargs={
                        "max_shots": max_shots,
                        "profile_hint": profile_hint,
                        "auto_export": auto_export,
                        "dry_run": dry_run,
                        "grounding_override": grounding_override,
                    },
                    daemon=True,
                    name=f"google-flow-director-{plan['project_slug']}",
                )
                self._worker = worker
                worker.start()

        if run_sync:
            return self._run_production_loop(
                plan,
                max_shots=max_shots,
                profile_hint=profile_hint,
                auto_export=auto_export,
                dry_run=dry_run,
                grounding_override=grounding_override,
            )

        return {
            "ok": True,
            "mode": "automated_background_started",
            "status": "starting",
            "project_slug": plan["project_slug"],
            "title": plan["title"],
            "total_shots": plan["total_shots"],
            "completed_shots": plan["completed_shots"],
            "plan_path": plan["plan_path"],
            "storyboard_path": plan["storyboard_path"],
        }

    def get_status(self, project_slug: str = "") -> dict[str, Any]:
        with self._lock:
            mem_state = dict(self._state)
        plan = self._load_plan(project_slug or str(mem_state.get("plan_path") or ""))
        return {
            "ok": True,
            "active_worker": mem_state,
            "project": {
                "project_slug": plan.get("project_slug"),
                "title": plan.get("title"),
                "production_status": plan.get("production_status"),
                "completed_shots": plan.get("completed_shots"),
                "total_shots": plan.get("total_shots"),
                "current_shot": plan.get("current_shot"),
                "duration_seconds": plan.get("duration_seconds"),
                "plan_path": plan.get("plan_path"),
                "storyboard_path": plan.get("storyboard_path"),
            }
            if plan
            else None,
        }

    def cancel_active(self) -> dict[str, Any]:
        with self._lock:
            self._stop_event.set()
            was_running = bool(self._state.get("running"))
            self._state["status"] = "cancelling" if was_running else "idle"
        return {"ok": True, "action": "cancel", "was_running": was_running}

    def edit_shot(
        self,
        *,
        project: str = "",
        shot_number: int = 1,
        new_direction: str = "",
        new_flow_mode: str = "",
    ) -> dict[str, Any]:
        plan = self._load_plan(project)
        if plan is None:
            return {"ok": False, "error": "No existe proyecto Google Flow para editar plano."}
        idx = int(shot_number) - 1
        shots = list(plan.get("shots") or [])
        if idx < 0 or idx >= len(shots):
            return {"ok": False, "error": f"Número de plano fuera de rango (1..{len(shots)})."}
        sh = shots[idx]
        if new_direction.strip():
            clean_dir = new_direction.strip()
            sh["director_notes_es"] = clean_dir
            cur_prompt = str(sh.get("veo_prompt_en") or "")
            action_tag = f"[Action ({sh['duration_s']}s): {clean_dir}]"
            if re.search(r"\[Action \([^)]+\): [^\]]+\]", cur_prompt):
                sh["veo_prompt_en"] = re.sub(
                    r"\[Action \([^)]+\): [^\]]+\]",
                    lambda _m: action_tag,
                    cur_prompt,
                )
            else:
                sh["veo_prompt_en"] = f"{cur_prompt} {action_tag}".strip()
            sh["status"] = "pending"
        if new_flow_mode.strip():
            sh["flow_mode"] = new_flow_mode.strip()
        self._save_plan(plan)
        return {
            "ok": True,
            "action": "edit_shot",
            "project_slug": plan["project_slug"],
            "shot_number": shot_number,
            "updated_shot": sh,
            "plan_path": plan["plan_path"],
        }

    def list_projects(self) -> dict[str, Any]:
        root = _resolve_anime_projects_root(self.sandbox)
        projects: list[dict[str, Any]] = []
        if root.exists():
            for p_file in sorted(root.glob("*/production_plan.json"), key=lambda x: x.stat().st_mtime, reverse=True):
                try:
                    data = json.loads(p_file.read_text(encoding="utf-8"))
                    projects.append(
                        {
                            "project_slug": data.get("project_slug"),
                            "title": data.get("title"),
                            "style_label": data.get("style_label"),
                            "duration_seconds": data.get("duration_seconds"),
                            "completed_shots": data.get("completed_shots"),
                            "total_shots": data.get("total_shots"),
                            "production_status": data.get("production_status"),
                            "plan_path": str(p_file),
                        }
                    )
                except Exception:
                    continue
        return {"ok": True, "count": len(projects), "projects": projects}

    def shutdown(self) -> None:
        self._stop_event.set()
        with self._lock:
            wk = self._worker
        if wk is not None and wk.is_alive():
            wk.join(timeout=2.0)


def install_google_flow_anime_skill(hermes: Any = None, learning: Any = None) -> dict[str, Any]:
    """Installs the master Google Flow anime director skill in Hermes + ContinuousLearningEngine (idempotent)."""
    skill_res: dict[str, Any] = {"ok": False}
    if hermes is not None and hasattr(hermes, "manage_skill"):
        skill_res = hermes.manage_skill(
            "create",
            name=GOOGLE_FLOW_SKILL_SLUG,
            description=(
                "Directora creativa y operadora experta de Google Flow en Chrome (Veo 3/3.1, Ingredients/Frames to Video, "
                "Scenebuilder, Extend, Jump to) para crear videos de anime consistentes de 2+ minutos."
            ),
            instructions=GOOGLE_FLOW_ANIME_EXPERT_SKILL_MD,
            category="produccion_video_anime",
            triggers=[
                "google flow",
                "video de anime",
                "anime",
                "scenebuilder",
                "ingredients to video",
                "frames to video",
                "extender escena",
                "veo 3",
            ],
        )

    lessons_saved = 0
    if learning is not None and hasattr(learning, "learn"):
        for item in GOOGLE_FLOW_KNOWLEDGE_LESSONS:
            l_res = learning.learn(
                item["topic"],
                item["knowledge"],
                category="produccion_anime_google_flow",
                source="google_flow_anime_director_pack",
                confidence=0.98,
                tags=["google_flow", "anime", "veo3", "scenebuilder", "chrome"],
            )
            if l_res.get("ok"):
                lessons_saved += 1

    return {
        "ok": bool(skill_res.get("ok") or lessons_saved > 0),
        "skill_name": GOOGLE_FLOW_SKILL_SLUG,
        "skill_version": skill_res.get("version"),
        "skill_path": skill_res.get("path"),
        "lessons_saved": lessons_saved,
    }


def register_google_flow_tools(
    registry: InMemoryToolRegistry,
    *,
    sandbox: PathSandbox | None,
    capture_service: ScreenCaptureService,
    secrets: SecretStore,
    router: Any = None,
    hermes: Any = None,
    learning: Any = None,
    event_bus: Any = None,
    cancel_token: CancellationToken | None = None,
) -> GoogleFlowProductionManager:
    """Registers the 3 Google Flow creative anime direction and Chrome automation tools."""
    director = GoogleFlowChromeDirector(
        capture_service=capture_service,
        secrets=secrets,
        event_bus=event_bus,
    )
    manager = GoogleFlowProductionManager(
        director=director,
        sandbox=sandbox,
        router=router,
        event_bus=event_bus,
        cancel_token=cancel_token,
    )

    def produce_anime_video_google_flow(args: dict[str, Any]) -> dict[str, Any]:
        topic = str(args.get("topic") or args.get("instruction") or "Historia anime original cinematográfica").strip()
        parsed = parse_anime_request_params(topic) if not args.get("duration_seconds") else {}
        dur_s = int(args.get("duration_seconds") or parsed.get("duration_seconds") or 120)
        clip_s = int(args.get("clip_seconds") or 8)
        style = str(args.get("style") or parsed.get("style") or "auto")
        aspect = str(args.get("aspect_ratio") or parsed.get("aspect_ratio") or "16:9")
        mode = str(args.get("mode") or parsed.get("mode") or "automate").strip().lower()
        profile_hint = str(args.get("profile_hint") or parsed.get("profile_hint") or "")
        dry_run = bool(args.get("dry_run", False))
        run_bg = bool(args.get("run_in_background", True))
        auto_export = bool(args.get("auto_export", False))
        max_shots = int(args["max_shots"]) if args.get("max_shots") is not None else None
        grounding_ov = args.get("grounding_override")
        output_root = args.get("output_root")

        plan = build_anime_flow_production_plan(
            topic=str(parsed.get("topic") or topic) if not args.get("duration_seconds") else topic,
            duration_seconds=dur_s,
            clip_seconds=clip_s,
            style=style,
            aspect_ratio=aspect,
            character_notes=str(args.get("character_notes") or ""),
            audio_language=str(args.get("audio_language") or "es"),
            router=router,
            sandbox=sandbox,
            output_root=output_root,
        )

        if mode in ("plan_only", "storyboard", "concept"):
            return {
                "ok": True,
                "mode": "plan_only",
                "project_slug": plan["project_slug"],
                "title": plan["title"],
                "style": plan["style"],
                "style_label": plan["style_label"],
                "duration_seconds": plan["duration_seconds"],
                "total_shots": plan["total_shots"],
                "creative_vision": plan["creative_vision"],
                "character_bible": plan["character_bible"],
                "plan_path": plan["plan_path"],
                "storyboard_path": plan["storyboard_path"],
                "first_shot_prompt": plan["shots"][0]["veo_prompt_en"] if plan.get("shots") else "",
            }

        exec_res = manager.start_or_resume_production(
            plan["plan_path"],
            max_shots=max_shots,
            profile_hint=profile_hint,
            auto_export=auto_export,
            dry_run=dry_run,
            run_in_background=run_bg,
            grounding_override=grounding_ov,
        )
        return {
            **exec_res,
            "creative_vision": plan["creative_vision"],
            "style_label": plan["style_label"],
            "duration_seconds": plan["duration_seconds"],
            "total_shots": plan["total_shots"],
            "plan_path": plan["plan_path"],
            "storyboard_path": plan["storyboard_path"],
        }

    def verify_produce(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok") or out.get("paused_for_user")) and bool(out.get("plan_path"))
        return VerificationResult(
            verified=ok,
            strategy="google_flow_anime_production",
            evidence={
                "project_slug": (out or {}).get("project_slug"),
                "mode": (out or {}).get("mode") or (out or {}).get("status"),
                "total_shots": (out or {}).get("total_shots"),
                "plan_path": (out or {}).get("plan_path"),
            },
        )

    def google_flow_chrome_action(args: dict[str, Any]) -> dict[str, Any]:
        return director.execute_action(
            str(args.get("action") or "inspect_state"),
            prompt_text=str(args.get("prompt_text") or ""),
            value=str(args.get("value") or ""),
            target_description=str(args.get("target_description") or ""),
            profile_hint=str(args.get("profile_hint") or ""),
            max_wait_s=float(args.get("max_wait_s") or 25.0),
            dry_run=bool(args.get("dry_run", False)),
            grounding_override=args.get("grounding_override"),
        )

    def verify_chrome_action(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok") or out.get("paused_for_user"))
        return VerificationResult(
            verified=ok,
            strategy="google_flow_chrome_ui",
            evidence={
                "action": (out or {}).get("action"),
                "page_state": (out or {}).get("page_state"),
                "paused_for_user": (out or {}).get("paused_for_user"),
            },
        )

    def google_flow_project_control(args: dict[str, Any]) -> dict[str, Any]:
        act = str(args.get("action") or "status").strip().lower()
        proj = str(args.get("project") or args.get("project_slug") or args.get("plan_path") or "").strip()
        if act == "status":
            return manager.get_status(proj)
        if act == "list":
            return manager.list_projects()
        if act in ("pause", "stop", "cancel"):
            return manager.cancel_active()
        if act == "resume":
            return manager.start_or_resume_production(
                proj,
                max_shots=int(args["max_shots"]) if args.get("max_shots") is not None else None,
                profile_hint=str(args.get("profile_hint") or ""),
                auto_export=bool(args.get("auto_export", False)),
                dry_run=bool(args.get("dry_run", False)),
                run_in_background=bool(args.get("run_in_background", True)),
                grounding_override=args.get("grounding_override"),
            )
        if act == "edit_shot":
            return manager.edit_shot(
                project=proj,
                shot_number=int(args.get("shot_number") or 1),
                new_direction=str(args.get("new_direction") or ""),
                new_flow_mode=str(args.get("new_flow_mode") or ""),
            )
        if act in ("install_skill", "playbook", "manual"):
            inst = install_google_flow_anime_skill(hermes, learning) if act == "install_skill" else {}
            return {
                "ok": True,
                "action": act,
                "studio_url": GOOGLE_FLOW_STUDIO_URL,
                "styles": list(ANIME_STYLE_PRESETS.keys()),
                "playbook": GOOGLE_FLOW_ANIME_EXPERT_SKILL_MD,
                "installed": inst,
            }
        return {"ok": False, "error": redact_secrets(f"Acción de proyecto Google Flow no soportada: {act}")}

    def verify_project_control(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok") or out.get("paused_for_user"))
        return VerificationResult(
            verified=ok,
            strategy="google_flow_project_checkpoint",
            evidence={"action": (out or {}).get("action") or "status", "status": (out or {}).get("status")},
        )

    registry.register(
        ToolSpec(
            name="produce_anime_video_google_flow",
            description=(
                "Directora creativa de anime en Google Flow: conceptualiza historia, biblia de personajes, "
                "guion técnico multi-acto y automatiza en Google Chrome la generación/extensión de videos de 2+ minutos."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["chrome_google_flow_automation", "workspace_storyboard_write"],
            reversible=True,
            verification_strategy="google_flow_anime_production",
            parameters_schema={
                "topic": "string",
                "duration_seconds": "integer",
                "clip_seconds": "integer",
                "style": "string",
                "aspect_ratio": "string",
                "mode": "string",
                "character_notes": "string",
                "profile_hint": "string",
                "max_shots": "integer",
                "auto_export": "boolean",
                "dry_run": "boolean",
                "run_in_background": "boolean",
            },
        ),
        produce_anime_video_google_flow,
        verify_produce,
    )
    registry.register(
        ToolSpec(
            name="google_flow_chrome_action",
            description=(
                "Opera directamente la ventana abierta de Google Chrome en Google Flow: abrir estudio, nuevo proyecto, "
                "cambiar modo (Ingredients/Frames/Text), editar con Scenebuilder, extender clips (Extend), Jump to o exportar."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["chrome_google_flow_ui"],
            reversible=True,
            verification_strategy="google_flow_chrome_ui",
            parameters_schema={
                "action": "string",
                "prompt_text": "string",
                "value": "string",
                "target_description": "string",
                "profile_hint": "string",
                "max_wait_s": "number",
                "dry_run": "boolean",
            },
        ),
        google_flow_chrome_action,
        verify_chrome_action,
    )
    registry.register(
        ToolSpec(
            name="google_flow_project_control",
            description=(
                "Consulta progreso, lista, pausa, reanuda, edita un plano específico o carga el manual experto "
                "de proyectos anime creados para Google Flow."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["google_flow_project_state"],
            reversible=True,
            verification_strategy="google_flow_project_checkpoint",
            parameters_schema={
                "action": "string",
                "project": "string",
                "shot_number": "integer",
                "new_direction": "string",
                "new_flow_mode": "string",
                "max_shots": "integer",
                "dry_run": "boolean",
                "run_in_background": "boolean",
            },
        ),
        google_flow_project_control,
        verify_project_control,
    )
    return manager
