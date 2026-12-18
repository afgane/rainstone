import json
from decimal import Decimal

from rainstone import machine_shapes
from rainstone.config import get_settings
from rainstone.machine_shapes import machine_capacity


def test_a_priced_shape_reports_its_published_size() -> None:
    capacity = machine_capacity("gcp", "n2-highmem-8")
    assert capacity == {"vcpu": "8", "memory_mib": "65536", "gpu": None, "source": "published_machine_shape"}


def test_a_gpu_machine_reports_the_gpus_it_comes_with() -> None:
    capacity = machine_capacity("gcp", "g2-standard-24")
    assert capacity["vcpu"] == "24"
    assert capacity["memory_mib"] == "98304"
    assert capacity["gpu"] == {"count": "2", "model": "NVIDIA L4"}


def test_memory_follows_the_shape_variant() -> None:
    def memory_gib(machine_type: str) -> Decimal:
        return Decimal(machine_capacity("gcp", machine_type)["memory_mib"]) / 1024

    assert memory_gib("n2-standard-4") == 16
    assert memory_gib("n2-highcpu-4") == 4
    assert memory_gib("t2d-standard-2") == 8


def test_a_shape_the_registry_does_not_list_has_no_capacity() -> None:
    assert machine_capacity("gcp", "e2-standard-4") is None
    assert machine_capacity("gcp", "n2-custom-4-8192") is None
    assert machine_capacity("gcp", None) is None


def test_another_provider_is_not_looked_up_by_a_gcp_name() -> None:
    assert machine_capacity("kubernetes", "n2-standard-8") is None


def test_a_missing_registry_removes_sizes_without_failing(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(get_settings(), "machine_shapes_path", tmp_path / "absent.json")
    assert machine_capacity("gcp", "n2-standard-8") is None


def test_the_registry_the_publisher_is_built_on_is_the_one_read(monkeypatch, tmp_path) -> None:
    path = tmp_path / "shapes.json"
    path.write_text(json.dumps({"shapes": [{"machine_type": "x-1", "vcpu": 3, "memory_gib": "1.5"}]}))
    monkeypatch.setattr(get_settings(), "machine_shapes_path", path)
    machine_shapes._shapes.cache_clear()
    try:
        assert machine_capacity("gcp", "x-1")["memory_mib"] == "1536"
    finally:
        machine_shapes._shapes.cache_clear()


def test_gpu_machines_name_the_gpus_they_come_with() -> None:
    assert machine_shapes.bundled_accelerator("g2-standard-24") == ("nvidia-l4", 2)
    assert machine_shapes.bundled_accelerator("a2-highgpu-1g") == ("nvidia-tesla-a100", 1)
    assert machine_shapes.bundled_accelerator("a2-megagpu-16g") == ("nvidia-tesla-a100", 16)
    assert machine_shapes.bundled_accelerator("n1-standard-4") is None
    assert machine_shapes.bundled_accelerator(None) is None


def test_n1_is_the_family_that_carries_attached_gpus() -> None:
    assert machine_shapes.attached_gpu_families() == frozenset({"n1"})
    assert machine_shapes.attached_gpu_model("nvidia-tesla-t4") == "NVIDIA T4"
    assert machine_shapes.attached_gpu_model("nvidia-tesla-v100") is None


def test_n1_and_a2_shapes_report_their_sizes() -> None:
    assert machine_capacity("gcp", "n1-standard-4")["memory_mib"] == "15360"
    assert machine_capacity("gcp", "n1-highmem-2")["memory_mib"] == "13312"
    capacity = machine_capacity("gcp", "a2-highgpu-1g")
    assert capacity["vcpu"] == "12"
    assert capacity["gpu"] == {"count": "1", "model": "NVIDIA A100 40GB"}


def test_an_unreadable_registry_does_not_claim_no_family_carries_gpus(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(get_settings(), "machine_shapes_path", tmp_path / "absent.json")
    assert machine_shapes.attached_gpu_families() is None
    assert machine_shapes.bundled_accelerator("g2-standard-4") is None


def test_a_registry_without_attached_gpus_does_not_claim_none_can_carry_them(monkeypatch, tmp_path) -> None:
    path = tmp_path / "shapes.json"
    path.write_text(json.dumps({"shapes": []}))
    monkeypatch.setattr(get_settings(), "machine_shapes_path", path)
    assert machine_shapes.attached_gpu_families() is None


def test_attached_gpus_are_part_of_the_machine_size() -> None:
    capacity = machine_capacity("gcp", "n1-standard-4", "nvidia-tesla-t4", 2)
    assert capacity["gpu"] == {"count": "2", "model": "NVIDIA T4"}
    assert machine_capacity("gcp", "n1-standard-4", "", 0)["gpu"] is None


def test_an_unknown_attached_gpu_does_not_erase_the_gpus_a_machine_comes_with() -> None:
    capacity = machine_capacity("gcp", "g2-standard-4", "nvidia-unknown", 1)
    assert capacity["gpu"] == {"count": "1", "model": "NVIDIA L4"}
    assert machine_capacity("gcp", "n1-standard-4", "nvidia-unknown", 1)["gpu"] is None
