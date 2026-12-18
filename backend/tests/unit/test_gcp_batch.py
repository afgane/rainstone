import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from rainstone.adapters.gcp_batch import (
    BatchCollector,
    BatchTarget,
    CloudAccessDenied,
    _instance_from_compute,
    _lifecycle_bounds,
    normalize_batch_job,
    parse_task_attempts,
    provider_time,
)

CONTRACT = Path("fixtures/contract")


def load(name: str) -> dict | list:
    return json.loads((CONTRACT / name).read_text())


class FakeGcpClient:
    """Returns saved contract payloads and counts pagination-sensitive calls."""

    def __init__(self, *, jobs: dict, instance: dict | None = None, entries: list | None = None):
        self._jobs = jobs
        self._instance = instance
        self._entries = entries or []
        self.task_calls = 0

    def get_batch_job(self, project: str, location: str, job_id: str) -> dict | None:
        return self._jobs.get(job_id)

    def list_batch_tasks(self, job_name: str, group: str = "group0") -> list[dict]:
        self.task_calls += 1
        for job in self._jobs.values():
            if job["name"] == job_name:
                return job["tasks"]
        return []

    def get_instance(self, project: str, zone: str, instance_id: str) -> dict | None:
        if self._instance and self._instance["id"] == instance_id:
            return self._instance
        return None

    def instance_lifecycle_entries(self, project: str, instance_id: str, *, after=None, before=None) -> list:
        return self._entries


def test_task_events_expose_a_retry_on_the_same_vm() -> None:
    job = load("batch-job-retry.json")
    attempts = parse_task_attempts(job["tasks"][0])
    assert [attempt.attempt_ordinal for attempt in attempts] == [0, 1]
    assert attempts[0].outcome == "failed"
    assert attempts[0].exit_code == 125
    assert attempts[1].outcome == "succeeded"
    assert {attempt.instance_id for attempt in attempts} == {"8649021727128195799"}
    assert {attempt.identity_source for attempt in attempts} == {"task_event_text"}


def test_same_vm_retry_produces_one_shared_lifetime() -> None:
    job = load("batch-job-retry.json")
    attempts = normalize_batch_job(
        job, job["tasks"], project="demo-project", location="us-east4"
    )
    assert len(attempts) == 2
    keys = {attempt.lifetimes[0].resource_key for attempt in attempts}
    assert keys == {"gce:demo-project/us-east4-c/8649021727128195799"}
    assert {attempt.job_source_id for attempt in attempts} == {"336"}
    assert attempts[0].lifetimes[0].machine_type == "n2-standard-8"
    assert attempts[0].lifetimes[0].requested_vcpu == Decimal("8")
    assert attempts[0].lifetimes[0].facts["missing_provisioning_overhead"] is True


def test_a_bulk_inserted_flex_start_vm_has_a_provisioning_start() -> None:
    entries = [
        {"timestamp": "2026-12-18T16:14:50Z", "protoPayload": {"methodName": "v1.compute.instances.bulkInsert"},
         "operation": {"id": "bulk", "first": True, "last": True}},
        {"timestamp": "2026-12-18T16:17:17Z", "protoPayload": {"methodName": "v1.compute.instances.delete"},
         "operation": {"id": "delete", "first": True}},
    ]
    bounds = _lifecycle_bounds(entries)
    assert bounds["insert_completed"] == datetime(2026, 12, 18, 16, 14, 50, tzinfo=UTC)
    assert bounds["delete_requested"] == datetime(2026, 12, 18, 16, 17, 17, tzinfo=UTC)


def test_logging_enrichment_supplies_the_lifecycle_window() -> None:
    job = load("batch-job-retry.json")
    bounds = _lifecycle_bounds(load("logging-entries.json"))
    attempts = normalize_batch_job(
        job,
        job["tasks"],
        project="demo-project",
        location="us-east4",
        lifecycles={"8649021727128195799": bounds},
    )
    lifetime = attempts[0].lifetimes[0]
    seconds = (lifetime.observed_end - lifetime.observed_start).total_seconds()
    assert lifetime.timing_method == "compute_insert_complete_to_delete_request"
    assert round(seconds, 6) == 546.386123
    assert "lifecycle_uncertainty" in lifetime.facts


