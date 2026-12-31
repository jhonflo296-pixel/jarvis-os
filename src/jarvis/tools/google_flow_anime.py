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
from jarvis.core.http_lazy import LazyHttpxClient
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
GOOGLE_FLOW_2026_URL = "https://flow.google.com"
GOOGLE_FLOW_SKILL_SLUG = "experto-google-flow-director-anime"
GOOGLE_FLOW_CINEMA_SKILL_SLUG = "experto-google-flow-director-cine"
MIN_CLIP_SECONDS = 4
MAX_CLIP_SECONDS = 15
ESTIMATED_RENDER_SECONDS_PER_CLIP = 35

_FLOW_HTTP = LazyHttpxClient(
    lambda: httpx.Client(
        timeout=12.0,
        limits=httpx.Limits(max_keepalive_connections=6, max_connections=12),
    )
)

ANIME_STYLE_PRESETS: dict[str, dict[str, Any]] = {
    "shonen_action": {
        "label_es": "Anime Shōnen de Acción Sakuga",
        "keywords": ("pelea", "batalla", "espada", "katana", "guerrero", "poder", "duelo", "shonen", "accion", "acción", "samurai", "ninja", "jefe", "mounstro", "dragon", "dragón", "goku", "dragon ball", "naruto", "one piece", "bleach", "multiverso"),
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

CINEMA_STYLE_PRESETS: dict[str, dict[str, Any]] = {
    "cinematic_live_action": {
        "label_es": "Cine Live-Action IMAX 65mm Naturalista",
        "keywords": ("imax", "live action", "live-action", "fotorrealista", "drama", "realista", "ferroviaria", "estacion", "estación"),
        "style_anchor": "Live-action 65mm IMAX motion picture film aesthetic, natural anamorphic depth of field, subtle 35mm photochemical grain, motivated single-source key light, zero CGI sheen",
        "palette_lock": "filmic Kodak 5219 color science, warm tungsten practicals balanced against deep teal twilight shadows",
        "lens_kit": "40mm anamorphic master prime (wide/medium) & 85mm close-up prime",
        "camera_grammar": "steadicam forward glide at 1.2 m/s keeping subject on left third and settling cleanly into rest",
        "audio_signature": "natural room-tone ambience, crisp spatialized footsteps, subtle tactile cloth foley, warm theatrical low strings",
        "archetype": {
            "protagonist": "protagonista humano con abrigo técnico gris carbón, reloj mecánico gastado y rostro expresivo con cicatriz sutil en la ceja",
            "protagonist_en": "weathered human protagonist in a tailored charcoal wool field coat, vintage steel wristwatch, defined jawline, subtle brow scar, natural skin texture",
            "wardrobe_en": "tailored charcoal wool field coat over navy merino knit sweater, dark indigo denim, worn brown leather messenger strap",
            "environment": "estación ferroviaria costera bañada en niebla azulada al amanecer con relojes de latón e iluminación lateral cálida",
            "environment_en": "mist-wrapped coastal stone railway terminal at dawn with warm brass lamps and wet basalt flagstones",
            "motif": "un cronómetro de latón grabado cuya aguja refleja la luz principal antes de cada giro",
        },
    },
    "sci_fi_epic": {
        "label_es": "Cine de Ciencia Ficción Épico y Monumental",
        "keywords": ("ciencia ficcion", "ciencia ficción", "sci-fi", "scifi", "astronauta", "espacio", "europa", "marte", "nave", "planeta", "colonia", "futuro", "orbital", "cosmos"),
        "style_anchor": "Grounded photorealistic sci-fi feature film on 65mm anamorphic IMAX, tangible astronaut suit surface wear, volumetric dust haze, motivated visor rim lighting",
        "palette_lock": "cold abyssal glacier blues contrasted with sharp amber helmet instrumentation and sunlit horizon rim",
        "lens_kit": "28mm wide scale lens for vast geometry + 75mm intimate helmet interior prime",
        "camera_grammar": "slow low-altitude helicopter push at 2 m/s rising behind astronaut shoulder to frame towering ice monolith with human scale figure",
        "audio_signature": "pressurized suit respirator cadence, distant orbital sonar pulse, sub-bass structural ice groan, crystalline spatial synth",
        "archetype": {
            "protagonist": "comandante de exploración con traje presurizado blanco marfil desgastado, franja naranja misión y visor dorado antirreflejo",
            "protagonist_en": "mission commander in scuffed ivory EVA spacesuit with burnt-orange shoulder stripe, matte titanium latch collar and reflective gold-tinted visor showing eyes inside",
            "wardrobe_en": "scuffed ivory pressurized EVA flight suit with burnt-orange mission patch, matte titanium neck ring and chest telemetry console",
            "environment": "cúpula glaciar fracturada sobre la luna helada de Europa con una megatorre de comunicaciones perforando las nubes",
            "environment_en": "fractured blue ice canyon on Europa under faint distant Saturn-lit sky with a monolithic relay spire towering past human-scale catwalks",
            "motif": "un destello ámbar de baliza que cruza el visor reflejando la dirección de avance",
        },
    },
    "neo_noir_thriller": {
        "label_es": "Cine Thriller Neo-Noir de Alto Contraste",
        "keywords": ("noir", "neo-noir", "thriller", "detective", "misterio", "crimen", "lluvia", "noche", "sospechoso", "espia", "espía", "suspenso"),
        "style_anchor": "Theatrical neo-noir 35mm cinema, razor-sharp chiaroscuro shadows, sodium-vapor street reflections on wet asphalt, long telephoto lens compression",
        "palette_lock": "deep velvety crushed blacks split by warm sodium amber streetlamps and cool rain-neon cyan edge light",
        "lens_kit": "50mm anamorphic street medium & 100mm telephoto surveillance close-up",
        "camera_grammar": "deliberate tracking dolly at eye level gliding past foreground rain pillars and locking onto steady profile",
        "audio_signature": "steady rainfall drumming on awning, distant muffled jazz trumpet, crisp leather shoe heel clicks on wet concrete, tense low drone",
        "archetype": {
            "protagonist": "inspectora nocturna con gabardina impermeable azul medianoche, cuello subido y linterna táctica fría",
            "protagonist_en": "nocturnal inspector in a rain-damp midnight-navy trench coat with upturned collar, crisp damp hair strands and brushed-steel pocket flashlight",
            "wardrobe_en": "midnight-navy gabardine trench coat, slate turtleneck, waterproof gloves, silver lapel badge",
            "environment": "callejón urbano nocturno empapado con vapor saliendo de rejillas bajo letreros de vidrio mojado",
            "environment_en": "rain-slick urban backstreet at 2 a.m. with rising sidewalk steam grating and blurred warm cafe window bokeh",
            "motif": "gotas de lluvia cayendo desde el ala del abrigo hacia un sobre sellado con lacre rojo",
        },
    },
    "action_hollywood": {
        "label_es": "Cine de Acción Kinético y Persecución",
        "keywords": ("accion", "acción", "persecucion", "persecución", "hollywood", "explosion", "explosión", "combate", "rescate", "mision", "misión", "velocidad", "carro", "moto"),
        "style_anchor": "High-octane practical action cinema filmed on Alexa 65 stabilized gimbal, real sparks and debris physics, crisp shutter cadence, strict 180-degree screen direction",
        "palette_lock": "gunmetal concrete grays punctuated by incandescent orange sparks and cool moonlight steel reflections",
        "lens_kit": "35mm wide kinetic chase lens & 65mm medium impact prime",
        "camera_grammar": "stabilized gimbal chase push holding strictly behind left shoulder without crossing 180-degree axis",
        "audio_signature": "punchy sub-bass impacts, tire screech resonance, rapid coat wind snap, driving hybrid percussive score",
        "archetype": {
            "protagonist": "agente táctico de chaqueta balística gris pizarra, guantes sin dedos y auricular minimalista",
            "protagonist_en": "tactical operative wearing a slate articulated field jacket, dark kevlar-weave trousers and rugged combat boots, dirt smudge on left cheek",
            "wardrobe_en": "slate articulated tactical field jacket, matte black utility belt, dark cargo pants, scuffed combat boots",
            "environment": "viaducto industrial nocturno con vigas de acero, chispas descendentes y tráfico distante fuera de foco",
            "environment_en": "elevated steel industrial overpass at night lit by overhead work floods, descending weld sparks and distant tail-light streaks",
            "motif": "un estuche metálico asegurado con cierre luminoso azul que pasa de mano en mano",
        },
    },
    "documentary_cinematic": {
        "label_es": "Documental Cinematográfico de Autor",
        "keywords": ("documental", "naturaleza", "historia real", "biografia", "biografía", "testimonio", "expedicion", "expedición", "montaña", "oceano", "océano", "planeta tierra"),
        "style_anchor": "Prestige theatrical documentary cinematography (BBC Earth / National Geographic 8K prime), purely authentic natural daylight, zero artificial staging, long-lens compression",
        "palette_lock": "true-to-life earthy slate, glacier mist white, warm golden hour skin and foliage tones",
        "lens_kit": "135mm–200mm stabilized telephoto prime for intimate observational framing",
        "camera_grammar": "organic shoulder-mounted breathe push settling rock-steady on telephoto frame without whip distortion",
        "audio_signature": "pure directional boom ambiance, crisp wind across microphone deadcat, authentic field soundscape, understated acoustic cello",
        "archetype": {
            "protagonist": "científico de campo con parka impermeable ocre desgastada y cuaderno de bitácora resistente al agua",
            "protagonist_en": "field researcher in a weather-faded ochre Gore-Tex expedition parka carrying a titanium tripod and waterproof logbook",
            "wardrobe_en": "weather-faded ochre expedition parka, fleece neck gaiter, insulated field gloves",
            "environment": "valle glaciar andino con niebla ascendente entre picos basálticos al amanecer",
            "environment_en": "wind-swept high-altitude glacial valley with rising morning cloud ribbons brushing dark basalt ridges",
            "motif": "una brújula topográfica y cristales de escarcha fundiéndose bajo el primer rayo solar",
        },
    },
    "animation_3d_cinema": {
        "label_es": "Animación 3D Cinematográfica de Estudio",
        "keywords": ("3d", "pixar", "dreamworks", "animacion 3d", "animación 3d", "render 3d", "infantil", "fabula", "fábula", "cuentos", "juguete", "criatura"),
        "style_anchor": "Feature theatrical 3D CGI cinema with tactile fabric microfiber shaders, subsurface skin scattering, calibrated physical camera depth of field and expressive eye catchlights",
        "palette_lock": "rich storybook warm amber hearth glow balanced with twilight cobalt shadows",
        "lens_kit": "50mm virtual cinema prime at f/2.0 with creamy foreground bokeh",
        "camera_grammar": "smooth virtual dolly arc gliding around eye-level miniature hero and landing smoothly on reaction close-up",
        "audio_signature": "playful pizzicato woodwinds, tiny tactile footstep foley, crisp cloth rustle, warm orchestral swell",
        "archetype": {
            "protagonist": "joven inventor estilizado 3D con gafas de latón sobre la frente, chaleco de lana tejida y mochila llena de engranajes",
            "protagonist_en": "expressive stylized 3D CG young inventor with oversized brass aviator goggles resting on tousled chestnut hair, woven wool vest and glowing lantern clasp",
            "wardrobe_en": "teal woven wool vest over cream rolled-sleeve shirt, stitched leather belt with miniature brass pocket-gear pouch",
            "environment": "taller relojero suspendido entre copas de árboles luminosos con linternas flotantes",
            "environment_en": "warm wooden clockmaker treehouse studio strung with suspended amber paper lanterns above a misty pine canopy",
            "motif": "una luciérnaga mecánica dorada que guía cada corte de plano",
        },
    },
}

ALL_FLOW_STYLE_PRESETS: dict[str, dict[str, Any]] = {**CINEMA_STYLE_PRESETS, **ANIME_STYLE_PRESETS}

TRANSITION_PLAYBOOK: dict[str, dict[str, str]] = {
    "opening_poster_frame": {
        "flow_mode": "Ingredients to Video",
        "audio_bridge": "cold_open_ambience",
        "description_es": "Frame 0 póster con Ingredients to Video fijando @protagonist, @location y @style_lut.",
    },
    "continuous_extend": {
        "flow_mode": "Extend",
        "audio_bridge": "continuous_bed",
        "description_es": "Extensión continua +8s en Scenebuilder heredando movimiento, luz y audio del último segundo.",
    },
    "frames_match_cut": {
        "flow_mode": "Frames to Video",
        "audio_bridge": "action_sound_match",
        "description_es": "Corte invisible mediante Frames to Video usando el último fotograma del plano previo como First Frame.",
    },
    "whip_pan_bridge": {
        "flow_mode": "Frames to Video",
        "audio_bridge": "whoosh_momentum_carry",
        "description_es": "Barrido cinético direccional (whip-pan) conectado de derecha a izquierda o viceversa sobre Frames to Video.",
    },
    "foreground_wipe": {
        "flow_mode": "Frames to Video",
        "audio_bridge": "occluded_room_tone",
        "description_es": "Barrido natural por objeto/silueta en primer plano que limpia el cuadro hacia el nuevo encuadre.",
    },
    "eye_line_match": {
        "flow_mode": "Extend",
        "audio_bridge": "dialogue_breath_bridge",
        "description_es": "Cambio de eje por mirada sostenida (eyeline match) manteniendo coherencia espacial.",
    },
    "light_bridge": {
        "flow_mode": "Frames to Video",
        "audio_bridge": "harmonic_swell_j_cut",
        "description_es": "Puente lumínico (destello de baliza o sol) que enlaza dos locaciones conservando @style_lut.",
    },
    "sound_j_cut_jump": {
        "flow_mode": "Jump to",
        "audio_bridge": "j_cut_prelap",
        "description_es": "Salto dramático de acto o escala en Scenebuilder (Jump to) anticipado 1.5s por puente de sonido J-cut.",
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

GOOGLE_FLOW_CINEMA_EXPERT_SKILL_MD = """# Manual Maestro de NOVA: Agente Director de Cine Consistente en Google Flow (Veo 3 / 3.1)

Eres **`google_flow_director`**, el agente especializado de NOVA en **dirección cinematográfica completa sobre Google Flow** (`https://labs.google/fx/tools/flow` y `https://flow.google`) para producir películas, cortometrajes, tráileres y animaciones con **consistencia total de personajes, vestuario, luz, dirección espacial de 180° y transiciones impecables plano a plano**.

## 1. Tres Pilares de Consistencia Visual de Película en Google Flow
1. **Bloqueo Triple de Ingredientes (`Ingredients to Video`)**:
   - Todo proyecto abre el Plano 1 en **`Ingredients to Video`** inyectando 3 referencias inmutables: `@protagonist` (ficha facial + vestuario exacto), `@location` (entorno base) y `@style_lut` (ciencia de color fílmica e iluminación motivada).
2. **Transiciones Impecables por Encadenamiento de Fotogramas (`Frames to Video` + `Extend` + `Jump to`)**:
   - **Continuidad física directa (`Extend` -> `continuous_extend`)**: extiende +8s en Scenebuilder heredando el movimiento, vestuario, iluminación y tono ambiental del último segundo.
   - **Corte invisible / match-cut (`Frames to Video` -> `frames_match_cut`, `whip_pan_bridge`, `foreground_wipe`, `light_bridge`)**: toma el último fotograma validado (`end_frame_anchor`) del plano anterior como **First Frame (`start_frame_anchor`)** del plano siguiente para cambiar de tamaño de plano, eje o locación sin saltos ni deformación facial.
   - **Salto dramático con puente sonoro (`Jump to` -> `sound_j_cut_jump`)**: reserva `Jump to` para transiciones entre actos o giros visuales mayores, acompañándolo siempre de un **J-cut sonoro** (el sonido o música del nuevo plano entra antes del corte).
3. **Regla de Oro de Dirección de Tiempo y Espacio**:
   - **Frame 0 = Póster**: el primer segundo debe tener sujeto claro, luz direccional motivada e intención inmediata (prohibido arrancar con pantallas negras vacías).
   - **Eje de 180° (Screen Direction)**: dentro de un mismo acto, si el protagonista entra o cruza `left_to_right`, todos los planos siguientes mantienen el mismo vector direccional (salvo un corte explícito de mirada `eye_line_match`).
   - **Cámara Sellada en 6 Capas (Cero Adjetivos Vagos)**: nunca escribas "cinematic cool epic shot"; especifica lente en mm (`40mm`, `85mm`), velocidad (`1.2 m/s`), trayectoria (`steadicam forward push` / `vertical crane rise`), profundidad `FG/MG/BG` con referencia de escala humana y punto exacto de reposo final.
   - **Auditoría Automática (`audit_film_continuity`)**: todo guion es evaluado antes y después de producir (`continuity_score >= 95/100`) validando Ingredientes, LUT, puente de frames, eje de 180°, cámara concreta y puentes de audio.
"""

GOOGLE_FLOW_CINEMA_LESSONS: tuple[dict[str, str], ...] = (
    {
        "topic": "Consistencia Total de Pelicula con Triple Ingredient Lock en Google Flow",
        "knowledge": "Para mantener rostro, vestuario, textura fílmica y colorimetría idénticos durante toda una película en Google Flow, el Plano 1 debe abrir en Ingredients to Video bloqueando tres referencias: @protagonist (ficha física y ropa), @location (arquitectura/terreno) y @style_lut (iluminación motivada y LUT constante por acto).",
    },
    {
        "topic": "Transiciones Impecables con Frames to Video Extend y Jump to",
        "knowledge": "Nunca encadenes cortes bruscos con Text to Video cuando haya personajes: usa Extend para acción ininterrumpida, Frames to Video arrastrando el end_frame_anchor del plano anterior como First Frame (match-cut, whip-pan bridge, foreground wipe, light bridge) y Jump to únicamente en cambios de acto con puente sonoro J-cut.",
    },
    {
        "topic": "Eje de 180 Grados y Regla de Escala Cinematografica",
        "knowledge": "Mantén la misma dirección de pantalla (screen_direction, ej. left_to_right) dentro de cada acto para evitar desorientación espacial al espectador, e incluye siempre capas FG/MG/BG con una referencia humana o arquitectónica real que comunique escala monumental.",
    },
    {
        "topic": "Camara Sellada en 6 Capas sin Adjetivos Vagos para Veo 3.1",
        "knowledge": "En prompts de cine para Veo 3/3.1 sustituye adjetivos vacíos ('epic', 'cool', 'awesome') por especificaciones ópticas y físicas medibles: distancia focal en mm, velocidad de cámara en m/s, eje exacto, luz práctica motivada de fuente única, estado de inicio Frame 0 y estado final estable listo para enganchar al siguiente fotograma.",
    },
    {
        "topic": "Auditoria Programatica de Continuidad audit_film_continuity",
        "knowledge": "Antes de lanzar la automatización en Chrome, NOVA ejecuta audit_film_continuity sobre el plan JSON para verificar 6 invariantes sobre 100 puntos: Ingredients en Plano 1, bloqueo de LUT/@protagonist, integridad de cadena de transiciones, respeto al eje 180°, gramática de cámara concreta y puentes de audio sincronizados.",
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


def _resolve_projects_root(
    sandbox: PathSandbox | None,
    *,
    folder_name: str,
    output_root: str | Path | None = None,
) -> Path:
    if output_root is not None and str(output_root).strip():
        raw_p = Path(output_root)
        if sandbox is not None:
            return sandbox.validate(raw_p, require_exists=False)
        return raw_p.resolve()
    if sandbox is not None and sandbox.allowed_roots:
        for root in sandbox.allowed_roots:
            if root.name.lower() == "workspace":
                return (root / folder_name).resolve()
        return (sandbox.allowed_roots[0] / folder_name).resolve()
    return (Path("data") / "workspace" / folder_name).resolve()


def _resolve_anime_projects_root(sandbox: PathSandbox | None, output_root: str | Path | None = None) -> Path:
    return _resolve_projects_root(sandbox, folder_name="anime_projects", output_root=output_root)


def _resolve_film_projects_root(sandbox: PathSandbox | None, output_root: str | Path | None = None) -> Path:
    return _resolve_projects_root(sandbox, folder_name="film_projects", output_root=output_root)


def _fold_ascii_lower(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", (text or "").lower())
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def _format_mmss(total_s: int) -> str:
    mins = max(0, int(total_s)) // 60
    secs = max(0, int(total_s)) % 60
    return f"{mins}:{secs:02d}"


_EXPLICIT_STYLE_TOKENS = frozenset({
    "cyberpunk", "trigger", "ghibli", "shinkai", "seinen", "kyoani", "shonen",
    "goku", "dragon ball", "naruto", "one piece", "bleach", "multiverso",
})
_EXPLICIT_CINEMA_TOKENS = frozenset({
    "imax",
    "live action",
    "live-action",
    "fotorrealista",
    "hollywood",
    "sci-fi",
    "scifi",
    "ciencia ficcion",
    "astronauta",
    "europa",
    "noir",
    "neo-noir",
    "documental",
    "animacion 3d",
    "render 3d",
    "pixar",
    "dreamworks",
    "3d",
    "persecucion",
})
_VAGUE_CAMERA_RE = re.compile(
    r"\b(?:epic\s+shot|cool\s+camera|awesome|cinematic\s+vibe|make\s+it\s+cinematic|amazing\s+shot)\b",
    flags=re.IGNORECASE,
)
_CLIP_DURATION_HINT_RE = re.compile(
    r"\b(?:clips?|planos?|tomas?)\s+(?:de\s+)?(\d{1,2})\s*(?:seg|segundos?|s)\b",
    flags=re.IGNORECASE,
)
_FAST_15S_RE = re.compile(r"\b15\s*(?:s|seg|segundos?)\b", flags=re.IGNORECASE)
_UN_MINUTO_RE = re.compile(r"\bun\s+minuto\b", flags=re.IGNORECASE)
_FAST_SPEED_WORDS = ("rapido", "acelera", "modo rapido")

_COPYRIGHT_SAFE_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bDragon\s+Ball\s+(?:Super|Z|GT)\b", re.IGNORECASE), "classic martial-arts shonen anime realm"),
    (re.compile(r"\bDragon\s+Ball\b", re.IGNORECASE), "classic martial-arts shonen anime realm"),
    (re.compile(r"\bNaruto\s+Shippuden\b", re.IGNORECASE), "shinobi ninja anime realm"),
    (re.compile(r"\bNaruto\s+Uzumaki\b", re.IGNORECASE), "blonde spiky-haired young shinobi in orange and black jacket with metal headband"),
    (re.compile(r"\bSon\s+Goku\b", re.IGNORECASE), "spiky-haired martial-arts warrior in an orange and indigo gi"),
    (re.compile(r"\bGoku\b", re.IGNORECASE), "spiky-haired martial-arts warrior in an orange and indigo gi"),
    (re.compile(r"\bVegeta\b", re.IGNORECASE), "proud spiky-haired rival warrior in blue and white battle armor"),
    (re.compile(r"\bSasuke\s+Uchiha\b|\bSasuke\b", re.IGNORECASE), "dark-haired stoic shinobi swordsman in high-collar indigo tunic"),
    (re.compile(r"\bNaruto\b", re.IGNORECASE), "blonde spiky-haired young shinobi warrior in an orange jacket"),
    (re.compile(r"\bNagato\b|\bAkatsuki\b", re.IGNORECASE), "crimson-cloud-cloaked mysterious leader with concentric ringed eyes"),
    (re.compile(r"\bMadara\b", re.IGNORECASE), "long-haired ancient armored shinobi warlord"),
    (re.compile(r"\bMonkey\s+D\.?\s+Luffy\b|\bLuffy\b", re.IGNORECASE), "straw-hatted carefree young pirate captain in a red vest"),
    (re.compile(r"\bRoronoa\s+Zoro\b|\bZoro\b", re.IGNORECASE), "green-haired three-sword pirate swordsman"),
    (re.compile(r"\bOne\s+Piece\b", re.IGNORECASE), "grand pirate ocean adventure anime realm"),
    (re.compile(r"\bIchigo\s+Kurosaki\b|\bIchigo\b", re.IGNORECASE), "orange-haired spirit swordsman in a black kimono holding an oversized blade"),
    (re.compile(r"\bBleach\b", re.IGNORECASE), "spirit-blade soul realm anime universe"),
    (re.compile(r"\bAttack\s+on\s+Titan\b|\bShingeki\s+no\s+Kyojin\b", re.IGNORECASE), "walled-city colossal-giant dark anime universe"),
    (re.compile(r"\bDemon\s+Slayer\b|\bKimetsu\s+no\s+Yaiba\b", re.IGNORECASE), "historical blade-hunter anime universe"),
    (re.compile(r"\bJujutsu\s+Kaisen\b", re.IGNORECASE), "modern supernatural sorcerer anime universe"),
    (re.compile(r"\bMy\s+Hero\s+Academia\b", re.IGNORECASE), "superpowered academy anime universe"),
    (re.compile(r"\bAldea\s+Oculta\s+de\s+la\s+Hoja\b|\bHidden\s+Leaf\s+Village\b|\bKonoha\b", re.IGNORECASE), "wooden hillside shinobi village surrounded by ancient forest"),
    (re.compile(r"\bGrand\s+Line\b", re.IGNORECASE), "stormy charted ocean of fantastical islands"),
    (re.compile(r"\bSoul\s+Society\b", re.IGNORECASE), "traditional white-walled celestial spirit city"),
    (re.compile(r"\bNamek\b", re.IGNORECASE), "emerald-skied alien planet with twin suns"),
    (re.compile(r"\bStudio\s+Ghibli\b|\bGhibli\b", re.IGNORECASE), "hand-painted watercolor theatrical fantasy anime"),
    (re.compile(r"\bMakoto\s+Shinkai\b|\bShinkai\b", re.IGNORECASE), "photorealistic painted-sky theatrical anime"),
    (re.compile(r"\bStudio\s+Trigger\b|\bEdgerunners\b", re.IGNORECASE), "bold stylized neon cyberpunk anime"),
    (re.compile(r"\bKyoto\s+Animation\b|\bKyoAni\b", re.IGNORECASE), "expressive character-driven theatrical 2D anime"),
    (re.compile(r"\bPixar\b|\bDreamWorks\b|\bDisney\b", re.IGNORECASE), "feature theatrical 3D CGI animation studio"),
    (re.compile(r"\bSpider-?Man\b", re.IGNORECASE), "masked acrobatic urban vigilante in red-and-blue suit"),
    (re.compile(r"\bBatman\b", re.IGNORECASE), "caped dark nocturnal vigilante in armored cowl"),
    (re.compile(r"\bSuperman\b", re.IGNORECASE), "caped flying solar-powered hero"),
    (re.compile(r"\bIron\s+Man\b", re.IGNORECASE), "armored crimson-and-gold exo-suit engineer"),
    (re.compile(r"\bDarth\s+Vader\b", re.IGNORECASE), "tall black-armored cloaked dark space commander"),
    (re.compile(r"\bHarry\s+Potter\b", re.IGNORECASE), "bespectacled young wand-wielding wizard in dark academy robes"),
    (re.compile(r"\bHogwarts\b", re.IGNORECASE), "candlelit gothic highland wizard castle"),
    (re.compile(r"\bGotham\b", re.IGNORECASE), "rain-slicked gothic nocturnal metropolis"),
    (re.compile(r"\bPikachu\b", re.IGNORECASE), "small golden-yellow electric forest creature"),
    (re.compile(r"\bMarvel\b|\bAvengers\b|\bDC\s+Comics\b", re.IGNORECASE), "heroic cinematic action universe"),
    (re.compile(r"\bStar\s+Wars\b", re.IGNORECASE), "epic space-opera galaxy"),
    (re.compile(r"\bBBC\s+Earth\b|\bNational\s+Geographic\b", re.IGNORECASE), "prestige natural-history theatrical documentary"),
    (re.compile(r"\bKodak\s*5219\b|\bKodak\b", re.IGNORECASE), "35mm photochemical cinema film stock"),
    (re.compile(r"\bIMAX\b", re.IGNORECASE), "large-format 65mm theatrical cinema"),
    (re.compile(r"\bAlexa\s*65\b", re.IGNORECASE), "large-format 65mm digital cinema camera"),
    (re.compile(r"\bGore-?Tex\b", re.IGNORECASE), "weatherproof technical shell"),
)


def _build_copyright_safe_visual_prompt(prompt: str) -> str:
    """Rewrites trademarked franchise/character/studio names into copyright-safe visual descriptions."""
    text = str(prompt or "").strip()
    if not text:
        return ""
    safe = text
    for pattern, replacement in _COPYRIGHT_SAFE_REPLACEMENTS:
        safe = pattern.sub(replacement, safe)
    safe = re.sub(r"[ \t]{2,}", " ", safe).strip()
    if "original visual design, no trademarked logos or watermarks" not in safe.lower():
        safe = f"{safe} [Safety: original visual design, no trademarked logos or watermarks]"
    return safe


def _infer_clip_seconds(raw_text: str) -> int:
    low = _fold_ascii_lower(raw_text)
    m_clip = _CLIP_DURATION_HINT_RE.search(low)
    if m_clip:
        val = _safe_nonneg_int(m_clip.group(1), 8)
        if MIN_CLIP_SECONDS <= val <= MAX_CLIP_SECONDS:
            return val
    if _FAST_15S_RE.search(low) or any(tok in low for tok in _FAST_SPEED_WORDS):
        return 15
    return 8


def infer_anime_style(topic: str) -> str:
    low = _fold_ascii_lower(topic)
    best_key = "cinematic_shinkai"
    best_score = 0
    for key, spec in ANIME_STYLE_PRESETS.items():
        score = 0
        for kw in spec["keywords"]:
            kw_norm = _fold_ascii_lower(kw)
            if kw_norm in low:
                score += 3 if kw_norm in _EXPLICIT_STYLE_TOKENS else 1
        if score > best_score:
            best_score = score
            best_key = key
    return best_key


def infer_cinema_style(topic: str) -> str:
    """Infers the best cinematic or animation preset in Google Flow for a movie/video request."""
    low = _fold_ascii_lower(topic)
    mentions_anime = any(tok in low for tok in ("anime", "sakuga", "shonen", "shinkai", "ghibli", "seinen", "kyoani"))
    best_key = "cinematic_live_action"
    best_score = 0.0
    for key, spec in ALL_FLOW_STYLE_PRESETS.items():
        is_cinema = key in CINEMA_STYLE_PRESETS
        score = 0.0
        seen_kw: set[str] = set()
        for kw in spec["keywords"]:
            kw_norm = _fold_ascii_lower(kw)
            if kw_norm in seen_kw:
                continue
            seen_kw.add(kw_norm)
            if re.search(rf"(?<!\w){re.escape(kw_norm)}(?!\w)", low):
                if is_cinema and kw_norm in _EXPLICIT_CINEMA_TOKENS:
                    score += 4.0
                elif (not is_cinema) and kw_norm in _EXPLICIT_STYLE_TOKENS:
                    score += 4.0
                else:
                    score += 1.0
        if score > 0:
            if is_cinema and not mentions_anime:
                score += 0.5
            elif (not is_cinema) and mentions_anime:
                score += 4.0
        if score > best_score:
            best_score = score
            best_key = key
    if mentions_anime and best_key not in ANIME_STYLE_PRESETS:
        if any(k in low for k in ("viaj", "pelea", "aventura", "lucha", "batalla", "poder")):
            return "shonen_action"
        return "cinematic_shinkai"
    return best_key


def _extract_common_flow_request_fields(raw_text: str) -> dict[str, Any]:
    clean = (raw_text or "").strip()
    low = clean.lower()

    duration_s = 120
    m_hm = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:minuto|minutos|min)\b", low)
    if m_hm:
        mins = float(m_hm.group(1).replace(",", "."))
        m_extra_sec = re.search(r"\b(?:y|con)\s*(\d+)\s*(?:seg|segundo|segundos)\b", low)
        extra_s = int(m_extra_sec.group(1)) if m_extra_sec else 0
        duration_s = int(round(mins * 60.0)) + extra_s
    elif _UN_MINUTO_RE.search(low):
        m_extra_sec = re.search(r"\b(?:y|con)\s*(\d+)\s*(?:seg|segundo|segundos)\b", low)
        extra_s = int(m_extra_sec.group(1)) if m_extra_sec else 0
        duration_s = 60 + extra_s
    else:
        low_no_clip_hint = _CLIP_DURATION_HINT_RE.sub(" ", low)
        m_sec = re.search(r"(\d+)\s*(?:seg|segundo|segundos|s\b)\b", low_no_clip_hint)
        if m_sec:
            duration_s = int(m_sec.group(1))
    duration_s = max(16, min(600, duration_s))

    aspect_ratio = "9:16" if any(k in low for k in ("vertical", "9:16", "short", "shorts", "tiktok", "reel", "reels")) else "16:9"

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
            "planificar",
            "sin abrir chrome",
            "en borrador",
        )
    )
    return {
        "clean": clean,
        "low": low,
        "duration_seconds": duration_s,
        "aspect_ratio": aspect_ratio,
        "profile_hint": profile_hint,
        "mode": "plan_only" if wants_plan_only else "automate",
    }


def parse_anime_request_params(raw_text: str) -> dict[str, Any]:
    """Extracts topic, duration in seconds (2m=120s+), aspect ratio, style, profile hint, and mode."""
    base = _extract_common_flow_request_fields(raw_text)
    clean = str(base["clean"])
    style = infer_anime_style(clean)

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
        "duration_seconds": base["duration_seconds"],
        "aspect_ratio": base["aspect_ratio"],
        "style": style,
        "profile_hint": base["profile_hint"],
        "mode": base["mode"],
    }


def parse_cinema_request_params(raw_text: str) -> dict[str, Any]:
    """Extracts cinema production parameters (style, seamless transition mode, duration, aspect ratio)."""
    base = _extract_common_flow_request_fields(raw_text)
    clean = str(base["clean"])
    low = _fold_ascii_lower(clean)
    style = infer_cinema_style(clean)

    transition_style = "seamless_film"
    if any(k in low for k in ("frenetico", "whip", "persecucion", "vertiginoso", "rapido")):
        transition_style = "kinetic_whip"
    elif any(k in low for k in ("plano secuencia", "contemplativo", "lento", "observacional")):
        transition_style = "contemplative_long_take"

    clip_seconds = _infer_clip_seconds(clean)

    topic = clean
    topic = re.sub(
        r"^(?:por\s+favor\s+)?(?:(?:nova|jarvis)[,\s]+)?(?:delega\s+a[l]?\s+director\w*\s+de\s+cine\s*(?:en\s+google\s+flow)?\s+)?"
        r"(?:usa\s+google\s+flow\s+(?:para|y)\s+|en\s+google\s+flow\s+)?"
        r"(?:genera|generar|crea|crear|haz|hacer|produce|producir|dirige|dirigir|automatiza|automatizar|dise[nñ]a|dise[nñ]ar|piensa|imagina|planifica|planificar)\s+",
        "",
        topic,
        flags=re.IGNORECASE,
    )
    topic = re.sub(
        r"^(?:un|una|el|la|los|las)?\s*(?:anime|video|videos|pel[ií]cula|cortometraje|corto|tr[aá]iler|trailer|escena|comercial|secuencia)\s+"
        r"(?:estilo\s+anime|cinematogr[aá]fic[oa]|consistente|como\s+una\s+pel[ií]cula|neo-?noir|live-?\s*action|documental|3d)?\s*(?:de\s+anime\s*)?",
        "",
        topic.strip(),
        flags=re.IGNORECASE,
    )
    topic = re.sub(
        r"\b(?:en\s+google\s+flow|con\s+google\s+flow|usando\s+google\s+flow|en\s+chrome|"
        r"con\s+transiciones\s+impecables|transiciones\s+impecables|como\s+una\s+pel[ií]cula|"
        r"(?:con\s+)?(?:clips?|planos?|tomas?)\s+de\s+\d+\s*(?:segundos?|seg|s)|"
        r"(?:de\s+)?un\s+minuto|"
        r"(?:de\s+)?\d+(?:[.,]\d+)?\s*(?:minutos?|min|segundos?|seg)(?:\s+o\s+m[aá]s)?|"
        r"en\s+formato\s+(?:vertical|horizontal|16:9|9:16)|en\s+borrador|sin\s+abrir\s+chrome)\b",
        " ",
        topic,
        flags=re.IGNORECASE,
    )
    topic = re.sub(r"^\s*(?:de|sobre|acerca\s+de)\s+", "", topic.strip(), flags=re.IGNORECASE)
    topic = re.sub(r"\s+", " ", topic).strip(" .,:;\"'¿?¡!-")
    if len(topic) < 4:
        topic = "Película cinematográfica original de continuidad perfecta"

    return {
        "topic": topic,
        "duration_seconds": base["duration_seconds"],
        "clip_seconds": clip_seconds,
        "aspect_ratio": base["aspect_ratio"],
        "style": style,
        "transition_style": transition_style,
        "profile_hint": base["profile_hint"],
        "mode": base["mode"],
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


def _map_custom_beats_to_shots(custom_beats: list[str], total_shots: int) -> dict[int, str]:
    """Distributes user-specified scene directives evenly across shots without dropping any beat."""
    if not custom_beats or total_shots <= 0:
        return {}
    buckets: dict[int, list[str]] = {}
    n_cb = len(custom_beats)
    for k, text in enumerate(custom_beats):
        shot_idx = min(total_shots - 1, int((k * total_shots) // n_cb))
        buckets.setdefault(shot_idx, []).append(text)
    return {idx: "; ".join(items) for idx, items in buckets.items()}


def _build_deterministic_cinema_beats(
    *,
    topic: str,
    total_shots: int,
    preset: dict[str, Any],
    character_notes: str,
    audio_language: str,
    custom_beats: list[str] | None = None,
) -> dict[str, Any]:
    """Generates cohesive 4-Act cinema narrative beats with 6-layer camera specs and frame-chain anchors."""
    arch = preset["archetype"]
    topic_tail = f" protagonizado por la figura descrita en '{topic}'" if topic and "pelicula" not in _fold_ascii_lower(topic)[:10] else ""
    protag_es = character_notes.strip() or f"{arch['protagonist']}{topic_tail}"
    protag_en = (
        f"{arch['protagonist_en']} (hero subject aligned with '{topic}')"
        if topic and len(topic) < 110
        else arch["protagonist_en"]
    )
    wardrobe_en = str(arch.get("wardrobe_en") or protag_en)
    env_en = arch["environment_en"]
    motif = arch["motif"]
    lens_kit = str(preset.get("lens_kit") or "40mm anamorphic prime & 85mm close-up")

    creative_vision = {
        "titulo_sugerido": f"Película Google Flow: {topic.capitalize()}",
        "premisa_es": (
            f"En un mundo donde {arch['environment']}, {protag_es} sigue el rastro de {motif} "
            f"en torno a '{topic}', manteniendo coherencia total de rostro, vestuario y dirección visual de película en 4 actos."
        ),
        "tema_emocional": "Resiliencia humana frente a lo inmenso y conexión visual continua entre cada corte",
        "simbolismo_visual": motif,
        "giro_narrativo": (
            "En el Acto 3 un puente lumínico revela que la señal perseguida proviene del propio objeto clave conservado desde el Plano 1."
        ),
        "propuesta_creativa_alternativa": (
            "Versión alternativa sugerida por NOVA: rodar el Acto 1 en cámara observacional teleobjetivo (85mm) y liberar gran angular (28mm) únicamente en el clímax."
        ),
    }

    # (act_lbl, title_es, lens_mm, framing, depth_layers, action_en, cam_en, light_en, audio_en, anchor_end_en)
    cinema_beats: list[tuple[str, str, str, str, str, str, str, str, str, str]] = [
        (
            "Acto 1 · Apertura y Escala",
            "Plano maestro de escala humana y Frame 0 póster",
            "28mm anamorphic",
            "Wide establishing shot",
            "FG dark weathered basalt pillar / MG @protagonist striding left-to-right / BG towering illuminated architecture and mist",
            f"@protagonist crosses left-to-right toward the edge of {env_en}, wind lifting coat collar cleanly while looking ahead",
            "28mm wide anamorphic crane descend at 0.9 m/s from elevated scale silhouette down to shoulder level, settling motionless",
            preset["palette_lock"],
            f"motivated natural environment room-tone, crisp spatialized footsteps, subtle warm {audio_language} prologue voiceover",
            f"@protagonist seen in three-quarter back-left profile centered on the horizontal rail of {env_en}",
        ),
        (
            "Acto 1 · Apertura y Escala",
            "Empalme continuo hacia el gesto y objeto simbólico",
            "50mm prime",
            "Medium close-up",
            "FG rail edge softly defocused / MG @protagonist raising right gloved hand / BG out-of-focus practical rim lamps",
            "@protagonist pauses stride and lifts key tactile prop toward the single warm directional rim light, catching subtle metallic glint",
            "50mm eye-level steadicam push-in at 0.5 m/s matching hand lift left-to-right and locking steady on wrist detail",
            preset["palette_lock"],
            "leather glove creak, quiet resonant metallic click, subtle inhale, low string sustain",
            "@protagonist torso and right hand holding glowing prop in crisp left-side key lighting",
        ),
        (
            "Acto 1 · Apertura y Escala",
            "Match-cut por primer plano hacia el rostro y mirada",
            "85mm close-up prime",
            "Tight close-up",
            "FG blurred prop edge / MG crisp eyes and brow of @protagonist / BG creamy optical bokeh of glowing practicals",
            "@protagonist shifts eyes steadily from the prop toward upper-right horizon with controlled jaw tension",
            "85mm tripod-mounted slow micro-dolly forward 0.25 m/s isolating eye catchlight and coming to complete rest",
            preset["palette_lock"],
            "heartbeat room tone, sharp ambient wind drop, faint harmonic note crossing cut",
            "tight 85mm close-up of @protagonist face catching amber highlight across left cheekbone",
        ),
        (
            "Acto 2 · Tensión y Travesía",
            "Barrido por primer plano hacia corredor en movimiento",
            "40mm anamorphic",
            "Medium tracking shot",
            "FG passing steel support column wiping frame / MG @protagonist walking purposefully left-to-right / BG deep backlit corridor",
            "@protagonist walks past vertical foreground pillar into the deeper threshold while coat hems sway naturally",
            "40mm stabilized gimbal lateral track at 1.4 m/s gliding right behind left shoulder and landing at doorway threshold",
            f"{preset['palette_lock']}, stronger single-source side key contrast",
            "measured echo of footsteps in cavernous space, fabric swish, distant mechanical hum",
            "@protagonist pausing beside illuminated steel doorway frame on left third",
        ),
        (
            "Acto 2 · Tensión y Travesía",
            "Lectura espacial y giro de mirada (Eyeline Match)",
            "65mm medium prime",
            "Over-the-shoulder medium",
            "FG @protagonist dark shoulder on left edge / MG glowing beacon and structural depth ahead / BG atmospheric dust shafts",
            "@protagonist leans subtly inward to inspect subtle surface resonance pulsing across the far terminal console",
            "65mm locked shoulder-height subtle arc 10 degrees clockwise, holding horizontal stability until rest",
            "motivated directional key illumination illuminating dust motes in midair",
            "soft electronic sonar pulse, quiet exhale, tense cello ostinato rising",
            "@protagonist framed over-the-left-shoulder staring forward into bright console reflection",
        ),
        (
            "Acto 2 · Tensión y Travesía",
            "Aceleración física con puente whip-pan",
            "35mm chase prime",
            "Dynamic medium wide",
            "FG sparks and rushing pavement texture / MG @protagonist breaking into determined forward stride / BG receding structural lights",
            "@protagonist pivots left-to-right and accelerates along the catwalk as environmental haze swirls past",
            "35mm stabilized gimbal chase push at 2.1 m/s culminating in a clean horizontal whip-pan right toward light streak",
            "high-contrast rim streaks with warm tungsten flares against cool shadows",
            "rushing coat air snap, rhythmic hurried boots on grating, rising percussive pulse",
            "kinetic horizontal light streak matching @protagonist right-edge motion blur",
        ),
        (
            "Acto 3 · Clímax y Puente Lumínico",
            "Puente de luz e impacto visual central",
            "28mm IMAX wide",
            "Monumental wide scale",
            "FG tiny human silhouette of @protagonist / MG surging radiant horizon arc / BG vast colossal environment structure",
            "@protagonist reaches summit point and raises key artifact as the distant light source erupts cleanly into synchronized horizon glow",
            "28mm majestic vertical crane rise at 1.6 m/s pulling diagonally up and wide while preserving crisp subject scale",
            "single radiant rim light casting crisp volumetric beam across dark silhouettes",
            "deep sub-bass impact bloom, brief vacuum hush, soaring brass and crystalline chime",
            "@protagonist standing tall centered beneath clean backlit vertical light column",
        ),
        (
            "Acto 3 · Clímax y Puente Lumínico",
            "Descompresión en cámara lenta y resolución física",
            "50mm anamorphic prime",
            "Heroic medium shot",
            "FG gently drifting atmospheric dust particles / MG @protagonist steady centered breathing / BG clearing illuminated sky",
            "@protagonist lowers shoulders slowly with calm determination as glowing embers settle around untouched wardrobe",
            "50mm floating dolly pull-back at 0.6 m/s at 48fps smooth cadence gliding into balanced symmetry",
            "balanced golden rim and clean fill clarifying every fabric detail",
            "resonant warm chord tail, gentle subsiding breeze, subtle fabric settle",
            "@protagonist calm centered waist-up framing bathed in balanced warm key light",
        ),
        (
            "Acto 4 · Epílogo Inolvidable",
            "Cierre contemplativo y desvanecimiento armónico",
            "85mm portrait prime",
            "Closing medium close-up",
            "FG soft out-of-focus foreground glint / MG @protagonist looking serenely toward light / BG sweeping deep horizon",
            "@protagonist shares subtle knowing glance as the symbolic motif reflects warmly across clear horizon light",
            "85mm ultra-slow pedestal tilt upward at 0.3 m/s leaving protagonist below frame toward luminous open sky",
            "warm photochemical final sunset glow matching opening LUT",
            f"intimate solo acoustic motif and final reflective {audio_language} line fading smoothly into natural horizon tone",
            "clean open lit sky at golden horizon equilibrium",
        ),
    ]

    custom_map = _map_custom_beats_to_shots(
        [str(x).strip() for x in (custom_beats or []) if str(x).strip()],
        total_shots,
    )
    shots_meta: list[dict[str, Any]] = []
    for idx in range(total_shots):
        tpl_idx = min(len(cinema_beats) - 1, int((idx / max(1, total_shots - 1)) * (len(cinema_beats) - 1)))
        if idx == 0:
            tpl_idx = 0
        elif idx == total_shots - 1:
            tpl_idx = len(cinema_beats) - 1
        act_lbl, title_es, lens_mm, framing, depth_layers, action_en, cam_en, light_en, audio_en, end_anchor = cinema_beats[tpl_idx]
        sub_label = f" (Toma {idx + 1})" if total_shots > len(cinema_beats) else ""
        resolved_title = f"{title_es}{sub_label}"
        resolved_action = f"{action_en} (story motif: {topic})"
        resolved_notes = (
            f"Mantener identidad de @protagonist ({lens_mm}) y eje 180° left_to_right; "
            f"revisar último frame antes de encadenar plano {idx + 2}."
        )
        cb_txt = custom_map.get(idx, "")
        if cb_txt:
            safe_cb = _VAGUE_CAMERA_RE.sub("dynamic calibrated", cb_txt)
            resolved_title = f"{title_es}: {cb_txt[:72]}"
            resolved_action = f"@protagonist enacts key scene beat ({safe_cb}); {resolved_action}"
            resolved_notes = f"Directiva de escena personalizada: {cb_txt}. {resolved_notes}"
        beat_entry: dict[str, Any] = {
            "act": act_lbl,
            "title_es": resolved_title,
            "lens_mm": lens_mm,
            "framing": framing,
            "depth_layers": depth_layers,
            "action_en": resolved_action,
            "camera_move": cam_en,
            "lighting_palette": light_en,
            "audio_cues": audio_en,
            "end_frame_anchor": end_anchor,
            "director_notes_es": resolved_notes,
        }
        if cb_txt:
            beat_entry["custom_beat"] = cb_txt
        shots_meta.append(beat_entry)

    return {
        "creative_vision": creative_vision,
        "protagonist_name": "Protagonista Cinematográfico",
        "protagonist_visual_es": protag_es,
        "protagonist_visual_en": protag_en,
        "wardrobe_en": wardrobe_en,
        "environment_en": env_en,
        "lens_kit": lens_kit,
        "beats": shots_meta,
    }


def _parse_json_from_llm_result(res: dict[str, Any]) -> dict[str, Any] | None:
    if not res.get("ok"):
        return None
    if isinstance(res.get("json"), dict):
        return dict(res["json"])
    raw_txt = str(res.get("text") or "").strip()
    if not raw_txt:
        return None
    raw_txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_txt, flags=re.IGNORECASE | re.DOTALL).strip()
    m_obj = re.search(r"\{.*\}", raw_txt, flags=re.DOTALL)
    if not m_obj:
        return None
    try:
        parsed = json.loads(m_obj.group(0))
        return dict(parsed) if isinstance(parsed, dict) else None
    except Exception:
        return None


def _sanitize_llm_beats(
    raw_beats: list[Any],
    fallback_beats: list[dict[str, Any]],
    total_shots: int,
) -> list[dict[str, Any]]:
    sanitized: list[dict[str, Any]] = []
    for idx in range(total_shots):
        fb = dict(fallback_beats[min(idx, len(fallback_beats) - 1)])
        b_raw = raw_beats[idx] if idx < len(raw_beats) and isinstance(raw_beats[idx], dict) else {}
        merged: dict[str, Any] = {**fb}
        for k in ("act", "title_es", "lens_mm", "framing", "depth_layers", "action_en", "camera_move", "lighting_palette", "audio_cues", "end_frame_anchor", "director_notes_es"):
            val = str(b_raw.get(k) or "").strip()
            if val:
                merged[k] = val
        if _VAGUE_CAMERA_RE.search(str(merged.get("camera_move") or "")):
            merged["camera_move"] = fb["camera_move"]
        if _VAGUE_CAMERA_RE.search(str(merged.get("action_en") or "")):
            merged["action_en"] = _VAGUE_CAMERA_RE.sub("dynamic calibrated", str(merged["action_en"]))
        if "@protagonist" not in str(merged.get("action_en") or ""):
            merged["action_en"] = f"@protagonist: {merged['action_en']}"
        cb_txt = str(fb.get("custom_beat") or "").strip()
        if cb_txt:
            merged["custom_beat"] = cb_txt
            safe_cb = _VAGUE_CAMERA_RE.sub("dynamic calibrated", cb_txt)
            if safe_cb.lower() not in str(merged.get("action_en") or "").lower():
                merged["action_en"] = f"{merged['action_en']} — key scene beat: {safe_cb}"
            if cb_txt.lower() not in str(merged.get("director_notes_es") or "").lower():
                merged["director_notes_es"] = f"Directiva de escena personalizada: {cb_txt}. {merged['director_notes_es']}"
        sanitized.append(merged)
    return sanitized


def _try_llm_creative_concept(
    *,
    router: Any,
    topic: str,
    total_shots: int,
    style_label: str,
    character_notes: str,
    audio_language: str,
    is_cinema: bool = False,
    clip_seconds: int = 8,
    custom_beats: list[str] | None = None,
) -> dict[str, Any] | None:
    if router is None or getattr(router, "offline_only", True):
        return None
    role_hdr = (
        "Eres director cinematográfico experto en Google Flow (Veo 3.1) para películas consistentes y transiciones impecables."
        if is_cinema
        else "Eres directora creativa de anime experta en Google Flow (Veo 3.1)."
    )
    extra_beat_fields = (
        ', "lens_mm", "framing", "depth_layers", "end_frame_anchor"' if is_cinema else ""
    )
    custom_beats_block = ""
    clean_cb = [str(x).strip() for x in (custom_beats or []) if str(x).strip()]
    if clean_cb:
        numbered = "\n".join(f"  {idx + 1}. {b}" for idx, b in enumerate(clean_cb))
        custom_beats_block = f"\nMomentos narrativos obligatorios pedidos por el usuario (intégralos en orden):\n{numbered}\n"
    craft_rules = (
        "Reglas obligatorias:\n"
        "- Respeta fielmente al personaje, universo(s) y viaje exacto pedido en el tema (si el usuario nombra personajes/animes como Goku, Naruto, One Piece, Bleach, etc., inclúyelos directamente).\n"
        "- Todo 'action_en' debe mencionar '@protagonist' y continuar visualmente desde la toma previa.\n"
        "- Todo 'camera_move' debe indicar lente en mm, movimiento y velocidad concreta (PROHIBIDO usar 'epic shot', 'cool camera', 'awesome', 'cinematic vibe').\n"
        "- Mantén exactamente 4 Actos con narrativa coherente de película de principio a fin."
    )
    prompt = (
        f"{role_hdr}\n"
        f"Tema pedido por el usuario: {topic}\n"
        f"Estilo: {style_label} | Planos totales necesarios: {total_shots} (de ~{clip_seconds}s c/u) | Idioma de narración/audio: {audio_language}\n"
        f"Notas de personaje: {character_notes or 'Diseña al protagonista fiel al tema pedido y mantenlo idéntico'}\n"
        f"{custom_beats_block}\n"
        f"{craft_rules}\n"
        "Devuelve ÚNICAMENTE JSON válido con las claves exactas:\n"
        "{\n"
        '  "creative_vision": {"titulo_sugerido": "...", "premisa_es": "...", "tema_emocional": "...", "simbolismo_visual": "...", "giro_narrativo": "...", "propuesta_creativa_alternativa": "..."},\n'
        '  "protagonist_visual_es": "descripción visual fiel al tema",\n'
        '  "protagonist_visual_en": "immutable English character appearance and outfit anchor",\n'
        '  "wardrobe_en": "immutable English outfit and iconic props lock",\n'
        '  "environment_en": "primary English environment anchor",\n'
        f'  "beats": [{total_shots} objetos concisos con "act", "title_es", "action_en", "camera_move", "lighting_palette", "audio_cues", "director_notes_es"{extra_beat_fields}]\n'
        "}"
    )
    try:
        res = router.route_and_generate(
            prompt,
            json_schema={"type": "object"},
            max_retries_per_provider=1,
            timeout_s=35.0,
            task_tier="plan",
        )
        payload = _parse_json_from_llm_result(res)
        if not payload or not isinstance(payload.get("beats"), list) or len(payload["beats"]) < min(3, total_shots):
            return None
        return payload
    except Exception:
        return None


def _render_storyboard_markdown(plan: dict[str, Any]) -> str:
    cv = plan.get("creative_vision") or {}
    cb = plan.get("character_bible") or {}
    cont = plan.get("continuity_bible") or {}
    ca = plan.get("continuity_audit") or {}
    est_render = plan.get("estimated_render_seconds")
    render_suffix = (
        f" | **Render estimado:** ~{_format_mmss(int(est_render))} ({int(est_render)}s)"
        if est_render
        else ""
    )
    lines = [
        f"# {cv.get('titulo_sugerido') or plan.get('title')}",
        "",
        f"- **Proyecto:** `{plan['project_slug']}` | **Estilo:** {plan['style_label']}",
        f"- **Duración objetivo:** {plan['duration_seconds']} s ({_format_mmss(plan['duration_seconds'])}) | **Planos:** {plan['total_shots']} x {plan['clip_seconds']}s | **Aspecto:** `{plan['aspect_ratio']}`{render_suffix}",
        f"- **Estudio objetivo:** {plan.get('studio_url') or GOOGLE_FLOW_STUDIO_URL}",
    ]
    if ca:
        lines.append(
            f"- **Auditoría de Continuidad:** `{ca.get('continuity_score', 0)}/100` (Grado `{ca.get('grade', 'N/A')}`) | **Aprobado:** `{ca.get('ok')}`"
        )
    lines.extend([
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
    ])
    if cb.get("style_lut_reference_prompt_en"):
        lines.append(f"- **Style/LUT Sheet Prompt (EN):** `{cb['style_lut_reference_prompt_en']}`")
    if cont:
        lines.extend([
            "",
            "## Biblia de Continuidad Cinematográfica",
            f"- **Eje de Pantalla (Regla 180°):** `{cont.get('screen_direction_axis', 'left_to_right')}`",
            f"- **Kit Óptico:** {cont.get('lens_kit', '')}",
            f"- **LUT / Iluminación Fija:** {cont.get('lut_and_lighting_lock', '')}",
            f"- **Regla de Puentes:** {cont.get('sound_bridge_rule', '')}",
        ])
    lines.extend([
        "",
        "## Escaleta Plano a Plano para Google Flow & Scenebuilder",
        "",
    ])
    for sh in plan.get("shots") or []:
        lines.extend([
            f"### Plano {sh['shot_number']:02d} [{sh['time_range_s']}] — {sh['title_es']} ({sh['act']})",
            f"- **Modo en Google Flow:** `{sh['flow_mode']}` | **Estado:** `{sh['status']}`",
        ])
        if sh.get("transition_from_prev") or sh.get("lens_mm"):
            lines.append(
                f"- **Transición:** `{sh.get('transition_from_prev', '')}` -> `{sh.get('transition_to_next', '')}` | "
                f"**Lente:** {sh.get('lens_mm', '')} | **Eje 180°:** `{sh.get('screen_direction', 'left_to_right')}`"
            )
        if sh.get("start_frame_anchor") or sh.get("end_frame_anchor"):
            lines.append(
                f"- **Anclaje Frame (Inicio -> Fin):** `{sh.get('start_frame_anchor', '')}` -> `{sh.get('end_frame_anchor', '')}`"
            )
        lines.extend([
            f"- **Cámara:** {sh['camera_move']}",
            f"- **Notas de dirección:** {sh['director_notes_es']}",
            "- **Prompt Veo 3/3.1 (EN):**",
            "```text",
            sh["veo_prompt_en"],
            "```",
            "",
        ])
    return "\n".join(lines).strip() + "\n"


_VALID_FLOW_MODES = frozenset({"Ingredients to Video", "Frames to Video", "Extend", "Jump to", "Text to Video"})


def audit_film_continuity(plan: dict[str, Any]) -> dict[str, Any]:
    """Programmatically audits visual identity, frame transitions, 180-axis, sealed camera moves, and audio bridges."""
    shots = list(plan.get("shots") or [])
    cb = dict(plan.get("character_bible") or {})
    is_cinema_v2 = str(plan.get("schema_version") or "") == "2.0" or plan.get("project_type") == "cinema_film"

    passed_checks: list[str] = []
    issues: list[str] = []
    critical_issues: list[str] = []
    recommendations: list[str] = []
    transition_summary: dict[str, int] = {}
    score = 100

    # 1. Opening Ingredients Lock (20 pts)
    if not shots:
        critical_issues.append("El proyecto no contiene ningún plano en 'shots'.")
        return {
            "ok": False,
            "continuity_score": 0,
            "grade": "D",
            "shot_count": 0,
            "transition_summary": {},
            "passed_checks": [],
            "issues": critical_issues,
            "recommendations_es": ["Genera un plan con build_cinema_flow_production_plan antes de ejecutar en Chrome."],
        }

    s1 = shots[0]
    if str(s1.get("flow_mode") or "") != "Ingredients to Video":
        score -= 12
        msg = "El Plano 1 debe iniciar en modo 'Ingredients to Video' para anclar rostro, vestuario y estilo desde Frame 0."
        issues.append(msg)
        critical_issues.append(msg)
    if "@protagonist" not in str(s1.get("veo_prompt_en") or "") and not plan.get("ingredients"):
        score -= 8
        issues.append("El Plano 1 no referencia '@protagonist' ni ingredientes base de continuidad.")
    if not any("Plano 1" in x for x in issues):
        passed_checks.append("opening_ingredients_lock")

    # 2. Reference Sheet & LUT Consistency (20 pts)
    ref_ok = True
    if not str(cb.get("character_sheet_prompt_en") or "").strip():
        score -= 10
        issues.append("Falta 'character_sheet_prompt_en' en 'character_bible'.")
        ref_ok = False
    bad_ref_shots: list[int] = []
    for sh in shots:
        prompt_en = str(sh.get("veo_prompt_en") or "")
        has_style = "[Style:" in prompt_en or "[Medium & LUT:" in prompt_en
        has_ref = "@protagonist" in prompt_en or "@ReferenceLock" in prompt_en or "Ingredients Lock" in prompt_en
        if not (has_style and has_ref):
            bad_ref_shots.append(int(sh.get("shot_number") or 0))
    if bad_ref_shots:
        score -= min(10, 4 * len(bad_ref_shots))
        issues.append(f"Planos sin anclaje explícito de estilo/@protagonist: {bad_ref_shots}.")
        ref_ok = False
    if ref_ok:
        passed_checks.append("reference_and_lut_consistency")

    # 3. Transition Chain Integrity (20 pts)
    trans_ok = True
    has_continuous_bridge = False
    for idx, sh in enumerate(shots):
        fm = str(sh.get("flow_mode") or "")
        transition_summary[fm] = transition_summary.get(fm, 0) + 1
        s_num = int(sh.get("shot_number") or (idx + 1))
        if fm not in _VALID_FLOW_MODES:
            score -= 6
            issues.append(f"Modo Google Flow inválido en Plano {s_num}: '{fm}'.")
            trans_ok = False
        if idx > 0 and fm in ("Extend", "Frames to Video"):
            has_continuous_bridge = True
        if idx > 0 and fm == "Text to Video":
            score -= 6
            issues.append(f"Plano {s_num} usa 'Text to Video' aislado en lugar de 'Extend', 'Frames to Video' o 'Jump to'.")
            trans_ok = False
        if is_cinema_v2:
            t_prev = str(sh.get("transition_from_prev") or "")
            if t_prev not in TRANSITION_PLAYBOOK:
                score -= 4
                issues.append(f"Plano {s_num} carece de 'transition_from_prev' válido del playbook de transiciones.")
                trans_ok = False
            if not str(sh.get("start_frame_anchor") or "").strip() or not str(sh.get("end_frame_anchor") or "").strip():
                score -= 3
                issues.append(f"Plano {s_num} no define ambos anclajes 'start_frame_anchor' y 'end_frame_anchor'.")
                trans_ok = False
    if len(shots) >= 3 and not has_continuous_bridge:
        score -= 8
        issues.append("Faltan puentes continuos ('Extend' o 'Frames to Video') entre planos consecutivos.")
        trans_ok = False
    if trans_ok:
        passed_checks.append("transition_chain_integrity")

    # 4. Screen Direction 180-Degree Rule (15 pts)
    axis_ok = True
    prev_act = ""
    prev_dir = ""
    for sh in shots:
        cur_act = str(sh.get("act") or "")
        cur_dir = str(sh.get("screen_direction") or "").strip()
        if cur_dir in ("left_to_right", "right_to_left"):
            if cur_act == prev_act and prev_dir and cur_dir != prev_dir:
                if str(sh.get("transition_from_prev") or "") != "eye_line_match":
                    score -= 15
                    issues.append(
                        f"Ruptura del eje de 180° en Plano {sh.get('shot_number')} ({prev_dir} -> {cur_dir}) dentro de '{cur_act}'."
                    )
                    axis_ok = False
                    break
            prev_act = cur_act
            prev_dir = cur_dir
        else:
            prev_act = cur_act
    if axis_ok:
        passed_checks.append("screen_direction_180_rule")

    # 5. Sealed Camera Grammar without Vague Adjectives (15 pts)
    cam_ok = True
    for sh in shots:
        s_num = int(sh.get("shot_number") or 0)
        cam_str = str(sh.get("camera_move") or "").strip()
        prompt_en = str(sh.get("veo_prompt_en") or "")
        if not cam_str:
            score -= 8
            issues.append(f"Plano {s_num} no especifica movimiento de cámara concreto.")
            cam_ok = False
            break
        if _VAGUE_CAMERA_RE.search(cam_str) or _VAGUE_CAMERA_RE.search(prompt_en):
            score -= 15
            issues.append(f"Lenguaje de cámara vago en Plano {s_num}: sustituye adjetivos vacíos por lente mm, velocidad y trayectoria.")
            cam_ok = False
            break
    if cam_ok:
        passed_checks.append("sealed_camera_grammar")

    # 6. Audio Bridge Continuity (10 pts)
    audio_ok = True
    for sh in shots:
        p_txt = str(sh.get("veo_prompt_en") or "")
        if ("[Audio:" not in p_txt and "[Audio (" not in p_txt) or not str(sh.get("audio_cues") or "").strip():
            score -= 10
            issues.append(f"Falta puente o pista de audio sincronizado en Plano {sh.get('shot_number')}.")
            audio_ok = False
            break
    if audio_ok:
        passed_checks.append("audio_bridge_continuity")

    final_score = max(0, min(100, int(score)))
    if final_score >= 95:
        grade = "A+"
    elif final_score >= 85:
        grade = "A"
    elif final_score >= 75:
        grade = "B"
    elif final_score >= 60:
        grade = "C"
    else:
        grade = "D"

    if not issues:
        recommendations.append("Continuidad impecable: todos los planos bloquean identidad, eje 180°, puentes de fotograma y audio.")
    else:
        recommendations.append("Corrige las incidencias anteriores antes de iniciar la cola automática en Chrome.")

    return {
        "ok": final_score >= 80 and not critical_issues,
        "continuity_score": final_score,
        "grade": grade,
        "shot_count": len(shots),
        "transition_summary": transition_summary,
        "passed_checks": passed_checks,
        "issues": issues,
        "recommendations_es": recommendations,
    }


def repair_film_continuity(plan: dict[str, Any]) -> dict[str, Any]:
    """Automatically repairs continuity defects detected by `audit_film_continuity` and re-audits the plan."""
    before_audit = audit_film_continuity(plan)
    before_score = int(before_audit.get("continuity_score") or 0)
    shots = list(plan.get("shots") or [])
    fixes: list[str] = []

    if not shots:
        plan["continuity_audit"] = before_audit
        return {
            "ok": False,
            "before_score": before_score,
            "after_score": before_score,
            "fixed_count": 0,
            "fixes_applied": fixes,
            "continuity_audit": before_audit,
        }

    is_cinema_v2 = str(plan.get("schema_version") or "") == "2.0" or plan.get("project_type") == "cinema_film"
    style_key = str(plan.get("style") or "").strip().lower()
    preset = ALL_FLOW_STYLE_PRESETS.get(style_key) or (
        CINEMA_STYLE_PRESETS["cinematic_live_action"] if is_cinema_v2 else ANIME_STYLE_PRESETS["cinematic_shinkai"]
    )
    arch = preset["archetype"]
    cb = plan.get("character_bible")
    if not isinstance(cb, dict):
        cb = {}
        plan["character_bible"] = cb

    protag_en = str(cb.get("protagonist_en") or arch["protagonist_en"]).strip()
    wardrobe_en = str(cb.get("wardrobe_en") or arch.get("wardrobe_en") or protag_en).strip()
    env_en = str(cb.get("environment_en") or arch["environment_en"]).strip()
    style_anchor = str(preset["style_anchor"])
    palette_lock = str(preset["palette_lock"])
    default_cam = str(
        preset.get("camera_grammar")
        or "40mm anamorphic steadicam push-in at 1.0 m/s settling cleanly into rest"
    )
    default_audio = str(
        preset.get("audio_signature")
        or "natural room-tone ambience, crisp spatialized footsteps, subtle theatrical low strings"
    )

    if not str(cb.get("character_sheet_prompt_en") or "").strip():
        cb["character_sheet_prompt_en"] = (
            f"{style_anchor}, multi-angle character turnaround reference sheet of {protag_en}, "
            f"wearing {wardrobe_en}, front view, side profile, 85mm close-up, neutral backdrop, 4K"
        )
        fixes.append("Restaurado 'character_sheet_prompt_en' en character_bible.")

    if not plan.get("ingredients"):
        env_sheet = str(
            cb.get("environment_sheet_prompt_en")
            or f"{style_anchor}, wide establishing location plate of {env_en}"
        )
        style_sheet = str(
            cb.get("style_lut_reference_prompt_en")
            or f"{style_anchor}, calibrated color LUT frame, {palette_lock}"
        )
        plan["ingredients"] = [
            {"handle": "@protagonist", "role": "character_sheet", "prompt_en": cb["character_sheet_prompt_en"]},
            {"handle": "@location", "role": "environment_sheet", "prompt_en": env_sheet},
            {"handle": "@style_lut", "role": "color_lut_sheet", "prompt_en": style_sheet},
        ]
        fixes.append("Restaurada lista base de ingredientes (@protagonist, @location, @style_lut).")

    # 1. Opening Ingredients Lock on Shot 1
    s1 = shots[0]
    if str(s1.get("flow_mode") or "") != "Ingredients to Video":
        old_fm = str(s1.get("flow_mode") or "")
        s1["flow_mode"] = "Ingredients to Video"
        if is_cinema_v2:
            s1["transition_from_prev"] = "opening_poster_frame"
            s1["audio_bridge"] = TRANSITION_PLAYBOOK["opening_poster_frame"]["audio_bridge"]
        fixes.append(f"Plano 1: corregido flow_mode ('{old_fm}' -> 'Ingredients to Video').")

    # 2, 3, 5, 6. Transition chain, anchors, style/protagonist locks, camera grammar, audio bridges
    prev_act_trans = ""
    transition_style = str(plan.get("transition_style") or "seamless_film")
    for idx, sh in enumerate(shots):
        s_num = int(sh.get("shot_number") or (idx + 1))
        act_lbl = str(sh.get("act") or "Acto 2 · Tensión y Travesía")
        fm = str(sh.get("flow_mode") or "")

        if idx > 0 and (fm not in _VALID_FLOW_MODES or fm == "Text to Video"):
            if is_cinema_v2:
                new_fm, new_t = _select_cinema_transition(
                    shot_idx=idx,
                    total_shots=len(shots),
                    act_lbl=act_lbl,
                    prev_act=prev_act_trans,
                    transition_style=transition_style,
                )
                sh["flow_mode"] = new_fm
                sh["transition_from_prev"] = new_t
                sh["audio_bridge"] = TRANSITION_PLAYBOOK[new_t]["audio_bridge"]
            else:
                sh["flow_mode"] = "Extend" if idx % 2 == 1 else "Jump to"
            fixes.append(f"Plano {s_num}: corregido flow_mode ('{fm}' -> '{sh['flow_mode']}').")
        prev_act_trans = act_lbl

        if is_cinema_v2:
            t_prev = str(sh.get("transition_from_prev") or "")
            if t_prev not in TRANSITION_PLAYBOOK:
                if idx == 0:
                    t_new = "opening_poster_frame"
                else:
                    cur_fm = str(sh.get("flow_mode") or "")
                    if cur_fm == "Extend":
                        t_new = "continuous_extend"
                    elif cur_fm == "Frames to Video":
                        t_new = "frames_match_cut"
                    elif cur_fm == "Jump to":
                        t_new = "sound_j_cut_jump"
                    else:
                        sh["flow_mode"] = "Frames to Video"
                        t_new = "frames_match_cut"
                sh["transition_from_prev"] = t_new
                sh["audio_bridge"] = TRANSITION_PLAYBOOK[t_new]["audio_bridge"]
                fixes.append(f"Plano {s_num}: asignado transition_from_prev='{t_new}'.")

            if not str(sh.get("end_frame_anchor") or "").strip():
                framing = str(sh.get("framing") or "medium cinema framing")
                sh["end_frame_anchor"] = f"@protagonist stabilized in {framing} at {env_en} (shot {s_num})"
                fixes.append(f"Plano {s_num}: restaurado end_frame_anchor.")

            if not str(sh.get("start_frame_anchor") or "").strip():
                if idx == 0:
                    sh["start_frame_anchor"] = (
                        f"Opening Frame 0 Poster: @protagonist ({protag_en}) visibly lit at {env_en}"
                    )
                else:
                    sh["start_frame_anchor"] = str(
                        shots[idx - 1].get("end_frame_anchor") or f"Continuous frame anchor from shot {idx}"
                    )
                fixes.append(f"Plano {s_num}: restaurado start_frame_anchor.")

        # Style / Medium & LUT + @protagonist lock
        prompt_en = str(sh.get("veo_prompt_en") or "").strip()
        has_style = "[Style:" in prompt_en or "[Medium & LUT:" in prompt_en
        if not has_style:
            style_prefix = (
                f"[Medium & LUT: {style_anchor}; Color Lock: {palette_lock}]"
                if is_cinema_v2
                else f"[Style: {style_anchor}]"
            )
            prompt_en = f"{style_prefix} {prompt_en}".strip()
            fixes.append(f"Plano {s_num}: inyectado bloque de estilo/LUT.")

        has_ref = "@protagonist" in prompt_en or "@ReferenceLock" in prompt_en or "Ingredients Lock" in prompt_en
        if not has_ref or (idx == 0 and "@protagonist" not in prompt_en):
            ref_block = (
                f"[Ingredients Lock: @protagonist ({protag_en}) inside @location ({env_en}) matching @style_lut]"
            )
            prompt_en = f"{prompt_en} {ref_block}".strip()
            fixes.append(f"Plano {s_num}: inyectado bloqueo @protagonist.")

        # Sealed camera grammar (no empty, no vague adjectives)
        cam_str = str(sh.get("camera_move") or "").strip()
        if not cam_str:
            sh["camera_move"] = default_cam
            fixes.append(f"Plano {s_num}: asignado movimiento de cámara concreto.")
        elif _VAGUE_CAMERA_RE.search(cam_str):
            lens = str(sh.get("lens_mm") or "40mm anamorphic").strip()
            sh["camera_move"] = default_cam if "mm" in default_cam.lower() else f"{lens} {default_cam}"
            fixes.append(f"Plano {s_num}: reemplazado lenguaje de cámara vago por especificación óptica concreta.")

        if _VAGUE_CAMERA_RE.search(prompt_en):
            prompt_en = _VAGUE_CAMERA_RE.sub("calibrated optical tracking shot", prompt_en)
            fixes.append(f"Plano {s_num}: eliminados adjetivos vagos de cámara en veo_prompt_en.")

        # Audio bridge continuity
        audio_c = str(sh.get("audio_cues") or "").strip()
        if not audio_c:
            audio_c = default_audio
            sh["audio_cues"] = audio_c
            fixes.append(f"Plano {s_num}: restaurada pista audio_cues.")
        if "[Audio:" not in prompt_en and "[Audio (" not in prompt_en:
            bridge = str(sh.get("audio_bridge") or "continuous_bed")
            prompt_en = f"{prompt_en} [Audio: ({bridge}) {audio_c}]".strip()
            fixes.append(f"Plano {s_num}: inyectado bloque [Audio:] sincronizado.")

        sh["veo_prompt_en"] = prompt_en

    # Ensure at least one continuous bridge when len(shots) >= 3
    if len(shots) >= 3 and not any(
        str(s.get("flow_mode") or "") in ("Extend", "Frames to Video") for s in shots[1:]
    ):
        shots[1]["flow_mode"] = "Extend"
        if is_cinema_v2:
            shots[1]["transition_from_prev"] = "continuous_extend"
            shots[1]["audio_bridge"] = TRANSITION_PLAYBOOK["continuous_extend"]["audio_bridge"]
        fixes.append("Plano 2: añadido puente continuo 'Extend' para integridad de cadena.")

    if is_cinema_v2:
        for idx in range(len(shots) - 1):
            shots[idx]["transition_to_next"] = str(
                shots[idx + 1].get("transition_from_prev") or "continuous_extend"
            )

    # 4. Screen Direction 180-Degree Rule
    prev_act_axis = ""
    prev_dir = ""
    for sh in shots:
        s_num = int(sh.get("shot_number") or 0)
        cur_act = str(sh.get("act") or "")
        cur_dir = str(sh.get("screen_direction") or "").strip()
        if cur_dir in ("left_to_right", "right_to_left"):
            if cur_act == prev_act_axis and prev_dir and cur_dir != prev_dir:
                if str(sh.get("transition_from_prev") or "") != "eye_line_match":
                    sh["screen_direction"] = prev_dir
                    p_en = str(sh.get("veo_prompt_en") or "")
                    if cur_dir in p_en:
                        sh["veo_prompt_en"] = p_en.replace(cur_dir, prev_dir)
                    fixes.append(
                        f"Plano {s_num}: restaurado eje de 180° ({cur_dir} -> {prev_dir}) en '{cur_act}'."
                    )
                    cur_dir = prev_dir
            prev_act_axis = cur_act
            prev_dir = cur_dir
        else:
            prev_act_axis = cur_act

    after_audit = audit_film_continuity(plan)
    plan["continuity_audit"] = after_audit
    return {
        "ok": bool(after_audit.get("ok")),
        "before_score": before_score,
        "after_score": int(after_audit.get("continuity_score") or 0),
        "fixed_count": len(fixes),
        "fixes_applied": fixes,
        "continuity_audit": after_audit,
    }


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


def _persist_flow_project_plan(plan: dict[str, Any]) -> dict[str, Any]:
    _atomic_write_text(Path(str(plan["plan_path"])), json.dumps(plan, indent=2, ensure_ascii=False))
    _atomic_write_text(Path(str(plan["storyboard_path"])), _render_storyboard_markdown(plan))
    return plan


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
    clip_s = max(MIN_CLIP_SECONDS, min(MAX_CLIP_SECONDS, _safe_nonneg_int(clip_seconds, 8) or 8))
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
        is_cinema=False,
        clip_seconds=clip_s,
    )
    fallback_data = _build_deterministic_creative_beats(
        topic=clean_topic,
        total_shots=total_shots,
        preset=preset,
        character_notes=character_notes,
        audio_language=audio_language,
    )

    concept = llm_data or fallback_data
    cv_raw = concept.get("creative_vision") if isinstance(concept.get("creative_vision"), dict) else {}
    cv = {**fallback_data["creative_vision"], **{k: str(v) for k, v in cv_raw.items() if str(v or "").strip()}}
    protag_es = str(concept.get("protagonist_visual_es") or fallback_data["protagonist_visual_es"])
    protag_en = str(concept.get("protagonist_visual_en") or fallback_data["protagonist_visual_en"])
    env_en = str(concept.get("environment_en") or fallback_data["environment_en"])
    raw_beats = _sanitize_llm_beats(list(concept.get("beats") or []), fallback_data["beats"], total_shots)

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
        "estimated_render_seconds": len(shots) * ESTIMATED_RENDER_SECONDS_PER_CLIP,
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
    return _persist_flow_project_plan(plan)


def _select_cinema_transition(
    *,
    shot_idx: int,
    total_shots: int,
    act_lbl: str,
    prev_act: str,
    transition_style: str,
) -> tuple[str, str]:
    if shot_idx == 0:
        return "Ingredients to Video", "opening_poster_frame"
    if act_lbl != prev_act:
        if "Acto 3" in act_lbl or ("Acto 4" in act_lbl and total_shots <= 6):
            return "Frames to Video", "light_bridge"
        return "Jump to", "sound_j_cut_jump"
    if transition_style == "kinetic_whip":
        if shot_idx % 2 == 1:
            t_key = "whip_pan_bridge" if shot_idx % 4 == 1 else "foreground_wipe"
            return "Frames to Video", t_key
        return "Extend", "continuous_extend"
    if transition_style == "contemplative_long_take":
        if shot_idx % 3 == 2:
            return "Frames to Video", "frames_match_cut"
        t_key = "eye_line_match" if shot_idx % 3 == 1 else "continuous_extend"
        return "Extend", t_key
    # Default "seamless_film" mixes Extend + Frames to Video seamlessly inside every act
    cycle = (
        ("Extend", "continuous_extend"),
        ("Frames to Video", "frames_match_cut"),
        ("Extend", "eye_line_match"),
        ("Frames to Video", "foreground_wipe"),
        ("Frames to Video", "whip_pan_bridge"),
    )
    return cycle[(shot_idx - 1) % len(cycle)]


def _build_cinema_shots_list(
    *,
    raw_beats: list[Any],
    fallback_beats: list[dict[str, Any]],
    total_shots: int,
    dur_s: int,
    clip_s: int,
    ar: str,
    preset: dict[str, Any],
    protag_en: str,
    wardrobe_en: str,
    env_en: str,
    transition_style: str,
) -> list[dict[str, Any]]:
    shots: list[dict[str, Any]] = []
    prev_act = ""
    prev_end_anchor = f"Frame 0 poster state: {protag_en} standing in left-third at {env_en} under motivated single-source light"
    default_lens = str(preset.get("lens_kit") or "40mm anamorphic prime")

    for i in range(total_shots):
        fb = fallback_beats[min(i, len(fallback_beats) - 1)]
        b = raw_beats[i] if i < len(raw_beats) and isinstance(raw_beats[i], dict) else fb
        act_lbl = str(b.get("act") or fb.get("act") or "Acto 2 · Tensión y Travesía")
        start_s = i * clip_s
        end_s = min(dur_s, (i + 1) * clip_s)
        flow_mode, trans_prev = _select_cinema_transition(
            shot_idx=i,
            total_shots=total_shots,
            act_lbl=act_lbl,
            prev_act=prev_act,
            transition_style=transition_style,
        )
        prev_act = act_lbl

        lens_mm = str(b.get("lens_mm") or fb.get("lens_mm") or default_lens)
        framing = str(b.get("framing") or fb.get("framing") or "Medium cinema framing")
        depth_layers = str(b.get("depth_layers") or fb.get("depth_layers") or f"FG subtle frame element / MG @protagonist / BG {env_en}")
        cam = str(b.get("camera_move") or fb.get("camera_move") or preset["camera_grammar"])
        light = str(b.get("lighting_palette") or fb.get("lighting_palette") or preset["palette_lock"])
        audio_c = str(b.get("audio_cues") or fb.get("audio_cues") or preset["audio_signature"])
        act_en = str(b.get("action_en") or fb.get("action_en") or f"@protagonist advances smoothly through {env_en}")
        end_anchor = str(b.get("end_frame_anchor") or fb.get("end_frame_anchor") or f"@protagonist stabilized in {framing} at {env_en}")
        audio_bridge = TRANSITION_PLAYBOOK[trans_prev]["audio_bridge"]
        screen_direction = "left_to_right"

        veo_prompt_en = (
            f"[Medium & LUT: {preset['style_anchor']}; Color Lock: {preset['palette_lock']}] "
            f"[Ingredients Lock: @protagonist ({protag_en}; Wardrobe: {wardrobe_en}) inside @location ({env_en}) matching @style_lut] "
            f"[Frame 0 & Action ({end_s - start_s}s): Starting cleanly from {prev_end_anchor}; {act_en}; settling into {end_anchor}] "
            f"[Camera & Lens: {lens_mm}, {framing}, {cam}, {ar}, Depth: {depth_layers}] "
            f"[Lighting & 180-Axis: {light}; Screen Direction: {screen_direction}] "
            f"[Transition Bridge ({trans_prev} via {flow_mode}): {TRANSITION_PLAYBOOK[trans_prev]['description_es']}] "
            f"[Audio: ({audio_bridge}) {audio_c}]"
        )
        prev_end_anchor = end_anchor

        shot_item: dict[str, Any] = {
            "shot_number": i + 1,
            "act": act_lbl,
            "time_range_s": f"{_format_mmss(start_s)}-{_format_mmss(end_s)}",
            "duration_s": max(4, end_s - start_s),
            "title_es": str(b.get("title_es") or fb.get("title_es") or f"Plano {i + 1}"),
            "flow_mode": flow_mode,
            "transition_from_prev": trans_prev,
            "transition_to_next": "final_fade_out_resolve",
            "audio_bridge": audio_bridge,
            "lens_mm": lens_mm,
            "framing": framing,
            "screen_direction": screen_direction,
            "depth_layers": depth_layers,
            "start_frame_anchor": shots[-1]["end_frame_anchor"] if shots else prev_end_anchor,
            "end_frame_anchor": end_anchor,
            "camera_move": cam,
            "lighting_palette": light,
            "audio_cues": audio_c,
            "veo_prompt_en": veo_prompt_en,
            "director_notes_es": str(b.get("director_notes_es") or fb.get("director_notes_es") or "Verificar consistencia de rostro, vestuario y encadenamiento."),
            "status": "pending",
            "attempts": 0,
            "last_note": "",
        }
        cb_txt = str(b.get("custom_beat") or fb.get("custom_beat") or "").strip()
        if cb_txt:
            shot_item["custom_beat"] = cb_txt
        shots.append(shot_item)

    for idx in range(len(shots) - 1):
        shots[idx]["transition_to_next"] = shots[idx + 1]["transition_from_prev"]
    if shots:
        shots[0]["start_frame_anchor"] = (
            f"Opening Frame 0 Poster: {protag_en} visibly lit in {shots[0]['depth_layers']}"
        )
    return shots


def build_cinema_flow_production_plan(
    *,
    topic: str,
    duration_seconds: int = 120,
    clip_seconds: int = 8,
    style: str = "auto",
    aspect_ratio: str = "16:9",
    character_notes: str = "",
    audio_language: str = "es",
    transition_style: str = "seamless_film",
    custom_beats: list[str] | None = None,
    router: Any = None,
    sandbox: PathSandbox | None = None,
    output_root: str | Path | None = None,
) -> dict[str, Any]:
    """Builds a feature-film consistent Google Flow production plan with seamless shot-to-shot transitions and continuity audit."""
    clean_topic = (topic or "Película cinematográfica original en Google Flow").strip() or "Película cinematográfica original en Google Flow"
    dur_s = max(16, min(600, _safe_nonneg_int(duration_seconds, 120) or 120))
    clip_s = max(MIN_CLIP_SECONDS, min(MAX_CLIP_SECONDS, _safe_nonneg_int(clip_seconds, 8) or 8))
    total_shots = max(2, int(math.ceil(dur_s / float(clip_s))))
    clean_custom_beats = [str(x).strip() for x in (custom_beats or []) if str(x).strip()]

    chosen_style = (style or "auto").strip().lower()
    if chosen_style not in ALL_FLOW_STYLE_PRESETS:
        chosen_style = infer_cinema_style(clean_topic)
    preset = ALL_FLOW_STYLE_PRESETS[chosen_style]
    ar = "9:16" if str(aspect_ratio).strip() == "9:16" else "16:9"
    clean_trans = (
        transition_style.strip().lower()
        if str(transition_style).strip().lower() in ("seamless_film", "kinetic_whip", "contemplative_long_take")
        else "seamless_film"
    )

    llm_data = _try_llm_creative_concept(
        router=router,
        topic=clean_topic,
        total_shots=total_shots,
        style_label=preset["label_es"],
        character_notes=character_notes,
        audio_language=audio_language,
        is_cinema=True,
        clip_seconds=clip_s,
        custom_beats=clean_custom_beats,
    )
    fallback_data = _build_deterministic_cinema_beats(
        topic=clean_topic,
        total_shots=total_shots,
        preset=preset,
        character_notes=character_notes,
        audio_language=audio_language,
        custom_beats=clean_custom_beats,
    )

    concept = llm_data or fallback_data
    cv_raw = concept.get("creative_vision") if isinstance(concept.get("creative_vision"), dict) else {}
    cv = {**fallback_data["creative_vision"], **{k: str(v) for k, v in cv_raw.items() if str(v or "").strip()}}
    protag_es = str(concept.get("protagonist_visual_es") or fallback_data["protagonist_visual_es"])
    protag_en = str(concept.get("protagonist_visual_en") or fallback_data["protagonist_visual_en"])
    wardrobe_en = str(concept.get("wardrobe_en") or fallback_data["wardrobe_en"])
    env_en = str(concept.get("environment_en") or fallback_data["environment_en"])
    raw_beats = _sanitize_llm_beats(list(concept.get("beats") or []), fallback_data["beats"], total_shots)

    char_sheet_prompt = (
        f"{preset['style_anchor']}, multi-angle character turnaround reference sheet of {protag_en}, "
        f"wearing {wardrobe_en}, front view, side profile, 85mm close-up facial expression, neutral studio backdrop, 4K"
    )
    env_sheet_prompt = (
        f"{preset['style_anchor']}, wide 28mm establishing location plate of {env_en}, "
        f"lighting and color: {preset['palette_lock']}, no people, foreground-midground-background scale depth"
    )
    style_lut_prompt = (
        f"{preset['style_anchor']}, calibrated color LUT reference chart and lighting mood frame, "
        f"{preset['palette_lock']}, single motivated directional key light, subtle optical halation"
    )

    shots = _build_cinema_shots_list(
        raw_beats=raw_beats,
        fallback_beats=fallback_data["beats"],
        total_shots=total_shots,
        dur_s=dur_s,
        clip_s=clip_s,
        ar=ar,
        preset=preset,
        protag_en=protag_en,
        wardrobe_en=wardrobe_en,
        env_en=env_en,
        transition_style=clean_trans,
    )

    projects_root = _resolve_film_projects_root(sandbox, output_root=output_root)
    slug = f"{_slugify(clean_topic, 32)}-{int(time.time()) % 100000}"
    proj_dir = (projects_root / slug).resolve()
    plan_path = proj_dir / "production_plan.json"
    storyboard_path = proj_dir / "storyboard_guion.md"

    plan: dict[str, Any] = {
        "schema_version": "2.0",
        "project_type": "cinema_film",
        "director_agent": "google_flow_director",
        "project_slug": slug,
        "title": str(cv.get("titulo_sugerido") or f"Película: {clean_topic}"),
        "topic": clean_topic,
        "studio_url": GOOGLE_FLOW_STUDIO_URL,
        "style": chosen_style,
        "style_label": preset["label_es"],
        "aspect_ratio": ar,
        "duration_seconds": dur_s,
        "clip_seconds": clip_s,
        "total_shots": len(shots),
        "estimated_render_seconds": len(shots) * ESTIMATED_RENDER_SECONDS_PER_CLIP,
        "audio_language": audio_language,
        "transition_style": clean_trans,
        "custom_beats": clean_custom_beats,
        "creative_vision": cv,
        "character_bible": {
            "protagonist_es": protag_es,
            "protagonist_en": protag_en,
            "wardrobe_en": wardrobe_en,
            "environment_en": env_en,
            "character_sheet_prompt_en": char_sheet_prompt,
            "environment_sheet_prompt_en": env_sheet_prompt,
            "style_lut_reference_prompt_en": style_lut_prompt,
        },
        "continuity_bible": {
            "character_lock_en": protag_en,
            "wardrobe_lock_en": wardrobe_en,
            "location_lock_en": env_en,
            "lut_and_lighting_lock": preset["palette_lock"],
            "lens_kit": str(fallback_data.get("lens_kit") or "40mm anamorphic & 85mm close-up"),
            "screen_direction_axis": "left_to_right",
            "scale_ruler_rule": "Include FG/MG/BG human-to-structure scale anchor on every wide shot.",
            "sound_bridge_rule": "Carry ambient bed across Extend cuts and pre-lap J-cut sound across Jump to act shifts.",
            "reference_ingredients": ["@protagonist", "@location", "@style_lut"],
        },
        "ingredients": [
            {"handle": "@protagonist", "role": "character_sheet", "prompt_en": char_sheet_prompt},
            {"handle": "@location", "role": "environment_sheet", "prompt_en": env_sheet_prompt},
            {"handle": "@style_lut", "role": "color_lut_sheet", "prompt_en": style_lut_prompt},
        ],
        "shots": shots,
        "production_status": "planned",
        "completed_shots": 0,
        "current_shot": 1,
        "plan_path": str(plan_path),
        "storyboard_path": str(storyboard_path),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    plan["continuity_audit"] = audit_film_continuity(plan)
    return _persist_flow_project_plan(plan)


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
        f"Analiza la ventana de Google Flow (labs.google/fx/tools/flow o flow.google.com) en {width}x{height}.\n"
        f"Objetivo de dirección: {goal}\n"
        f"Control exacto a ubicar: {target_description}\n"
        "REGLAS DE SEGURIDAD: Marca page_state='login_required' o 'captcha_blocked' y found=false SOLO si ves una pantalla real "
        "de inicio de sesión de Google ('Sign in'/'Iniciar sesión'), un CAPTCHA humano o un muro bloqueante sin acceso. "
        "NO marques 'login_required' por un botón opcional de 'Upgrade'/'Actualizar' o icono de perfil si la caja de prompt está visible y operativa.\n"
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
        "Crear o iniciar un nuevo proyecto en Google Flow",
        "Caja central 'Crea un anuncio, un cortometraje o un moodboard' o botón '+ New project' / '+ Nuevo proyecto' en Google Flow",
    ),
    "select_mode": (
        "Cambiar el selector de modo de generación en Google Flow ({value})",
        "Selector desplegable de modo ('Video', 'Text to Video', 'Frames to Video', 'Ingredients to Video', 'Frames', 'Ingredients') en la barra de prompt",
    ),
    "configure_settings": (
        "Abrir ajustes de Google Flow para configurar modelo Veo 3/3.1, aspecto ({value}) y salidas",
        "Botón de ajustes/engranaje o selector de relación de aspecto/modelo (Veo 3 / 16:9 / 9:16) junto a la caja de prompt",
    ),
    "submit_prompt": (
        "Seleccionar la caja de prompt de Google Flow, pegar las instrucciones de dirección e iniciar generación",
        "Caja de prompt ('Crea un anuncio, un cortometraje o un moodboard', 'Describe tu escena' o prompt textarea) en Google Flow",
    ),
    "attach_reference_clip": (
        "Abrir '+' en la barra inferior de prompt de Google Flow y pulsar 'Agregar a la instrucción' para adjuntar el clip anterior como referencia visual ({value})",
        "Botón '+' en la barra inferior de prompt de Google Flow (flow.google.com) para abrir las referencias y elegir 'Agregar a la instrucción' / 'Add to prompt'",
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
        self.last_studio_url: str = ""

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
        self.last_studio_url = target_url
        existing = self._find_open_flow_window()
        if existing is not None and not force_open_url and not profile_hint.strip():
            focused = True if dry_run else focus_chrome_foreground()
            if not dry_run:
                time.sleep(0.75)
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
        if act == "attach_reference_clip":
            if grounding_override is None and api_key:
                time.sleep(0.25)
                cap_ref = self.capture_service.capture_screen(with_local_ocr=False)
                if cap_ref.get("ok"):
                    loc_ref = analyze_google_flow_screen(
                        cap_ref.get("jpeg_bytes") or b"",
                        int(cap_ref.get("width") or width),
                        int(cap_ref.get("height") or height),
                        goal="Pulsar 'Agregar a la instrucción' para adjuntar el clip anterior como referencia visual en flow.google.com",
                        target_description="Opción 'Agregar a la instrucción' / 'Add to prompt' o miniatura del clip anterior dentro del menú '+'",
                        api_key=api_key,
                    )
                    if loc_ref.get("ok") and loc_ref.get("found"):
                        perform_click_at(
                            int(loc_ref["px"]),
                            int(loc_ref["py"]),
                            action="click",
                            event_bus=self.event_bus,
                            label="Agregar a la instrucción",
                        )
            return "attach_reference_clip"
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
                    "input_method": (
                        "clipboard_ctrl_v"
                        if act in ("submit_prompt", "extend_clip", "jump_to_scene") and prompt_text
                        else ("attach_reference_clip" if act == "attach_reference_clip" else "click")
                    ),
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
            if last_state == "error_banner":
                return {
                    "ok": False,
                    "action": "wait_for_render",
                    "render_completed": False,
                    "page_state": "error_banner",
                    "policy_error": True,
                    "error": str(
                        vis.get("thought")
                        or vis.get("notes")
                        or "Google Flow mostró un error_banner de política durante la generación."
                    ),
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

    def _all_project_roots(self) -> tuple[Path, ...]:
        film_root = _resolve_film_projects_root(self.sandbox)
        anime_root = _resolve_anime_projects_root(self.sandbox)
        if film_root == anime_root:
            return (film_root,)
        return (film_root, anime_root)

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
        roots = self._all_project_roots()
        if q:
            for root in roots:
                if (root / q / "production_plan.json").is_file():
                    return _read_plan_file(root / q / "production_plan.json")
        candidates: list[Path] = []
        for root in roots:
            if root.exists():
                candidates.extend(root.glob("*/production_plan.json"))
        candidates.sort(key=lambda x: x.stat().st_mtime, reverse=True)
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

    def _is_flow_2026_surface(self, plan: dict[str, Any]) -> bool:
        studio_url = str(
            plan.get("studio_url") or getattr(self.director, "last_studio_url", "") or ""
        ).strip().lower()
        return (
            "flow.google.com" in studio_url
            or "flow.google/" in studio_url
            or studio_url.rstrip("/") == "https://flow.google"
            or bool(plan.get("chain_reference_clips"))
        )

    def _submit_and_wait_with_policy_fallback(
        self,
        *,
        plan: dict[str, Any],
        sh: dict[str, Any],
        step_act: str,
        prompt_text: str,
        dry_run: bool,
        grounding_override: dict[str, Any] | str | None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, bool]:
        act_res = self.director.execute_action(
            step_act,
            prompt_text=prompt_text,
            dry_run=dry_run,
            grounding_override=grounding_override,
        )
        if act_res.get("paused_for_user"):
            return act_res, None, False

        wait_res: dict[str, Any] | None = None
        needs_policy_fallback = str(act_res.get("page_state") or "") == "error_banner"
        if act_res.get("ok") and not needs_policy_fallback:
            wait_res = self.director.execute_action(
                "wait_for_render",
                max_wait_s=120.0,
                dry_run=dry_run,
                grounding_override=grounding_override,
            )
            if str(wait_res.get("page_state") or "") == "error_banner":
                needs_policy_fallback = True

        if not needs_policy_fallback:
            return act_res, wait_res, False

        safe_prompt = _build_copyright_safe_visual_prompt(prompt_text)
        sh["policy_fallback_used"] = True
        sh["veo_prompt_safe_en"] = safe_prompt
        self._emit_progress(
            "running",
            plan,
            f"Plano {sh.get('shot_number')}: detectado error_banner de política; reintentando con prompt visual seguro.",
        )
        retry_act = self.director.execute_action(
            step_act,
            prompt_text=safe_prompt,
            dry_run=dry_run,
            grounding_override=grounding_override,
        )
        if retry_act.get("paused_for_user"):
            return retry_act, None, True
        if not retry_act.get("ok") or str(retry_act.get("page_state") or "") == "error_banner":
            return retry_act, None, True
        retry_wait = self.director.execute_action(
            "wait_for_render",
            max_wait_s=120.0,
            dry_run=dry_run,
            grounding_override=grounding_override,
        )
        return retry_act, retry_wait, True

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
        needs_add_to_scene = False
        is_flow_2026 = self._is_flow_2026_surface(plan)
        if s_num == 1 or flow_mode in ("Frames to Video", "Ingredients to Video"):
            sel_res = self.director.execute_action(
                "select_mode",
                value=flow_mode,
                dry_run=dry_run,
                grounding_override=grounding_override,
            )
            if sel_res.get("paused_for_user"):
                return self._pause_for_user(plan, sel_res, shot=sh)
            if flow_mode == "Frames to Video" and s_num > 1 and is_flow_2026:
                attach_res = self.director.execute_action(
                    "attach_reference_clip",
                    value=str(sh.get("start_frame_anchor") or "clip anterior"),
                    dry_run=dry_run,
                    grounding_override=grounding_override,
                )
                if attach_res.get("paused_for_user"):
                    return self._pause_for_user(plan, attach_res, shot=sh)
            step_act = "submit_prompt"
            needs_add_to_scene = True
        elif flow_mode == "Extend":
            step_act = "extend_clip"
        elif flow_mode == "Jump to":
            step_act = "jump_to_scene"
        else:
            step_act = "submit_prompt"
            needs_add_to_scene = True

        act_res, wait_res, policy_retried = self._submit_and_wait_with_policy_fallback(
            plan=plan,
            sh=sh,
            step_act=step_act,
            prompt_text=str(sh.get("veo_prompt_en") or ""),
            dry_run=dry_run,
            grounding_override=grounding_override,
        )
        if act_res.get("paused_for_user"):
            return self._pause_for_user(plan, act_res, shot=sh)

        if not act_res.get("ok") or str(act_res.get("page_state") or "") == "error_banner":
            sh["status"] = "failed"
            sh["attempts"] = int(sh.get("attempts") or 0) + (2 if policy_retried else 1)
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

        if wait_res is None or not wait_res.get("ok"):
            sh["status"] = "failed"
            sh["attempts"] = int(sh.get("attempts") or 0) + (2 if policy_retried else 1)
            sh["last_note"] = str((wait_res or {}).get("reason") or (wait_res or {}).get("error") or "Render incompleto")
            plan["production_status"] = "paused_needs_login" if (wait_res or {}).get("paused_for_user") else "paused_error"
            self._save_plan(plan)
            self._emit_progress(plan["production_status"], plan, sh["last_note"])
            return {"ok": False, "status": plan["production_status"], "error": sh["last_note"], "plan_path": plan["plan_path"]}

        if needs_add_to_scene:
            add_res = self.director.execute_action(
                "add_to_scene",
                dry_run=dry_run,
                grounding_override=grounding_override,
            )
            if add_res.get("paused_for_user"):
                return self._pause_for_user(plan, add_res, shot=sh)

        sh["status"] = "completed"
        sh["attempts"] = int(sh.get("attempts") or 0) + (2 if policy_retried else 1)
        fallback_note = " [copyright-safe fallback]" if policy_retried else ""
        sh["last_note"] = f"Generado vía {flow_mode}/{step_act} ({act_res.get('input_method', 'ok')}){fallback_note}"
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
            open_res = self.director.open_studio(
                url=str(plan.get("studio_url") or GOOGLE_FLOW_STUDIO_URL),
                profile_hint=profile_hint,
                dry_run=dry_run,
            )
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
                "project_type": plan.get("project_type", "anime"),
                "title": plan.get("title"),
                "production_status": plan.get("production_status"),
                "completed_shots": plan.get("completed_shots"),
                "total_shots": plan.get("total_shots"),
                "current_shot": plan.get("current_shot"),
                "duration_seconds": plan.get("duration_seconds"),
                "clip_seconds": plan.get("clip_seconds"),
                "estimated_render_seconds": plan.get("estimated_render_seconds"),
                "studio_url": plan.get("studio_url"),
                "continuity_audit": plan.get("continuity_audit"),
                "plan_path": plan.get("plan_path"),
                "storyboard_path": plan.get("storyboard_path"),
            }
            if plan
            else None,
        }

    def audit_project_continuity(self, project: str = "") -> dict[str, Any]:
        """Loads the specified (or latest) Google Flow project and runs `audit_film_continuity`."""
        plan = self._load_plan(project)
        if plan is None:
            return {"ok": False, "action": "audit_continuity", "error": "No se encontró ningún proyecto Google Flow para auditar continuidad."}
        audit = audit_film_continuity(plan)
        plan["continuity_audit"] = audit
        self._save_plan(plan)
        return {
            "action": "audit_continuity",
            "project_slug": plan.get("project_slug"),
            "project_type": plan.get("project_type", "anime"),
            "title": plan.get("title"),
            "plan_path": plan.get("plan_path"),
            **audit,
        }

    def repair_project_continuity(self, project: str = "") -> dict[str, Any]:
        """Loads the specified (or latest) Google Flow project, runs `repair_film_continuity`, saves and returns report."""
        plan = self._load_plan(project)
        if plan is None:
            return {
                "ok": False,
                "action": "repair_continuity",
                "error": "No se encontró ningún proyecto Google Flow para reparar continuidad.",
            }
        repair_res = repair_film_continuity(plan)
        self._save_plan(plan)
        return {
            "action": "repair_continuity",
            "project_slug": plan.get("project_slug"),
            "title": plan.get("title"),
            "plan_path": plan.get("plan_path"),
            **repair_res,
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
        candidates: list[Path] = []
        for root in self._all_project_roots():
            if root.exists():
                candidates.extend(root.glob("*/production_plan.json"))
        candidates.sort(key=lambda x: x.stat().st_mtime, reverse=True)
        projects: list[dict[str, Any]] = []
        for p_file in candidates:
            try:
                data = json.loads(p_file.read_text(encoding="utf-8"))
                audit = data.get("continuity_audit") if isinstance(data.get("continuity_audit"), dict) else {}
                projects.append(
                    {
                        "project_slug": data.get("project_slug"),
                        "project_type": data.get("project_type", "anime"),
                        "title": data.get("title"),
                        "style_label": data.get("style_label"),
                        "duration_seconds": data.get("duration_seconds"),
                        "clip_seconds": data.get("clip_seconds"),
                        "estimated_render_seconds": data.get("estimated_render_seconds"),
                        "completed_shots": data.get("completed_shots"),
                        "total_shots": data.get("total_shots"),
                        "production_status": data.get("production_status"),
                        "continuity_score": audit.get("continuity_score"),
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


def _install_flow_skill_pack(
    hermes: Any,
    learning: Any,
    *,
    slug: str,
    description: str,
    instructions: str,
    skill_category: str,
    triggers: list[str],
    lessons: tuple[dict[str, str], ...],
    lesson_category: str,
    lesson_source: str,
    lesson_tags: list[str],
) -> dict[str, Any]:
    skill_res: dict[str, Any] = {"ok": False}
    if hermes is not None and hasattr(hermes, "manage_skill"):
        skill_res = hermes.manage_skill(
            "create",
            name=slug,
            description=description,
            instructions=instructions,
            category=skill_category,
            triggers=triggers,
        )

    lessons_saved = 0
    if learning is not None and hasattr(learning, "learn"):
        for item in lessons:
            l_res = learning.learn(
                item["topic"],
                item["knowledge"],
                category=lesson_category,
                source=lesson_source,
                confidence=0.98,
                tags=lesson_tags,
            )
            if l_res.get("ok"):
                lessons_saved += 1

    return {
        "ok": bool(skill_res.get("ok") or lessons_saved > 0),
        "skill_name": slug,
        "skill_version": skill_res.get("version"),
        "skill_path": skill_res.get("path"),
        "lessons_saved": lessons_saved,
    }


def install_google_flow_anime_skill(hermes: Any = None, learning: Any = None) -> dict[str, Any]:
    """Installs the master Google Flow anime director skill in Hermes + ContinuousLearningEngine (idempotent)."""
    return _install_flow_skill_pack(
        hermes,
        learning,
        slug=GOOGLE_FLOW_SKILL_SLUG,
        description=(
            "Directora creativa y operadora experta de Google Flow en Chrome (Veo 3/3.1, Ingredients/Frames to Video, "
            "Scenebuilder, Extend, Jump to) para crear videos de anime consistentes de 2+ minutos."
        ),
        instructions=GOOGLE_FLOW_ANIME_EXPERT_SKILL_MD,
        skill_category="produccion_video_anime",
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
        lessons=GOOGLE_FLOW_KNOWLEDGE_LESSONS,
        lesson_category="produccion_anime_google_flow",
        lesson_source="google_flow_anime_director_pack",
        lesson_tags=["google_flow", "anime", "veo3", "scenebuilder", "chrome"],
    )


def install_google_flow_cinema_skill(hermes: Any = None, learning: Any = None) -> dict[str, Any]:
    """Installs the specialized Google Flow cinema director skill & continuity lessons (idempotent)."""
    return _install_flow_skill_pack(
        hermes,
        learning,
        slug=GOOGLE_FLOW_CINEMA_SKILL_SLUG,
        description=(
            "Agente director cinematográfico especializado en Google Flow (Veo 3/3.1, Ingredients to Video, "
            "Frames to Video, Scenebuilder Extend/Jump to) para crear películas consistentes con transiciones impecables."
        ),
        instructions=GOOGLE_FLOW_CINEMA_EXPERT_SKILL_MD,
        skill_category="produccion_cine_google_flow",
        triggers=[
            "google flow cine",
            "pelicula google flow",
            "video consistente",
            "transiciones impecables",
            "frames to video",
            "director de cine",
            "auditar continuidad",
        ],
        lessons=GOOGLE_FLOW_CINEMA_LESSONS,
        lesson_category="produccion_cine_google_flow",
        lesson_source="google_flow_cinema_director_pack",
        lesson_tags=["google_flow", "cine", "transiciones", "continuidad", "frames_to_video", "veo3"],
    )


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
    """Registers the 4 Google Flow creative cinema & anime direction and Chrome automation tools."""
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

    def _run_flow_production(args: dict[str, Any], *, is_cinema: bool) -> dict[str, Any]:
        default_topic = (
            "Película cinematográfica consistente en Google Flow"
            if is_cinema
            else "Historia anime original cinematográfica"
        )
        topic = str(args.get("topic") or args.get("query") or args.get("instruction") or default_topic).strip()
        parser = parse_cinema_request_params if is_cinema else parse_anime_request_params
        parsed = parser(topic) if not args.get("duration_seconds") else {}
        dur_s = int(args.get("duration_seconds") or parsed.get("duration_seconds") or 120)
        inferred_clip = parsed.get("clip_seconds") if parsed else (_infer_clip_seconds(topic) if is_cinema else 8)
        clip_s = int(args.get("clip_seconds") or inferred_clip or 8)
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
        resolved_topic = str(parsed.get("topic") or topic) if not args.get("duration_seconds") else topic

        raw_custom_beats = args.get("custom_beats")
        custom_beats_list: list[str] | None = None
        if isinstance(raw_custom_beats, (list, tuple)):
            cleaned_cb = [str(item).strip() for item in raw_custom_beats if str(item).strip()]
            custom_beats_list = cleaned_cb or None
        elif isinstance(raw_custom_beats, str) and raw_custom_beats.strip():
            custom_beats_list = [seg.strip() for seg in re.split(r"[\n|;]+", raw_custom_beats) if seg.strip()] or None

        if is_cinema:
            transition_style = str(args.get("transition_style") or parsed.get("transition_style") or "seamless_film")
            plan = build_cinema_flow_production_plan(
                topic=resolved_topic,
                duration_seconds=dur_s,
                clip_seconds=clip_s,
                style=style,
                aspect_ratio=aspect,
                character_notes=str(args.get("character_notes") or ""),
                audio_language=str(args.get("audio_language") or "es"),
                transition_style=transition_style,
                custom_beats=custom_beats_list,
                router=router,
                sandbox=sandbox,
                output_root=output_root,
            )
            extra_meta: dict[str, Any] = {
                "project_type": "cinema_film",
                "director_agent": "google_flow_director",
                "transition_style": plan["transition_style"],
                "continuity_bible": plan["continuity_bible"],
                "continuity_audit": plan["continuity_audit"],
            }
        else:
            plan = build_anime_flow_production_plan(
                topic=resolved_topic,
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
            extra_meta = {}

        if mode in ("plan_only", "storyboard", "concept"):
            return {
                "ok": True,
                "mode": "plan_only",
                "project_slug": plan["project_slug"],
                "title": plan["title"],
                "style": plan["style"],
                "style_label": plan["style_label"],
                "duration_seconds": plan["duration_seconds"],
                "clip_seconds": plan["clip_seconds"],
                "total_shots": plan["total_shots"],
                "estimated_render_seconds": plan["estimated_render_seconds"],
                "creative_vision": plan["creative_vision"],
                "character_bible": plan["character_bible"],
                "plan_path": plan["plan_path"],
                "storyboard_path": plan["storyboard_path"],
                "first_shot_prompt": plan["shots"][0]["veo_prompt_en"] if plan.get("shots") else "",
                **extra_meta,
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
            "clip_seconds": plan["clip_seconds"],
            "total_shots": plan["total_shots"],
            "estimated_render_seconds": plan["estimated_render_seconds"],
            "plan_path": plan["plan_path"],
            "storyboard_path": plan["storyboard_path"],
            **extra_meta,
        }

    def produce_anime_video_google_flow(args: dict[str, Any]) -> dict[str, Any]:
        return _run_flow_production(args, is_cinema=False)

    def produce_cinema_film_google_flow(args: dict[str, Any]) -> dict[str, Any]:
        return _run_flow_production(args, is_cinema=True)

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

    def verify_cinema_produce(_args: dict[str, Any], out: Any) -> VerificationResult:
        audit = (out or {}).get("continuity_audit") if isinstance(out, dict) else {}
        ok = isinstance(out, dict) and bool(out.get("ok") or out.get("paused_for_user")) and bool(out.get("plan_path"))
        return VerificationResult(
            verified=ok,
            strategy="google_flow_cinema_production",
            evidence={
                "project_slug": (out or {}).get("project_slug"),
                "mode": (out or {}).get("mode") or (out or {}).get("status"),
                "total_shots": (out or {}).get("total_shots"),
                "continuity_score": (audit or {}).get("continuity_score"),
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
        if act == "audit_continuity":
            return manager.audit_project_continuity(proj)
        if act == "repair_continuity":
            return manager.repair_project_continuity(proj)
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
        if act in ("install_cinema_skill", "cinema_playbook", "manual_cine"):
            inst = install_google_flow_cinema_skill(hermes, learning) if act == "install_cinema_skill" else {}
            return {
                "ok": True,
                "action": act,
                "studio_url": GOOGLE_FLOW_STUDIO_URL,
                "cinema_styles": list(CINEMA_STYLE_PRESETS.keys()),
                "transitions": list(TRANSITION_PLAYBOOK.keys()),
                "playbook": GOOGLE_FLOW_CINEMA_EXPERT_SKILL_MD,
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
            name="produce_cinema_film_google_flow",
            description=(
                "Agente director de cine en Google Flow (Veo 3/3.1): genera películas, cortometrajes y videos consistentes "
                "con triple bloqueo Ingredients to Video, transiciones impecables Frames to Video / Extend / Jump to y auditoría de continuidad."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["chrome_google_flow_automation", "workspace_storyboard_write"],
            reversible=True,
            verification_strategy="google_flow_cinema_production",
            parameters_schema={
                "topic": "string",
                "duration_seconds": "integer",
                "clip_seconds": "integer",
                "style": "string",
                "aspect_ratio": "string",
                "transition_style": "string",
                "custom_beats": "array",
                "mode": "string",
                "character_notes": "string",
                "audio_language": "string",
                "profile_hint": "string",
                "max_shots": "integer",
                "auto_export": "boolean",
                "dry_run": "boolean",
                "run_in_background": "boolean",
            },
        ),
        produce_cinema_film_google_flow,
        verify_cinema_produce,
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
                "Consulta progreso, lista, pausa, reanuda, edita un plano específico, audita o repara continuidad "
                "o carga el manual experto de proyectos cinematográficos y anime en Google Flow."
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
