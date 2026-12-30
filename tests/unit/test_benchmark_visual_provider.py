from scripts.benchmark_visual_provider import CASES, run_cases


def test_synthetic_benchmark_scores_only_correct_coordinates_and_real_postconditions():
    n = {"a": 0, "v": 0}

    def action(image, goal):
        assert image[:2] == b"\xff\xd8" and goal.startswith("Haz clic")
        rect = CASES[n["a"]][2]
        n["a"] += 1
        return {"ok": True, "action": "click", "px": (rect[0] + rect[2]) / 2, "py": (rect[1] + rect[3]) / 2}

    def verify(image, goal):
        assert image[:2] == b"\xff\xd8" and "COMPLETADO" in goal
        expected = CASES[n["v"]][3]
        n["v"] += 1
        return {"ok": True, "passed": expected}

    report = run_cases(action, verify)
    assert n == {"a": 3, "v": 3}
    assert report["max_requests"] == 6 and report["action_correct"] == report["verification_correct"] == 3