def test_live_compute_identity_is_preferred_and_marked_verified() -> None:
    job = load("batch-job-retry.json")
    instance = _instance_from_compute(load("compute-instance.json"), "demo-project")
    attempts = normalize_batch_job(
        job,
        job["tasks"],
        project="demo-project",
        location="us-east4",
        instances={instance.instance_id: instance},
    )
    lifetime = attempts[0].lifetimes[0]
    assert lifetime.timing_method == "compute_instance_timestamps"
    assert lifetime.facts["verified_vm_identity"] is True
    assert lifetime.facts["provider_labels"]["batch-job-uid"] == "galaxy-batch-demo-336-uid"


def test_provider_success_never_overwrites_a_galaxy_error() -> None:
    job = load("batch-job-galaxy-error.json")
    attempts = normalize_batch_job(
        job, job["tasks"], project="demo-project", location="us-east4"
    )
    assert attempts[0].provider_outcome == "SUCCEEDED"
    assert attempts[0].outcome == "succeeded"
    # The Galaxy state stays on the job record, which this adapter never writes.
    assert attempts[0].job_source_id == "53"


def test_collector_reports_unreadable_resources_as_gaps() -> None:
    client = FakeGcpClient(jobs={})
    collector = BatchCollector(
        client,
        lambda: [
            BatchTarget(
                job_source_id="336",
                external_id="galaxy-batch-demo-336",
                project="demo-project",
                location="us-east4",
                active=True,
            )
        ],
    )
    batch = collector.collect({})
    assert batch.attempts == ()
    assert batch.gaps[0].kind == "batch_resource_unavailable"
    assert batch.gaps[0].recoverable is True
    assert batch.metrics["unresolved"] == 1


def test_active_work_leads_and_terminal_work_still_gets_a_turn() -> None:
    retry = load("batch-job-retry.json")
    error = load("batch-job-galaxy-error.json")
    client = FakeGcpClient(jobs={"galaxy-batch-demo-336": retry, "galaxy-batch-demo-53": error})
    targets = [
        BatchTarget("336", "galaxy-batch-demo-336", "demo-project", "us-east4", active=True),
        BatchTarget("53", "galaxy-batch-demo-53", "demo-project", "us-east4"),
    ]
    collector = BatchCollector(client, lambda: targets, max_targets=1)
    first = collector.collect({})
    assert {attempt.job_source_id for attempt in first.attempts} == {"336"}
    # A single-slot budget cannot reserve reconciliation, so the next cycle
    # leads with it instead of starving it.
    second = collector.collect(first.cursor)
    assert {attempt.job_source_id for attempt in second.attempts} == {"53"}


def targets(active: int, terminal: int = 0) -> list[BatchTarget]:
    return [
        BatchTarget(f"a{index}", f"job-a{index}", "demo-project", "us-east4", active=True)
        for index in range(active)
    ] + [
        BatchTarget(f"t{index}", f"job-t{index}", "demo-project", "us-east4")
        for index in range(terminal)
    ]


def test_active_targets_beyond_one_page_are_not_starved() -> None:
    """Thirty running jobs must all be observed, not the same first page."""
    collector = BatchCollector(FakeGcpClient(jobs={}), lambda: targets(30), max_targets=25)
    cursor: dict = {}
    seen: list[str] = []
    for _ in range(2):
        batch = collector.collect(cursor)
        cursor = dict(batch.cursor)
        seen.extend(gap.detail for gap in batch.gaps)
    selected = {detail.split("Galaxy job ")[-1].rstrip(".") for detail in seen}
    assert selected == {f"a{index}" for index in range(30)}


