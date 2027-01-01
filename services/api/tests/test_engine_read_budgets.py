"""Read budgets must not become write/actuation budgets or introduce retries."""

import httpx

from core import health_scope, reality_bridge
from core.engine_reads import ENGINE_SNAPSHOT_TIMEOUT


def test_health_state_uses_snapshot_budget_without_retry(monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"state": {"perceptualSpace": [0] * 7600}})

    client = httpx.Client(transport=httpx.MockTransport(handle), timeout=1)
    monkeypatch.setattr(reality_bridge.participant_clock, "engine_client", lambda **_: client)
    assert reality_bridge.get_current_health_state("https://re") is None
    assert len(requests) == 1
    assert requests[0].extensions["timeout"] == ENGINE_SNAPSHOT_TIMEOUT.as_dict()


def test_scope_reads_get_budget_and_timeout_stops_before_mutations(monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={})
        raise httpx.ReadTimeout("fixture timeout", request=request)

    health_scope.reset()
    with httpx.Client(transport=httpx.MockTransport(handle), timeout=2) as client:
        result = health_scope.reconcile({"pe_url": "https://pe"}, client=client)
    assert result["error"] == "fixture timeout"
    assert [(r.method, r.url.path) for r in requests] == [
        ("GET", "/api/integrations/healthkit/status"),
        ("GET", "/api/sources"),
    ]
    assert all(r.extensions["timeout"] == ENGINE_SNAPSHOT_TIMEOUT.as_dict() for r in requests)
    assert health_scope.last_summary("https://pe") is None
    health_scope.reset()


def test_scope_writes_keep_short_budget():
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={})

    with httpx.Client(
        transport=httpx.MockTransport(handle), timeout=health_scope._TIMEOUT
    ) as client:
        # The production writer deliberately inherits the client deadline.
        health_scope.write_rollup(client, "https://pe", "watch")
    writes = [r for r in requests if r.method != "GET"]
    assert writes
    assert all(r.extensions["timeout"]["read"] == 2 for r in writes)
    assert ENGINE_SNAPSHOT_TIMEOUT.read == 30
    assert ENGINE_SNAPSHOT_TIMEOUT.connect == ENGINE_SNAPSHOT_TIMEOUT.pool == 2


def test_timeout_without_request_still_returns_error():
    class Client:
        def get(self, *args, **kwargs):
            raise httpx.ReadTimeout("no request attached")

    assert health_scope.reconcile({"pe_url": "https://pe"}, client=Client()) == {
        "pe_url": "https://pe",
        "error": "no request attached",
    }
