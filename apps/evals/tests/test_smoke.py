"""The deployment smoke test's client (evals.smoke), against a local load-test server."""

from evals import load, smoke

METRICS = """\
# HELP ringleader_tool_calls_total Gateway tool calls by outcome (ok, or the error code).
ringleader_tool_calls_total{deployment="clinic-demo",outcome="ok",tool="verify_caller"} 2.0
ringleader_tool_calls_total{deployment="clinic-demo",outcome="not_found",tool="verify_caller"} 1.0
ringleader_tool_calls_total{deployment="it-helpdesk-demo",outcome="ok",tool="open_ticket"} 4.0
ringleader_tool_calls_total{deployment="clinic-demo",outcome="ok",tool="find_patient_appointments"} 1.0
"""


def test_only_ok_calls_for_the_deployment_count() -> None:
    assert smoke.tool_counts(METRICS, "clinic-demo") == {
        "verify_caller": 2.0,
        "find_patient_appointments": 1.0,
    }


def test_a_call_against_a_running_server_passes_and_missing_tool_calls_fail() -> None:
    patient = ("Pat Example", "1980-01-02")
    server = load.start_server(gateway="none", patient=patient, delays=load.Delays(speech_cps=60))
    try:
        assert smoke.run(server.base, patient, "+12025550199", gateway=False) == []
        # No gateway, so no tool call: the full check names both missing tools.
        problems = smoke.run(server.base, patient, "+12025550199", gateway=True)
        assert problems == [f"no successful {t} call reached the gateway" for t in smoke.TOOLS]
    finally:
        if server.proc.poll() is None:
            server.proc.kill()


def test_the_dashboard_check_needs_both_proxies() -> None:
    import httpx

    def answer(status: dict[str, int]) -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/admin/deployments":
                return httpx.Response(status["admin"], json=[{"id": "clinic-demo"}])
            return httpx.Response(status["qa"], json=[])

        return httpx.Client(transport=httpx.MockTransport(handler))

    assert smoke.check_dashboard("http://d", answer({"admin": 200, "qa": 200})) == []
    assert smoke.check_dashboard("http://d", answer({"admin": 401, "qa": 502})) == [
        "dashboard -> gateway admin API: 401",
        "dashboard -> warehouse API: 502",
    ]