def test_a_page_of_active_work_is_drained_before_the_next_interval() -> None:
    collector = BatchCollector(FakeGcpClient(jobs={}), lambda: targets(30), max_targets=25)
    first = collector.collect({})
    assert first.exhausted is False
    second = collector.collect(first.cursor)
    assert second.exhausted is True


def test_terminal_reconciliation_keeps_capacity_under_sustained_load() -> None:
    collector = BatchCollector(
        FakeGcpClient(jobs={}), lambda: targets(100, terminal=10), max_targets=25
    )
    batch = collector.collect({})
    observed = {detail.split("Galaxy job ")[-1].rstrip(".") for detail in
                (gap.detail for gap in batch.gaps)}
    assert any(name.startswith("t") for name in observed)
    assert sum(1 for name in observed if name.startswith("a")) >= 20


def test_target_cursors_survive_restart_and_shrinking_lists() -> None:
    collector = BatchCollector(FakeGcpClient(jobs={}), lambda: targets(30), max_targets=25)
    first = collector.collect({})
    # A restarted collector resumes from the persisted cursor.
    resumed = BatchCollector(FakeGcpClient(jobs={}), lambda: targets(30), max_targets=25)
    second = resumed.collect(first.cursor)
    assert second.cursor["active_offset"] == 0
    # Targets disappearing between cycles must not skip the remaining ones.
    shrunk = BatchCollector(FakeGcpClient(jobs={}), lambda: targets(3), max_targets=25)
    batch = shrunk.collect({"active_offset": 27, "terminal_offset": 0})
    observed = {gap.detail.split("Galaxy job ")[-1].rstrip(".") for gap in batch.gaps}
    assert observed == {"a0", "a1", "a2"}


def test_probes_cover_every_operation_collection_performs() -> None:
    """List permission does not imply get, so each call is probed."""
    from rainstone.adapters.gcp_batch import CloudAccessDenied, HttpGcpClient

    denied = {"compute.instances.get"}
    calls: list[str] = []
    client = HttpGcpClient(token_provider=lambda: "token")

    def fake_get(url, params=None, *, operation="read"):
        calls.append(operation)
        if operation in denied:
            raise CloudAccessDenied(operation, "Forbidden")
        return None

    def fake_post(url, payload=None, *, operation="read"):
        calls.append(operation)
        return {}

    client._get = fake_get  # noqa: SLF001 - exercising the probe matrix
    client._post = fake_post  # noqa: SLF001
    results = client.probe_access("demo-project", "us-east4")
    assert set(calls) == {
        "batch.jobs.list",
        "batch.jobs.get",
        "batch.tasks.list",
        "compute.instances.list",
        "compute.instances.get",
        "logging.logEntries.list",
    }
    # A missing resource is a permitted call; a denial is a capability gap.
    assert results["batch.jobs.get"] == "ok"
    assert results["compute.instances.get"] == "denied"


def test_provisioning_model_is_translated_into_catalog_vocabulary() -> None:
    """A lifetime priced against the catalog must speak the catalog's words.

    Batch says how a VM was provisioned; the catalog says how it is charged.
    The AnVIL dev instance ran Batch jobs whose `STANDARD` VMs stayed unpriced
    against `on_demand` rates until these were reconciled.
    """
    from rainstone.adapters.gcp_batch import catalog_purchase_model

    assert catalog_purchase_model("STANDARD") == "on_demand"
    assert catalog_purchase_model("SPOT") == "spot"
    assert catalog_purchase_model("PREEMPTIBLE") == "spot"
    assert catalog_purchase_model("FLEX_START") == "flex_start"
    assert catalog_purchase_model("PROVISIONING_MODEL_UNSPECIFIED") is None
    assert catalog_purchase_model(None) is None
    assert catalog_purchase_model("") is None
    # An unfamiliar model keeps the provider's own word, so it reads as
    # unpriced rather than being charged at a rate it may not deserve.
    assert catalog_purchase_model("RESERVATION_BOUND") == "reservation_bound"


