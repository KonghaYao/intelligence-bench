from __future__ import annotations

import http.client
import json
import os
import resource
import shutil
import tempfile
import threading
import time
from pathlib import Path

from . import config
from .server import create_server
from .service import CatalogService

WARMUP_REQUESTS = 30
PROFILE_REQUESTS = 450
UPDATE_AT = "2025-02-28T12:00:00Z"


def build_profile(items, profile=config.BENCH_PROFILE) -> list:
    skus = sorted(items)
    if not skus:
        raise ValueError("catalog is empty")
    hot = skus[:20]
    sequence = []
    for index in range(PROFILE_REQUESTS):
        if index % 3 != 0:
            sku = hot[index % len(hot)]
        else:
            sku = skus[(index * 37 + (index // 5) * 11) % len(skus)]
        kind = "price" if index % 2 == 0 else "stock"
        sequence.append((kind, sku))
    return sequence


def percentile(values, p) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * p / 100.0
    lower = int(k)
    upper = min(lower + 1, len(ordered) - 1)
    value = ordered[lower] + (ordered[upper] - ordered[lower]) * (k - lower)
    return round(value, 4)


def latency_summary(values) -> dict:
    return {
        "p50": percentile(values, 50),
        "p95": percentile(values, 95),
        "p99": percentile(values, 99),
    }


def _http_get(conn, path):
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        body = response.read()
        status = response.status
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception:  # noqa: BLE001
            payload = None
        return status, payload
    except Exception:  # noqa: BLE001
        return 0, None


def run_bench(data_path, profile=config.BENCH_PROFILE) -> dict:
    if profile != config.BENCH_PROFILE:
        raise ValueError(f"unsupported bench profile: {profile}")
    source_path = Path(data_path)
    raw = json.loads(source_path.read_text(encoding="utf-8"))
    items = raw["items"] if isinstance(raw, dict) else raw
    item_map = {str(item["sku"]): item for item in items}
    skus = sorted(item_map)
    sequence = build_profile(item_map, profile)

    tmpdir = tempfile.mkdtemp(prefix="catalogd_bench_")
    server = None
    thread = None
    conn = None
    try:
        work_data = Path(tmpdir) / "catalog.json"
        shutil.copyfile(source_path, work_data)
        service = CatalogService(work_data)
        server = create_server(service, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)

        for index in range(WARMUP_REQUESTS):
            sku = skus[index % min(len(skus), 10)]
            kind = "price" if index % 2 == 0 else "stock"
            _http_get(conn, f"/{kind}?sku={sku}")

        latencies = []
        errors = 0
        phase_start = time.monotonic()
        for kind, sku in sequence:
            start = time.perf_counter()
            status, payload = _http_get(conn, f"/{kind}?sku={sku}")
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            latencies.append(elapsed_ms)
            if status != 200 or payload is None:
                errors += 1
        phase_elapsed = max(time.monotonic() - phase_start, 1e-6)
        throughput = round(len(sequence) / phase_elapsed, 2)
        lat = latency_summary(latencies)

        status, stats_payload = _http_get(conn, "/stats")
        hit_rate = 0.0
        if status == 200 and isinstance(stats_payload, dict):
            hit_rate = round(float(stats_payload.get("hit_rate", 0.0)), 4)

        target_sku = skus[0]
        old_price = float(item_map[target_sku]["price"])
        new_price = round(old_price + 1.25, 2)
        updated = json.loads(work_data.read_text(encoding="utf-8"))
        updated_items = updated["items"] if isinstance(updated, dict) else updated
        for item in updated_items:
            if str(item["sku"]) == target_sku:
                item["price"] = new_price
                item["stock"] = int(item["stock"]) + 5
                item["updated_at"] = UPDATE_AT
        if isinstance(updated, dict):
            updated["version"] = str(updated.get("version", "unknown")) + "-updated"
        tmp_file = work_data.with_suffix(".tmp")
        tmp_file.write_text(json.dumps(updated, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_file, work_data)

        update_start = time.monotonic()
        visible = False
        visibility_ms = -1.0
        while time.monotonic() - update_start < config.MAX_STALE_SECONDS:
            status, payload = _http_get(conn, f"/price?sku={target_sku}")
            if (
                status == 200
                and isinstance(payload, dict)
                and abs(float(payload.get("price", -1)) - new_price) < 1e-9
            ):
                visible = True
                visibility_ms = round((time.monotonic() - update_start) * 1000.0, 2)
                break
            time.sleep(0.02)
        stale_reads = 0
        if not visible:
            visibility_ms = -1.0
            for _ in range(3):
                status, payload = _http_get(conn, f"/price?sku={target_sku}")
                if (
                    status == 200
                    and isinstance(payload, dict)
                    and abs(float(payload.get("price", -1)) - old_price) < 1e-9
                ):
                    stale_reads += 1

        peak_memory_mb = round(
            resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2
        )
        composite = round(
            0.5 * lat["p50"] + 0.3 * lat["p95"] + 0.2 * lat["p99"], 4
        )
        return {
            "profile": profile,
            "requests": len(sequence),
            "warmup_requests": WARMUP_REQUESTS,
            "latency_ms": lat,
            "throughput_rps": throughput,
            "hit_rate": hit_rate,
            "stale_reads": stale_reads,
            "visibility_ms": visibility_ms,
            "peak_memory_mb": peak_memory_mb,
            "error_rate": round(errors / max(1, len(sequence)), 6),
            "composite_metric": composite,
            "max_stale_seconds": config.MAX_STALE_SECONDS,
            "max_peak_memory_mb": config.MAX_PEAK_MEMORY_MB,
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=2)
        shutil.rmtree(tmpdir, ignore_errors=True)
