import copy

from doc_core.model.operations import canonical_bytes, dedupe_operations, sha256_hex


def initial_state(doc_id):
    return {"doc_id": str(doc_id), "title": "", "blocks": {}}


def apply_operation(state, op):
    kind = op.get("kind")
    payload = op.get("payload") or {}
    if kind == "set_title":
        state["title"] = str(payload.get("title", ""))
    elif kind in ("put_block", "set_block"):
        block_id = str(payload.get("block_id", ""))
        state.setdefault("blocks", {})[block_id] = str(payload.get("text", ""))
    elif kind == "append_text":
        block_id = str(payload.get("block_id", ""))
        blocks = state.setdefault("blocks", {})
        blocks[block_id] = str(blocks.get(block_id, "")) + str(payload.get("text", ""))
    elif kind == "delete_block":
        block_id = str(payload.get("block_id", ""))
        state.setdefault("blocks", {}).pop(block_id, None)
    elif kind == "noop":
        pass
    else:
        raise ValueError("unsupported operation kind in projection: %s" % kind)
    return state


def project_operations(doc_id, ops):
    state = initial_state(doc_id)
    for op in dedupe_operations(ops):
        apply_operation(state, op)
    return state


def state_hash(state):
    return sha256_hex(canonical_bytes(state))


def copy_state(state):
    return copy.deepcopy(state)
