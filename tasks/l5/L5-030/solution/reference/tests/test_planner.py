import copy

from transcode_dispatch import plan_transcode


def make_node(**overrides):
    node = {
        "id": "n1",
        "region": "r1",
        "supported_codecs": ["h264"],
        "max_resolution": "1080p",
        "gpu_count": 0,
        "cpu_cores": 8,
        "bandwidth_mbps": 100,
        "speed_factor": 1.0,
        "max_concurrent_jobs": 1,
        "price_cents_per_min": 10,
        "online": True,
    }
    node.update(overrides)
    return node


def make_storage(**overrides):
    storage = {
        "id": "s1",
        "region": "r1",
        "capacity_gb": 100,
        "used_gb": 0,
        "price_cents_per_gb": 5,
        "online": True,
    }
    storage.update(overrides)
    return storage


def make_job(**overrides):
    job = {
        "id": "j1",
        "codec": "h264",
        "resolution": "1080p",
        "gpu_required": False,
        "min_bandwidth_mbps": 10,
        "cpu_cores": 2,
        "source_size_gb": 2,
        "output_size_gb": 1,
        "estimated_minutes": 10,
        "arrival_minute": 0,
        "deadline_minute": 100,
        "max_cost_cents": 100000,
        "priority": 1,
        "allowed_regions": ["r1"],
    }
    job.update(overrides)
    return job


def expect_value_error(function):
    try:
        function()
    except ValueError:
        return
    raise AssertionError("expected ValueError")


def test_hardware_matching_and_storage_region():
    nodes = [
        make_node(id="n720", max_resolution="720p"),
        make_node(id="n1080", max_resolution="1080p"),
    ]
    storages = [make_storage()]
    job = make_job(resolution="4k", gpu_required=True)

    result = plan_transcode(nodes, storages, [job])
    assert result["unassigned"][0]["reason"] == "no_matching_node"

    job_gpu = make_job(resolution="1080p", gpu_required=True)
    result = plan_transcode(nodes, storages, [job_gpu])
    assert result["unassigned"][0]["reason"] == "no_matching_node"

    good_node = make_node(
        id="good",
        region="r1",
        max_resolution="4k",
        gpu_count=1,
        cpu_cores=16,
        bandwidth_mbps=200,
    )
    bad_bandwidth = make_node(
        id="bad-bw",
        region="r1",
        max_resolution="4k",
        gpu_count=1,
        cpu_cores=16,
        bandwidth_mbps=5,
    )
    storages = [
        make_storage(id="s-good", region="r1"),
        make_storage(id="s-other", region="r2"),
    ]
    job = make_job(
        resolution="4k",
        gpu_required=True,
        min_bandwidth_mbps=100,
        cpu_cores=8,
        allowed_regions=["r1", "r2"],
    )
    result = plan_transcode([bad_bandwidth, good_node], storages, [job])
    assignment = result["assignments"][0]
    assert assignment["node_id"] == "good"
    assert assignment["storage_id"] == "s-good"
    assert assignment["region"] == "r1"

    no_same_region = plan_transcode(
        [good_node],
        [make_storage(id="s2", region="r2")],
        [make_job(resolution="4k", gpu_required=True, allowed_regions=["r1", "r2"])],
    )
    assert no_same_region["unassigned"][0]["reason"] == "no_matching_storage"


def test_cumulative_storage_capacity():
    node = make_node(
        id="n1",
        speed_factor=10.0,
        max_concurrent_jobs=10,
        price_cents_per_min=1,
    )
    storages = [
        make_storage(id="s1", capacity_gb=4, price_cents_per_gb=1),
        make_storage(id="s2", capacity_gb=10, price_cents_per_gb=5),
    ]
    jobs = [
        make_job(id="j1", output_size_gb=3),
        make_job(id="j2", output_size_gb=3),
    ]

    result = plan_transcode([node], storages, jobs)
    assert [item["storage_id"] for item in result["assignments"]] == ["s1", "s2"]

    only_small = [make_storage(id="only", capacity_gb=3)]
    result = plan_transcode([node], only_small, jobs)
    assert result["unassigned"][0]["reason"] == "storage_capacity_exhausted"