def test_logging_query_has_explicit_window_and_oldest_first():
    from datetime import UTC, datetime

    from rainstone.adapters.gcp_batch import HttpGcpClient

    client = HttpGcpClient(token_provider=lambda: "token")
    payloads = []
    client._post = lambda url, payload, **kwargs: payloads.append(payload) or {}
    client.instance_lifecycle_entries("project", "123", after=datetime(2026, 1, 1, tzinfo=UTC),
                                      before=datetime(2026, 1, 2, tzinfo=UTC))
    assert 'timestamp>="2026-01-01T00:00:00+00:00"' in payloads[0]["filter"]
    assert 'timestamp<="2026-01-02T00:00:00+00:00"' in payloads[0]["filter"]
    assert payloads[0]["orderBy"] == "timestamp asc"


def test_complete_terminal_lifetimes_skip_enrichment_but_incomplete_ones_retry():
    from dataclasses import replace

    job = load("batch-job-retry.json")
    calls = []

    class Client(FakeGcpClient):
        def get_instance(self, *args):
            calls.append("compute")
            return None

        def instance_lifecycle_entries(self, *args, after=None, before=None):
            assert after is not None and before is not None
            calls.append("logging")
            return load("logging-entries.json")

    target = BatchTarget("336", "job", "demo-project", "us-east4")
    client = Client(jobs={"job": job})
    collector = BatchCollector(client, lambda: [target])
    first = collector.collect({})
    lifetime = first.attempts[0].lifetimes[0]
    assert lifetime.observed_start and lifetime.observed_end
    target = replace(target, completed_lifetimes=(lifetime,))
    calls.clear()
    second = collector.collect(first.cursor)
    assert not calls
    assert second.attempts[0].lifetimes[0] == lifetime
    target = replace(target, completed_lifetimes=())
    collector.collect(second.cursor)
    assert calls == ["compute", "logging"]


def test_logging_throttling_degrades_only_enrichment():
    from urllib.error import HTTPError

    class Client(FakeGcpClient):
        def instance_lifecycle_entries(self, *args, **kwargs):
            raise HTTPError("https://logging.invalid", 429, "Too Many Requests", {}, None)

    job = load("batch-job-retry.json")
    batch = BatchCollector(Client(jobs={"job": job}), lambda: [
        BatchTarget("336", "job", "demo-project", "us-east4"),
    ]).collect({})
    assert len(batch.attempts) == 2
    assert batch.gaps[0].kind == "cloud_enrichment_throttled"
    assert batch.gaps[0].recoverable
    assert batch.metrics["observed"] == 1


def test_time_budget_advances_only_processed_targets_and_alternates_groups():
    now = [0]
    seen = []

    class Client(FakeGcpClient):
        def get_batch_job(self, project, location, job_id):
            seen.append(job_id)
            now[0] += 10
            return None

    collector = BatchCollector(Client(jobs={}), lambda: targets(3, terminal=3),
                               budget_seconds=5, monotonic=lambda: now[0])
    cursor = {}
    for _ in range(6):
        batch = collector.collect(cursor)
        assert batch.metrics["observed"] == 1
        cursor = batch.cursor
    assert seen == ["job-a0", "job-t0", "job-a1", "job-t1", "job-a2", "job-t2"]


def test_expired_budget_mid_target_keeps_prior_progress_and_revisits_target():
    from rainstone.adapters.gcp_batch import CollectionBudgetExpired

    class Client(FakeGcpClient):
        def get_batch_job(self, project, location, job_id):
            if job_id == "job-a1":
                raise CollectionBudgetExpired()
            return None

    batch = BatchCollector(Client(jobs={}), lambda: targets(3)).collect({})
    assert batch.cursor["active_offset"] == 1
    assert batch.metrics["observed"] == 1
    assert batch.metrics["budget_exhausted"]


