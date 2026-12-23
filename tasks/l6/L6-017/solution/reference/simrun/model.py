import hashlib
import json
import random


_RULE_110 = (0, 1, 1, 1, 0, 1, 1, 0)


def canonical_bytes(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def state_sha256(step, cells, total_ones):
    payload = {
        "step": step,
        "cells": list(cells),
        "total_ones": total_ones,
    }
    return hashlib.sha256(canonical_bytes(payload)).hexdigest()


def v1_state_sha256(step, cells, energy):
    payload = {
        "step": step,
        "cells": list(cells),
        "energy": energy,
    }
    return hashlib.sha256(canonical_bytes(payload)).hexdigest()


def initial_state(seed, width):
    rng = random.Random(seed)
    cells = [rng.randint(0, 1) for _ in range(width)]
    return cells, 0


def step_once(cells, total_ones):
    width = len(cells)
    new_cells = [0] * width
    for i in range(width):
        left = cells[(i - 1) % width]
        middle = cells[i]
        right = cells[(i + 1) % width]
        pattern = (left << 2) | (middle << 1) | right
        new_cells[i] = _RULE_110[pattern]
    return new_cells, total_ones + sum(new_cells)
