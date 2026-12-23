from collections import deque

from .errors import ProtoEvolveError
from .model import shortest_upgrade_path, validate_inputs


class _Edge:
    __slots__ = ("to", "rev", "cap")

    def __init__(self, to, rev, cap):
        self.to = to
        self.rev = rev
        self.cap = cap


class _Dinic:
    def __init__(self, node_count):
        self.graph = [[] for _ in range(node_count)]

    def add_edge(self, source, target, capacity):
        forward = _Edge(target, len(self.graph[target]), capacity)
        reverse = _Edge(source, len(self.graph[source]), 0)
        self.graph[source].append(forward)
        self.graph[target].append(reverse)
        return forward

    def max_flow(self, source, sink):
        total = 0
        node_count = len(self.graph)
        infinity = 10 ** 18
        while True:
            level = [-1] * node_count
            level[source] = 0
            queue = deque([source])
            while queue:
                node = queue.popleft()
                for edge in self.graph[node]:
                    if edge.cap > 0 and level[edge.to] < 0:
                        level[edge.to] = level[node] + 1
                        queue.append(edge.to)
            if level[sink] < 0:
                break
            iterator = [0] * node_count

            def dfs(node, pushed):
                if node == sink:
                    return pushed
                while iterator[node] < len(self.graph[node]):
                    edge = self.graph[node][iterator[node]]
                    if edge.cap > 0 and level[edge.to] == level[node] + 1:
                        sent = dfs(edge.to, min(pushed, edge.cap))
                        if sent:
                            edge.cap -= sent
                            self.graph[edge.to][edge.rev].cap += sent
                            return sent
                    iterator[node] += 1
                return 0

            while True:
                sent = dfs(source, infinity)
                if sent == 0:
                    break
                total += sent
        return total


def _schedule_upgrades(clients, paths, windows_count, capacity):
    active = []
    total_required = 0
    for client in clients:
        path = paths.get(client["id"], [])
        if path:
            active.append((client, path))
            total_required += len(path)

    assignments = {window: [] for window in range(1, windows_count + 1)}
    if total_required == 0:
        return assignments

    client_count = len(active)
    source = 0
    client_node_offset = 1
    slot_node_offset = 1 + client_count
    sink = slot_node_offset + windows_count
    network = _Dinic(sink + 1)

    edge_references = []
    for client_index, (client, path) in enumerate(active):
        client_node = client_node_offset + client_index
        network.add_edge(source, client_node, len(path))
        latest_window = min(client["deadline_window"], windows_count)
        for window in range(1, latest_window + 1):
            slot_node = slot_node_offset + (window - 1)
            edge = network.add_edge(client_node, slot_node, 1)
            edge_references.append((client["id"], window, edge))

    for window in range(1, windows_count + 1):
        slot_node = slot_node_offset + (window - 1)
        network.add_edge(slot_node, sink, capacity)

    flow = network.max_flow(source, sink)
    if flow != total_required:
        raise ProtoEvolveError(
            "INFEASIBLE_PLAN",
            "upgrade capacity or deadlines cannot schedule all required protocol jumps",
        )

    for client_id, window, edge in edge_references:
        if edge.cap == 0:
            assignments[window].append(client_id)

    for window in assignments:
        assignments[window].sort()
    return assignments


def build_plan(protocols_raw, fleet_raw, policy_raw):
    normalized = validate_inputs(protocols_raw, fleet_raw, policy_raw)
    protocols = normalized["protocols"]
    clients = normalized["clients"]
    policy = normalized["policy"]
    target_version = policy["target_version"]
    windows_count = policy["windows"]

    paths = {}
    for client in clients:
        if not client["upgradable"]:
            if client["version"] > target_version:
                raise ProtoEvolveError(
                    "INFEASIBLE_PLAN",
                    "non-upgradable client " + client["id"] + " is above target_version",
                )
            continue
        path = shortest_upgrade_path(protocols, client["version"], target_version)
        if path is None:
            raise ProtoEvolveError(
                "UNREACHABLE_CLIENT",
                "client " + client["id"] + " has no upgrade path to target_version",
            )
        if len(path) > client["deadline_window"]:
            raise ProtoEvolveError(
                "INFEASIBLE_PLAN",
                "client " + client["id"] + " cannot reach target before its deadline",
            )
        if len(path) > windows_count:
            raise ProtoEvolveError(
                "INFEASIBLE_PLAN",
                "client " + client["id"] + " needs more jumps than available windows",
            )
        paths[client["id"]] = path

    assignments = _schedule_upgrades(
        clients,
        paths,
        windows_count,
        policy["max_upgrades_per_window"],
    )

    current = {client["id"]: client["version"] for client in clients}
    hop_index = {client["id"]: 0 for client in clients}
    upgrades_by_window = {}

    for window in range(1, windows_count + 1):
        entries = []
        for client_id in sorted(assignments[window]):
            path = paths[client_id]
            index = hop_index[client_id]
            if index >= len(path):
                raise ProtoEvolveError("INFEASIBLE_PLAN", "internal scheduling error")
            from_version = current[client_id]
            to_version = path[index]
            entries.append({
                "client": client_id,
                "from": from_version,
                "to": to_version,
            })
            current[client_id] = to_version
            hop_index[client_id] = index + 1
        upgrades_by_window[window] = entries

    for client in clients:
        client_id = client["id"]
        if client["upgradable"] and hop_index[client_id] != len(paths[client_id]):
            raise ProtoEvolveError("INFEASIBLE_PLAN", "not all upgrades were scheduled")

    current = {client["id"]: client["version"] for client in clients}
    used_versions_per_window = []
    reached_versions_per_window = []
    for window in range(1, windows_count + 1):
        before_versions = set(current.values())
        reached = set()
        for entry in upgrades_by_window[window]:
            client_id = entry["client"]
            if current[client_id] != entry["from"]:
                raise ProtoEvolveError("INFEASIBLE_PLAN", "internal replay mismatch")
            current[client_id] = entry["to"]
            reached.add(entry["to"])
        after_versions = set(current.values())
        used_versions_per_window.append(before_versions | after_versions | reached)
        reached_versions_per_window.append(reached)

    last_used = {}
    for window_index, used in enumerate(used_versions_per_window, start=1):
        for version in used:
            last_used[version] = window_index

    supported = set(client["version"] for client in clients)
    output_windows = []
    for window in range(1, windows_count + 1):
        used_now = used_versions_per_window[window - 1]
        reached_now = reached_versions_per_window[window - 1]
        supported.update(reached_now)

        retired = []
        for version in sorted(list(supported)):
            if version in used_now:
                continue
            last_window = last_used.get(version, 0)
            if last_window < window and (window - last_window) >= 2:
                retired.append(version)
        for version in retired:
            supported.remove(version)

        output_windows.append({
            "window": window,
            "upgrades": upgrades_by_window[window],
            "supported": sorted(supported),
            "retired": sorted(retired),
            "checkpoint": "rollout-w" + str(window),
        })

    final_versions = {}
    for client_id in sorted(current.keys()):
        final_versions[client_id] = current[client_id]

    policy_metadata = {
        "windows": policy["windows"],
        "target_version": policy["target_version"],
        "max_upgrades_per_window": policy["max_upgrades_per_window"],
        "max_downgrades_per_window": policy["max_downgrades_per_window"],
    }
    metadata = {
        "policy": policy_metadata,
        "protocols": {"versions": normalized["protocol_list"]},
        "fleet": {"clients": clients},
    }

    return {
        "windows": output_windows,
        "summary": {
            "target_version": target_version,
            "final_versions": final_versions,
        },
        "metadata": metadata,
    }
