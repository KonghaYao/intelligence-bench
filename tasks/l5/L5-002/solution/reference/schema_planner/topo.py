import heapq
from .errors import DomainError


def topological_order(tasks):
    indegree = {}
    adjacency = {tid: [] for tid in tasks}
    for tid, task in tasks.items():
        deps = task['depends_on']
        indegree[tid] = len(deps)
        for dep in deps:
            if dep not in tasks:
                raise DomainError('INVALID_REQUEST', 'dependency does not exist')
            adjacency[dep].append(tid)

    ready = [tid for tid, degree in indegree.items() if degree == 0]
    heapq.heapify(ready)
    order = []
    while ready:
        current = heapq.heappop(ready)
        order.append(current)
        for nxt in adjacency[current]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(ready, nxt)

    if len(order) != len(tasks):
        raise DomainError('INVALID_REQUEST', 'dependency cycle detected')
    return order


def longest_chain_length(tasks, order):
    if not order:
        return 0
    distance = {}
    for tid in order:
        deps = tasks[tid]['depends_on']
        best = 0
        for dep in deps:
            if distance[dep] > best:
                best = distance[dep]
        distance[tid] = best + 1
    return max(distance.values())