def test_http_request_metrics_include_failed_requests(monkeypatch):
    import urllib.error

    from rainstone.adapters.gcp_batch import HttpGcpClient

    def missing(request, **kwargs):
        raise urllib.error.HTTPError("https://compute.invalid", 404, "Not Found", {}, None)

    monkeypatch.setattr("urllib.request.urlopen", missing)
    client = HttpGcpClient(token_provider=lambda: "secret")
    assert client.get_instance("project", "zone", "123") is None
    assert client.request_metrics["compute.instances.get"]["count"] == 1
    assert client.request_metrics["compute.instances.get"]["total_ms"] >= 0


def test_budget_during_enrichment_retains_task_evidence_for_retry():
    from rainstone.adapters.gcp_batch import CollectionBudgetExpired

    class Client(FakeGcpClient):
        def get_instance(self, *args):
            raise CollectionBudgetExpired()

    job = load("batch-job-retry.json")
    batch = BatchCollector(Client(jobs={"job": job}), lambda: [
        BatchTarget("336", "job", "demo-project", "us-east4"),
    ]).collect({})
    assert len(batch.attempts) == 2
    assert batch.metrics["observed"] == 1
    assert batch.gaps[0].kind == "cloud_enrichment_budget_exhausted"
    assert batch.metrics["budget_exhausted"]
    assert batch.gaps[0].recoverable
    assert batch.attempts[0].lifetimes[0].facts["missing_provisioning_overhead"]


def test_target_that_exceeds_the_whole_budget_records_a_gap_and_advances():
    from rainstone.adapters.gcp_batch import CollectionBudgetExpired

    class Client(FakeGcpClient):
        def get_batch_job(self, project, location, job_id):
            if job_id == "job-a0":
                raise CollectionBudgetExpired()
            return None

    collector = BatchCollector(Client(jobs={}), lambda: targets(3))
    first = collector.collect({})
    assert first.cursor["active_offset"] == 1
    assert first.metrics["budget_exhausted"]
    assert first.gaps[0].kind == "batch_target_budget_exhausted"
    assert "Galaxy job a0" in first.gaps[0].detail
    assert first.gaps[0].recoverable
    second = collector.collect(first.cursor)
    assert second.metrics["observed"] == 2


def two_vm_job() -> dict:
    """The retry fixture with its second attempt on a different VM."""
    job = load("batch-job-retry.json")
    events = job["tasks"][0]["status"]["statusEvents"]
    retried = next(index for index, event in enumerate(events) if event["type"] == "RETRIED")
    for event in events[retried + 1:]:
        event["description"] = event["description"].replace("8649021727128195799", "8649021727128195800")
    return job


def test_denied_enrichment_records_one_gap_per_job():
    calls = []

    class Client(FakeGcpClient):
        def get_instance(self, *args):
            calls.append("compute")
            raise CloudAccessDenied("compute.instances.get", "Forbidden")

    job = two_vm_job()
    batch = BatchCollector(Client(jobs={"job": job}), lambda: [
        BatchTarget("336", "job", "demo-project", "us-east4"),
    ]).collect({})
    assert len(calls) == 1
    assert len({lifetime.resource_key for attempt in batch.attempts for lifetime in attempt.lifetimes}) == 2
    assert [gap.kind for gap in batch.gaps] == ["cloud_enrichment_denied"]
    assert "Galaxy job 336" in batch.gaps[0].detail


def test_logging_throttling_stops_logging_reads_for_the_job():
    from urllib.error import HTTPError

    calls = []

    class Client(FakeGcpClient):
        def instance_lifecycle_entries(self, *args, **kwargs):
            calls.append("logging")
            raise HTTPError("https://logging.invalid", 429, "Too Many Requests", {}, None)

    job = two_vm_job()
    batch = BatchCollector(Client(jobs={"job": job}), lambda: [
        BatchTarget("336", "job", "demo-project", "us-east4"),
    ]).collect({})
    assert len(calls) == 1
    assert [gap.kind for gap in batch.gaps] == ["cloud_enrichment_throttled"]


