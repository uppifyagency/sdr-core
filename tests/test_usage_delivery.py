"""What a simulated delivery run records in the run ledger."""

from test_delivery_cycle import ready, setup, start

from sdr_core.adapters.runtime import RunResult, Usage
from sdr_core.delivery import demo
from sdr_core.lanes.usage import read_usage


def test_delivery_run_without_a_model_call_spent_zero_not_unknown(tmp_path):
    ready(tmp_path)
    service, _ = setup(tmp_path)
    runtime = demo.offline()
    assert service.cycle(runtime).status == "completed" and not runtime.calls
    total = read_usage(tmp_path)["total"]
    assert (total["input"], total["output"], total["missing"]["input"]) == (0, 0, 0)


def test_delivery_run_reports_what_the_draft_call_spent(tmp_path):
    start(tmp_path)
    service, _ = setup(tmp_path)
    runtime = demo.offline()
    runtime.result = RunResult(0, runtime.result.stdout, usage=Usage(50, 10, 5), model="model-b")
    assert service.cycle(runtime).status == "completed" and len(runtime.calls) == 1
    (run,) = read_usage(tmp_path)["runs"]
    assert (run["netInput"], run["output"], run["effectiveModel"]) == (40, 5, "model-b")