def test_concurrency_windows_and_peak():
    node_one = make_node(
        id="n-one",
        speed_factor=1.0,
        max_concurrent_jobs=1,
        price_cents_per_min=1,
    )
    jobs = [
        make_job(id="j1", estimated_minutes=5, deadline_minute=30),
        make_job(id="j2", estimated_minutes=5, deadline_minute=30),
    ]
    result = plan_transcode([node_one], [make_storage()], jobs)
    starts = [item["start_minute"] for item in result["assignments"]]
    ends = [item["end_minute"] for item in result["assignments"]]
    assert starts == [0, 5]
    assert ends == [5, 10]
    assert result["summary"]["peak_concurrency_by_node"]["n-one"] == 1

    node_two = make_node(
        id="n-two",
        speed_factor=1.0,
        max_concurrent_jobs=2,
        price_cents_per_min=1,
    )
    three_jobs = [
        make_job(id="a", estimated_minutes=5, deadline_minute=30),
        make_job(id="b", estimated_minutes=5, deadline_minute=30),
        make_job(id="c", estimated_minutes=5, deadline_minute=30),
    ]
    result = plan_transcode([node_two], [make_storage()], three_jobs)
    assert [item["start_minute"] for item in result["assignments"]] == [0, 0, 5]
    assert result["summary"]["peak_concurrency_by_node"]["n-two"] == 2

    impossible = make_job(
        id="late",
        estimated_minutes=5,
        arrival_minute=0,
        deadline_minute=3,
    )
    result = plan_transcode([node_one], [make_storage()], [impossible])
    assert result["unassigned"][0]["reason"] == "sla_infeasible"


def test_cost_optimality_and_tie_breaking():
    job = make_job(estimated_minutes=2, output_size_gb=2)

    tie_nodes = [
        make_node(
            id="a-node",
            speed_factor=2.0,
            price_cents_per_min=20,
            max_concurrent_jobs=5,
        ),
        make_node(
            id="b-node",
            speed_factor=1.0,
            price_cents_per_min=10,
            max_concurrent_jobs=5,
        ),
    ]
    tie_storages = [
        make_storage(id="s-a", price_cents_per_gb=5),
        make_storage(id="s-b", price_cents_per_gb=5),
    ]
    result = plan_transcode(tie_nodes, tie_storages, [job])
    assignment = result["assignments"][0]
    assert assignment["node_id"] == "a-node"
    assert assignment["storage_id"] == "s-a"
    assert assignment["total_cost_cents"] == 30
    assert assignment["cost_breakdown"]["transcode_cents"] == 20
    assert assignment["cost_breakdown"]["storage_cents"] == 10
    assert (
        assignment["cost_breakdown"]["transcode_cents"]
        + assignment["cost_breakdown"]["storage_cents"]
        == assignment["total_cost_cents"]
    )

    cheaper_nodes = [
        make_node(
            id="expensive",
            speed_factor=2.0,
            price_cents_per_min=10,
            max_concurrent_jobs=5,
        ),
        make_node(
            id="cheap",
            speed_factor=1.0,
            price_cents_per_min=1,
            max_concurrent_jobs=5,
        ),
    ]
    result = plan_transcode(
        cheaper_nodes,
        [make_storage(id="s-cheap", price_cents_per_gb=5)],
        [job],
    )
    assert result["assignments"][0]["node_id"] == "cheap"

    expensive_job = make_job(id="too-costly", max_cost_cents=1)
    result = plan_transcode([make_node()], [make_storage()], [expensive_job])
    assert result["unassigned"][0]["reason"] == "cost_exceeded"


def test_inputs_not_mutated_and_deterministic():
    nodes = [
        make_node(id="n1", max_concurrent_jobs=2),
        make_node(id="n2", region="r2", speed_factor=2.0),
    ]
    storages = [
        make_storage(id="s1", capacity_gb=5),
        make_storage(id="s2", region="r2", capacity_gb=5),
    ]
    jobs = [
        make_job(id="j1", allowed_regions=["r1"]),
        make_job(id="j2", allowed_regions=["r2"], output_size_gb=3),
        make_job(id="j3", allowed_regions=["r1", "r2"], output_size_gb=3),
    ]

    original_nodes = copy.deepcopy(nodes)
    original_storages = copy.deepcopy(storages)
    original_jobs = copy.deepcopy(jobs)

    first = plan_transcode(nodes, storages, jobs)
    second = plan_transcode(nodes, storages, jobs)

    assert nodes == original_nodes
    assert storages == original_storages
    assert jobs == original_jobs
    assert first == second


def test_invalid_configuration_raises_value_error():
    expect_value_error(
        lambda: plan_transcode(
            [make_node(max_resolution="8k")], [make_storage()], [make_job()]
        )
    )
    expect_value_error(
        lambda: plan_transcode(
            [make_node(speed_factor=0.05)], [make_storage()], [make_job()]
        )
    )
    expect_value_error(
        lambda: plan_transcode(
            [make_node(id="same"), make_node(id="same")],
            [make_storage()],
            [make_job()],
        )
    )
    expect_value_error(
        lambda: plan_transcode(
            [make_node()], [make_storage()], [make_job(resolution="8k")]
        )
    )
