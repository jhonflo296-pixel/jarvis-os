from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from jarvis.core.interfaces import SecretStore


@dataclass(frozen=True)
class IntegrationConnector:
    id: str
    name: str
    category: str
    required_secrets: tuple[str, ...]
    description: str


DEFAULT_CONNECTORS: list[IntegrationConnector] = [
    IntegrationConnector(
        id="google_chrome",
        name="Google Chrome + Playwright / Perfiles",
        category="navegador",
        required_secrets=(),
        description="Control real de perfiles, navegación y análisis DOM local.",
    ),
    IntegrationConnector(
        id="yahoo_finance_market",
        name="Mercado Financiero OHLCV + Paper Trading",
        category="trading",
        required_secrets=(),
        description="Lectura de velas reales, backtesting y simulación Paper Trading.",
    ),
    IntegrationConnector(
        id="gemini_live_api",
        name="Google Gemini Multimodal / Live Voice",
        category="ia",
        required_secrets=("GEMINI_API_KEY",),
        description="Visión y diálogo de baja latencia mediante DPAPI/entorno.",
    ),
    IntegrationConnector(
        id="email_smtp_imap",
        name="Correo Electrónico (SMTP/IMAP)",
        category="comunicacion",
        required_secrets=("JARVIS_SMTP_USER", "JARVIS_SMTP_PASS"),
        description="Envío y lectura de correo (acciones externas sujetas a aprobación R2).",
    ),
    IntegrationConnector(
        id="mcp_bridge",
        name="Adaptador MCP Extensible",
        category="herramientas",
        required_secrets=(),
        description="Registro modular para servidores MCP y APIs autorizadas.",
    ),
    IntegrationConnector(
        id="arxiv_crossref_academic",
        name="Investigación Académica arXiv + Crossref",
        category="investigacion",
        required_secrets=(),
        description="Búsqueda y síntesis abierta de literatura científica y citas académicas.",
    ),
    IntegrationConnector(
        id="numpy_bigdata_quant",
        name="Motor Vectorizado Big-Data & Quant CVaR/Hurst",
        category="analitica",
        required_secrets=(),
        description="Cálculo institucional cuantitativo y análisis estadístico multivariable en memoria.",
    ),
    IntegrationConnector(
        id="google_meet_webrtc_participant",
        name="Participante Autónomo Google Meet WebRTC",
        category="comunicacion",
        required_secrets=(),
        description="Sesión Chrome aislada con audio full-duplex y aprendizaje de equipo en llamadas.",
    ),
]


class IntegrationHub:
    """Tracks available vs unconfigured modular connectors without ever embedding credentials."""

    def __init__(self, secrets: SecretStore) -> None:
        self.secrets = secrets
        self.connectors: dict[str, IntegrationConnector] = {c.id: c for c in DEFAULT_CONNECTORS}

    def register(self, connector: IntegrationConnector) -> None:
        self.connectors[connector.id] = connector

    def list_status(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for c in self.connectors.values():
            missing = [s for s in c.required_secrets if not self.secrets.get_secret(s)]
            out.append({
                "id": c.id,
                "name": c.name,
                "category": c.category,
                "configured": len(missing) == 0,
                "missing_secrets": missing,
                "description": c.description,
            })
        return out