def test_completed_lifetimes_are_loaded_only_for_the_terminal_page():
    requested = []
    collector = BatchCollector(
        FakeGcpClient(jobs={}), lambda: targets(2, terminal=40), max_targets=5,
        completed_lifetimes=lambda ids: requested.append(list(ids)) or {},
    )
    collector.collect({})
    assert len(requested) == 1
    assert 0 < len(requested[0]) <= 5
    assert all(source_id.startswith("t") for source_id in requested[0])


def test_cleanup_inventory_follows_pages_and_rejects_partial_results(monkeypatch):
    from rainstone.adapters.gcp_batch import CloudAccessDenied, HttpGcpClient

    client = HttpGcpClient(token_provider=lambda: "never-displayed")
    pages = iter([
        {"items": {"zones/a": {"instances": [{"id": "1"}]}}, "nextPageToken": "next"},
        {"items": {"zones/b": {"warning": {"code": "NO_RESULTS_ON_PAGE"}}}},
    ])
    monkeypatch.setattr(client, "_get", lambda *args, **kwargs: next(pages))
    assert client.list_batch_instances("project", "job", "uid") == [{"id": "1"}]
    monkeypatch.setattr(client, "_get", lambda *args, **kwargs: {"warning": {"code": "NO_RESULTS_ON_PAGE"}})
    assert client.list_batch_instances("project", "job", "uid") == []
    monkeypatch.setattr(client, "_get", lambda *args, **kwargs: {"items": {"zones/a": {"warning": {"code": "UNREACHABLE"}}}})
    import pytest
    with pytest.raises(CloudAccessDenied):
        client.list_batch_instances("project", "job", "uid")


def lifetime_of(job: dict, compute: dict | None = None, location: str = "us-central1"):
    instances = {}
    if compute is not None:
        instance = _instance_from_compute(compute, "demo-project")
        instances[instance.instance_id] = instance
    attempts = normalize_batch_job(
        job, job["tasks"], project="demo-project", location=location, instances=instances,
    )
    return attempts[0].lifetimes[0]


def with_policy(job: dict, **policy) -> dict:
    job = json.loads(json.dumps(job))
    job["allocationPolicy"]["instances"][0]["policy"].update(policy)
    return job


def without_status_instances(job: dict) -> dict:
    job = json.loads(json.dumps(job))
    job["status"]["taskGroups"]["group0"]["instances"] = []
    return job


def test_compute_reports_an_attached_gpu_and_the_spot_model() -> None:
    lifetime = lifetime_of(load("batch-job-spot-t4.json"), load("compute-instance-spot-t4.json"))
    assert lifetime.machine_type == "n1-standard-4"
    assert (lifetime.accelerator_type, lifetime.accelerator_count) == ("nvidia-tesla-t4", 1)
    assert lifetime.purchase_model == "spot"
    assert lifetime.facts["accelerator_source"] == "compute_instance"


def test_compute_gpus_of_one_type_are_summed() -> None:
    compute = load("compute-instance-spot-t4.json")
    compute["guestAccelerators"] = compute["guestAccelerators"] * 2
    lifetime = lifetime_of(load("batch-job-spot-t4.json"), compute)
    assert (lifetime.accelerator_type, lifetime.accelerator_count) == ("nvidia-tesla-t4", 2)


def test_two_gpu_types_on_one_vm_are_recorded_and_left_unpriced() -> None:
    compute = load("compute-instance-spot-t4.json")
    compute["guestAccelerators"].append(
        {"acceleratorType": "zones/us-central1-a/acceleratorTypes/nvidia-l4", "acceleratorCount": 1}
    )
    lifetime = lifetime_of(load("batch-job-spot-t4.json"), compute)
    assert (lifetime.accelerator_type, lifetime.accelerator_count) == (None, None)
    assert lifetime.facts["mixed_accelerators"] == {"nvidia-l4": 1, "nvidia-tesla-t4": 1}
    assert "accelerator_source" not in lifetime.facts


