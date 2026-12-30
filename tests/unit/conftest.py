"""Test boundaries for the process-wide emergency controls and synthetic desktop."""
import base64
import sys

import pytest


@pytest.fixture(autouse=True)
def separate_desktop_sessions():
    # One test can use several runtimes. Never lift a STOP between commands
    # or between runtimes inside that test. Retire it only after teardown.
    yield
    visual = sys.modules.get("jarvis.tools.visual_agent")
    if visual is not None:
        visual.clear_visual_safety_stop()
        visual.clear_visual_pause()


@pytest.fixture
def synthetic_verifier(monkeypatch):
    """Exercise the real consent, evidence parsing and thresholds with an in-memory provider.

    Use only with a fixture that supplies its own captures and fake operator.
    The decision must come from observed effects, never the operator's "done".
    """
    from jarvis.tools import visual_agent as visual

    def deny_http(*args, **kwargs):
        pytest.fail("Unexpected request in the synthetic visual session")

    monkeypatch.setattr(visual._VISION_HTTP, "post", deny_http)

    def install(rt, observed):
        assert rt.router.offline_only
        decisions = []

        def check(blocks, questions, **kwargs):
            assert rt.router.screen_cloud_allowed()
            assert "visual_check" in questions
            image = base64.b64decode(blocks[0]["data"], validate=True)
            assert image and blocks[1]["text"]
            accepted = bool(observed(image, blocks[1]["text"]))
            decisions.append(accepted)
            return {"ok": True, "answers": {
                "visual_check": {"noul": 0.97 if accepted else 0.01, "confidence": 0.99}
            }}

        monkeypatch.setattr(rt.router, "route_screen_decision", check)
        monkeypatch.setattr(rt.secrets, "get_secret", lambda name: "synthetic" if name == "GEMINI_API_KEY" else "")
        monkeypatch.setattr(rt.capture, "capture_screen", deny_http)
        monkeypatch.setattr(rt.router, "offline_only", False)
        rt.capture.screen_enabled = True
        rt.screen_consent.grant()
        assert rt.router.screen_cloud_allowed()
        return decisions

    return install