def test_a_gpu_entry_without_a_count_is_not_read_as_none() -> None:
    compute = load("compute-instance-spot-t4.json")
    del compute["guestAccelerators"][0]["acceleratorCount"]
    lifetime = lifetime_of(load("batch-job-spot-t4.json"), compute)
    assert lifetime.accelerator_count is None


def test_a_compute_vm_without_gpus_is_observed_to_have_none() -> None:
    lifetime = lifetime_of(load("batch-job-retry.json"), load("compute-instance.json"), "us-east4")
    assert (lifetime.accelerator_type, lifetime.accelerator_count) == ("", 0)
    assert lifetime.purchase_model == "on_demand"


def test_the_batch_policy_supplies_gpus_once_the_vm_is_gone() -> None:
    """Task-group status names the machine type but never its GPUs."""
    job = load("batch-job-spot-t4.json")
    assert job["status"]["taskGroups"]["group0"]["instances"][0]["machineType"]
    lifetime = lifetime_of(job)
    assert lifetime.machine_type == "n1-standard-4"
    assert (lifetime.accelerator_type, lifetime.accelerator_count) == ("nvidia-tesla-t4", 1)
    assert lifetime.purchase_model == "spot"
    assert lifetime.facts["accelerator_source"] == "batch_allocation_policy"


def test_a_batch_policy_without_gpus_is_observed_to_have_none() -> None:
    job = load("batch-job-spot-t4.json")
    del job["allocationPolicy"]["instances"][0]["policy"]["accelerators"]
    lifetime = lifetime_of(job)
    assert (lifetime.accelerator_type, lifetime.accelerator_count) == ("", 0)


def test_the_legacy_policy_shape_is_read_too() -> None:
    lifetime = lifetime_of(load("batch-job-retry.json"), location="us-east4")
    assert (lifetime.accelerator_type, lifetime.accelerator_count) == ("", 0)
    assert lifetime.facts["accelerator_source"] == "batch_allocation_policy"


def test_an_instance_template_gives_no_gpu_evidence() -> None:
    job = load("batch-job-spot-t4.json")
    job["allocationPolicy"]["instances"] = [{"instanceTemplate": "galaxy-gpu-template"}]
    lifetime = lifetime_of(job)
    assert lifetime.machine_type == "n1-standard-4"
    assert lifetime.accelerator_count is None
    assert lifetime.accelerator_type is None


def test_bundled_gpus_are_not_recorded_as_attached() -> None:
    job = load("batch-job-flex-start.json")
    from_compute = lifetime_of(job, load("compute-instance-flex-start.json"))
    from_policy = lifetime_of(job)
    assert from_compute.machine_type == from_policy.machine_type == "a2-highgpu-1g"
    assert (from_compute.accelerator_type, from_compute.accelerator_count) == ("", 0)
    assert (from_policy.accelerator_type, from_policy.accelerator_count) == ("", 0)


def test_gpus_other_than_the_bundled_ones_are_recorded_as_observed() -> None:
    compute = load("compute-instance-flex-start.json")
    compute["guestAccelerators"][0]["acceleratorCount"] = 2
    lifetime = lifetime_of(load("batch-job-flex-start.json"), compute)
    assert (lifetime.accelerator_type, lifetime.accelerator_count) == ("nvidia-tesla-a100", 2)
    g2 = with_policy(
        load("batch-job-flex-start.json"),
        machineType="g2-standard-4", accelerators=[{"type": "nvidia-tesla-t4", "count": "1"}],
    )
    lifetime = lifetime_of(without_status_instances(g2))
    assert lifetime.machine_type == "g2-standard-4"
    assert (lifetime.accelerator_type, lifetime.accelerator_count) == ("nvidia-tesla-t4", 1)


def test_flex_start_is_read_from_compute_and_from_batch() -> None:
    job = load("batch-job-flex-start.json")
    assert lifetime_of(job, load("compute-instance-flex-start.json")).purchase_model == "flex_start"
    assert lifetime_of(job).purchase_model == "flex_start"
    assert lifetime_of(without_status_instances(job)).purchase_model == "flex_start"


def test_compute_preemptible_without_a_model_is_spot() -> None:
    compute = load("compute-instance-spot-t4.json")
    del compute["scheduling"]["provisioningModel"]
    job = with_policy(load("batch-job-spot-t4.json"), provisioningModel="STANDARD")
    assert lifetime_of(job, compute).purchase_model == "spot"


def test_a_missing_model_is_on_demand_only_when_batch_reported_the_shape() -> None:
    job = load("batch-job-spot-t4.json")
    del job["status"]["taskGroups"]["group0"]["instances"][0]["provisioningModel"]
    del job["allocationPolicy"]["instances"][0]["policy"]["provisioningModel"]
    assert lifetime_of(job).purchase_model == "on_demand"
    job["status"]["taskGroups"]["group0"]["instances"][0]["provisioningModel"] = "PROVISIONING_MODEL_UNSPECIFIED"
    assert lifetime_of(job).purchase_model == "on_demand"
    job["status"]["taskGroups"] = {}
    job["allocationPolicy"]["instances"] = [{"instanceTemplate": "galaxy-gpu-template"}]
    compute = load("compute-instance-spot-t4.json")
    del compute["scheduling"]["provisioningModel"]
    compute["scheduling"]["preemptible"] = False
    lifetime = lifetime_of(job, compute)
    assert lifetime.machine_type == "n1-standard-4"
    assert lifetime.purchase_model is None


def test_waiting_for_flex_start_capacity_is_not_charged() -> None:
    """A flex-start job can queue for hours with no VM; the lifetime starts at the VM."""
    job = load("batch-job-flex-start.json")
    waiting = json.loads(json.dumps(job))
    waiting["status"]["state"] = "SCHEDULED"
    waiting["tasks"][0]["status"]["statusEvents"] = waiting["tasks"][0]["status"]["statusEvents"][:1]
    attempts = normalize_batch_job(
        waiting, waiting["tasks"], project="demo-project", location="us-central1",
    )
    assert all(not attempt.lifetimes for attempt in attempts)

    created = provider_time(job["createTime"])
    with_compute = lifetime_of(job, load("compute-instance-flex-start.json"))
    from_task_events = lifetime_of(job)
    assert with_compute.observed_start == provider_time("2026-12-11T11:03:40.912Z")
    assert from_task_events.observed_start == provider_time("2026-12-11T11:05:48.663008700Z")
    for lifetime in (with_compute, from_task_events):
        assert lifetime.observed_start - created > timedelta(hours=2)


def test_pending_attempts_keep_their_gpus_through_json() -> None:
    from rainstone.adapters.contracts import attempt_from_json, attempt_to_json

    job = load("batch-job-spot-t4.json")
    instance = _instance_from_compute(load("compute-instance-spot-t4.json"), "demo-project")
    attempt = normalize_batch_job(
        job, job["tasks"], project="demo-project", location="us-central1",
        instances={instance.instance_id: instance},
    )[0]
    restored = attempt_from_json(json.loads(json.dumps(attempt_to_json(attempt))))
    assert restored == attempt
    assert restored.lifetimes[0].accelerator_count == 1



def test_fixture_lifetimes_read_gpus_and_leave_unlisted_ones_unobserved() -> None:
    from rainstone.ingestion import _fixture_lifetimes

    base = {
        "provider": "gcp", "resource_key": "vm", "resource_uid": "vm",
        "capacity_relationship": "dedicated", "timing_method": "batch_task_events",
    }
    attached, observed_none, unlisted = _fixture_lifetimes([
        {**base, "accelerator_type": "nvidia-tesla-t4", "accelerator_count": 2},
        {**base, "accelerator_type": "", "accelerator_count": 0},
        base,
    ])
    assert (attached.accelerator_type, attached.accelerator_count) == ("nvidia-tesla-t4", 2)
    assert (observed_none.accelerator_type, observed_none.accelerator_count) == ("", 0)
    assert (unlisted.accelerator_type, unlisted.accelerator_count) == (None, None)
