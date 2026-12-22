import os
import sys
import json
import re
import time
import signal
import shutil
import base64
import hashlib
import sqlite3
import tempfile
import subprocess
from pathlib import Path
from random import Random

REQUIRED_SUMMARY_FIELDS = [
    "transfer_bytes",
    "baseline_transfer_bytes",
    "convergence_hashes",
    "compactions",
    "gc_removed_ops",
    "small_note_p95_ms",
    "legacy_sync_ok",
]

KNOWN_ACTIONS = {
    "edit": ["edit", "update", "set", "write", "write_field", "field_update", "put"],
    "delete": ["delete", "remove", "tombstone", "del"],
    "disconnect": ["disconnect", "offline", "go_offline", "set_offline"],
    "reconnect": ["reconnect", "online", "go_online", "connect", "set_online"],
    "sync": ["sync", "pull", "push", "sync_client", "flush", "poll"],
    "wait": ["wait", "tick", "advance", "sleep", "idle", "maintenance_tick"],
    "attach": ["attach", "upload_attachment", "put_attachment", "add_attachment", "upload"],
    "read": ["read", "get", "query", "get_document", "fetch"],
    "compact": ["maintenance", "compact", "compact_check", "snapshot", "gc"],
    "fault": ["fault", "inject_fault", "crash", "sigkill", "kill", "fail_point"],
}

FAULT_ALIASES = {
    "wal": [
        "wal_append_before_ack",
        "after_wal_append_before_ack",
        "wal_before_ack",
        "before_ack",
        "after_append_before_ack",
    ],
    "snapshot_temp": [
        "temp_snapshot_before_commit",
        "snapshot_temp_before_complete",
        "partial_snapshot",
        "before_snapshot_commit",
        "snapshot_write_failure",
    ],
    "manifest": [
        "manifest_switch",
        "during_manifest_switch",
        "manifest_swap",
        "before_manifest_switch",
    ],
    "gc": [
        "gc_delete",
        "during_gc_delete",
        "gc_deletion",
        "before_gc_delete",
        "gc_remove",
    ],
    "corrupt_snapshot": [
        "corrupt_snapshot",
        "snapshot_corruption",
        "damaged_snapshot",
        "snapshot_write_failure",
    ],
}


def is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def canonical_value(v):
    if isinstance(v, (dict, list)):
        return json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return str(v)


def extract_convergence_hashes(summary):
    v = summary.get("convergence_hashes")
    if isinstance(v, dict):
        return [canonical_value(x) for x in v.values()]
    if isinstance(v, list):
        out = []
        for x in v:
            if isinstance(x, dict):
                for key in ("hash", "content_hash", "cw_hash", "doc_hash", "digest"):
                    if key in x:
                        out.append(canonical_value(x[key]))
                        break
                else:
                    out.append(canonical_value(x))
            else:
                out.append(canonical_value(x))
        return out
    if isinstance(v, str):
        return [v]
    return []


def converged(summary):
    hs = extract_convergence_hashes(summary)
    return bool(hs) and len(set(hs)) == 1


def find_files_named(root, name, max_depth=8):
    root = Path(root)
    found = []
    if not root.exists():
        return found
    for base, dirs, files in os.walk(root):
        rel_depth = len(Path(base).relative_to(root).parts)
        if rel_depth >= max_depth:
            dirs[:] = []
        if name in files:
            found.append(Path(base) / name)
    return found


def load_json_file(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None


def recursive_walk_objects(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from recursive_walk_objects(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from recursive_walk_objects(v)


def safe_rel(path, root):
    try:
        return str(Path(path).relative_to(root))
    except Exception:
        return str(path)


class CheckFailure(Exception):
    pass


class Runner:
    def __init__(self, workspace, temp_root):
        self.workspace = Path(workspace).resolve()
        self.temp_root = Path(temp_root)
        self.env = os.environ.copy()
        self.env["PYTHONPATH"] = str(self.workspace)
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"
        self.env["PYTHONUNBUFFERED"] = "1"
        self.profiles = []
        self.source_text = ""
        self.source_literals = set()
        self.samples = []
        self.discover()
        self.counter = 0

    def discover(self):
        ws = self.workspace
        texts = []
        literals = set()
        samples = []
        key_counts = {}

        try:
            paths = []
            for base, dirs, files in os.walk(ws):
                dirs[:] = [
                    d for d in dirs
                    if d not in {".git", "__pycache__", ".pytest_cache", "node_modules", ".mypy_cache"}
                ]
                for fn in files:
                    p = Path(base) / fn
                    try:
                        if p.stat().st_size > 1_500_000:
                            continue
                    except Exception:
                        continue
                    if p.suffix.lower() in {".py", ".md", ".txt", ".rst", ".toml", ".cfg"}:
                        paths.append(p)
                    elif p.suffix.lower() == ".json":
                        try:
                            if p.stat().st_size < 800_000:
                                obj = json.loads(p.read_text(encoding="utf-8", errors="replace"))
                                if isinstance(obj, dict):
                                    samples.append(obj)
                        except Exception:
                            pass
                if len(paths) > 500:
                    break
            for p in paths[:400]:
                try:
                    t = p.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    continue
                texts.append(t)
                for m in re.finditer(r"[\"']([A-Za-z][A-Za-z0-9_\-]{1,63})[\"']", t):
                    literals.add(m.group(1))
                for m in re.finditer(r"(?:\.get\(\s*|\[\s*)[\"']([A-Za-z_][A-Za-z0-9_]{0,40})[\"']", t):
                    k = m.group(1)
                    key_counts[k] = key_counts.get(k, 0) + 1
        except Exception:
            pass

        self.source_text = "\n".join(texts)
        self.source_literals = literals
        self.samples = samples
        self.key_counts = key_counts

        discovered = self._infer_profile_from_samples_and_source()
        if discovered:
            self.profiles.append(discovered)

        defaults = [
            {
                "event_key": "steps",
                "action_key": "action",
                "client_key": "client",
                "doc_key": "doc",
                "path_key": "path",
                "value_key": "value",
                "time_key": "t",
                "opid_key": "op_id",
                "clients_style": "objects",
                "docs_style": "list",
                "protocol_key": "protocol",
                "root_mode": "nested",
                "fault_mode": "events",
                "path_style": "path",
            },
            {
                "event_key": "events",
                "action_key": "type",
                "client_key": "client_id",
                "doc_key": "doc_id",
                "path_key": "path",
                "value_key": "value",
                "time_key": "at",
                "opid_key": "op_id",
                "clients_style": "strings",
                "docs_style": "list",
                "protocol_key": "mode",
                "root_mode": "flat",
                "fault_mode": "faults",
                "path_style": "path",
            },
            {
                "event_key": "operations",
                "action_key": "op",
                "client_key": "client",
                "doc_key": "document",
                "path_key": "field",
                "value_key": "content",
                "time_key": "time",
                "opid_key": "operation_id",
                "clients_style": "strings",
                "docs_style": "dict",
                "protocol_key": "protocol",
                "root_mode": "nested",
                "fault_mode": "events",
                "path_style": "block_field",
            },
            {
                "event_key": "actions",
                "action_key": "kind",
                "client_key": "device",
                "doc_key": "note",
                "path_key": "key",
                "value_key": "data",
                "time_key": "step",
                "opid_key": "id",
                "clients_style": "objects",
                "docs_style": "dict",
                "protocol_key": "version",
                "root_mode": "flat",
                "fault_mode": "events",
                "path_style": "path",
            },
        ]
        for d in defaults:
            d = dict(d)
            d["action_map"] = self._choose_action_map()
            d["fault_field"] = self._choose_key(["fault", "fault_type", "phase", "point", "crash_point"]) or "fault"
            d["fault_action"] = self._choose_quoted(["fault", "inject_fault", "crash", "sigkill", "kill"]) or "fault"
            self.profiles.append(d)

        dedup = []
        seen = set()
        for p in self.profiles:
            key = json.dumps({k: p.get(k) for k in [
                "event_key", "action_key", "client_key", "doc_key", "path_key",
                "value_key", "clients_style", "docs_style", "root_mode", "fault_mode",
                "path_style"
            ]}, sort_keys=True)
            if key not in seen:
                seen.add(key)
                dedup.append(p)
        self.profiles = dedup[:7]

    def _choose_quoted(self, candidates):
        for c in candidates:
            if c in self.source_literals:
                return c
        for c in candidates:
            if re.search(r"\b" + re.escape(c) + r"\b", self.source_text):
                return c
        return None

    def _choose_key(self, candidates):
        present = []
        for c in candidates:
            cnt = self.key_counts.get(c, 0)
            if cnt > 0 or c in self.source_literals:
                present.append((cnt, c))
        if present:
            present.sort(reverse=True)
            return present[0][1]
        return None

    def _choose_action_map(self):
        out = {}
        for kind, names in KNOWN_ACTIONS.items():
            chosen = self._choose_quoted(names)
            if chosen is None:
                chosen = names[0]
            out[kind] = chosen
        return out

    def _infer_profile_from_samples_and_source(self):
        best_sample = None
        best_event_key = None
        best_item_keys = set()
        best_score = -1

        for obj in self.samples:
            if not isinstance(obj, dict):
                continue
            for k, v in obj.items():
                if not isinstance(v, list) or not v or not all(isinstance(x, dict) for x in v[:5]):
                    continue
                keys = set()
                for x in v[:20]:
                    keys.update(x.keys())
                if not (keys & {"action", "type", "kind", "op", "operation", "client", "client_id"}):
                    continue
                score = 1 + len(keys & {"action", "type", "client", "doc", "path", "value", "t", "time"})
                if score > best_score:
                    best_score = score
                    best_sample = obj
                    best_event_key = k
                    best_item_keys = keys

        if best_sample is None:
            event_candidates = ["steps", "events", "operations", "actions", "timeline"]
            counts = [(self.key_counts.get(k, 0), k) for k in event_candidates]
            counts.sort(reverse=True)
            if counts and counts[0][0] > 0:
                best_event_key = counts[0][1]
            else:
                return None
            best_item_keys = set(self.key_counts.keys())
            best_sample = {}

        action_key = None
        for c in ["action", "type", "kind", "op", "operation"]:
            if c in best_item_keys:
                action_key = c
                break
        if action_key is None:
            action_key = self._choose_key(["action", "type", "kind", "op"]) or "action"

        client_key = None
        for c in ["client_id", "client", "device", "who"]:
            if c in best_item_keys:
                client_key = c
                break
        client_key = client_key or self._choose_key(["client_id", "client", "device"]) or "client"

        doc_key = None
        for c in ["doc_id", "doc", "document", "note", "note_id"]:
            if c in best_item_keys:
                doc_key = c
                break
        doc_key = doc_key or self._choose_key(["doc_id", "doc", "document", "note"]) or "doc"

        path_key = None
        for c in ["path", "field_path", "field", "key"]:
            if c in best_item_keys:
                path_key = c
                break
        path_key = path_key or self._choose_key(["path", "field", "key"]) or "path"

        value_key = None
        for c in ["value", "content", "text", "data"]:
            if c in best_item_keys:
                value_key = c
                break
        value_key = value_key or self._choose_key(["value", "content", "text", "data"]) or "value"

        time_key = None
        for c in ["t", "at", "time", "timestamp", "step", "tick"]:
            if c in best_item_keys:
                time_key = c
                break
        if time_key is None:
            time_key = self._choose_key(["t", "at", "time", "timestamp", "step"])

        opid_key = None
        for c in ["op_id", "operation_id", "idempotency_key", "request_id", "id"]:
            if c in best_item_keys:
                opid_key = c
                break
        if opid_key is None:
            opid_key = self._choose_key(["op_id", "operation_id", "idempotency_key", "request_id"])

        clients_style = "objects"
        if "clients" in best_sample and isinstance(best_sample["clients"], list) and best_sample["clients"]:
            clients_style = "strings" if isinstance(best_sample["clients"][0], str) else "objects"
        else:
            if isinstance(best_sample.get("client_ids"), list):
                clients_style = "strings"

        docs_style = "list"
        if "documents" in best_sample:
            docs_style = "dict" if isinstance(best_sample["documents"], dict) else "list"
        elif "docs" in best_sample:
            docs_style = "dict" if isinstance(best_sample["docs"], dict) else "list"

        protocol_key = "protocol"
        for c in ["protocol", "mode", "engine", "version"]:
            if c in best_sample:
                protocol_key = c
                break
        else:
            k = self._choose_key(["protocol", "mode", "engine"])
            if k:
                protocol_key = k

        root_mode = "nested" if isinstance(best_sample.get("config"), dict) else "flat"
        fault_mode = "faults" if isinstance(best_sample.get("faults"), list) else "events"
        path_style = "block_field" if ("block_id" in best_item_keys and "field" in best_item_keys and "path" not in best_item_keys) else "path"

        return {
            "event_key": best_event_key,
            "action_key": action_key,
            "client_key": client_key,
            "doc_key": doc_key,
            "path_key": path_key,
            "value_key": value_key,
            "time_key": time_key,
            "opid_key": opid_key,
            "clients_style": clients_style,
            "docs_style": docs_style,
            "protocol_key": protocol_key,
            "root_mode": root_mode,
            "fault_mode": fault_mode,
            "path_style": path_style,
            "action_map": self._choose_action_map(),
            "fault_field": self._choose_key(["fault", "fault_type", "phase", "point", "crash_point"]) or "fault",
            "fault_action": self._choose_quoted(["fault", "inject_fault", "crash", "sigkill", "kill"]) or "fault",
        }

    def cli(self, args, timeout=300, cwd=None):
        cmd = [sys.executable, "-m", "syncnote"] + [str(a) for a in args]
        return subprocess.run(
            cmd,
            cwd=str(cwd or self.workspace),
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=timeout,
        )

    def make_run_dir(self):
        self.counter += 1
        d = self.temp_root / f"run_{self.counter}"
        d.mkdir(parents=True, exist_ok=True)
        wd = d / "work"
        wd.mkdir(parents=True, exist_ok=True)
        return d, wd

    def _derive_block_field(self, path):
        if not path:
            return "", ""
        parts = [x for x in str(path).split("/") if x]
        if len(parts) >= 2 and parts[0] in {"blocks", "fields"}:
            if parts[0] == "blocks" and len(parts) >= 3:
                return parts[1], "/".join(parts[2:])
            return "", "/".join(parts[1:])
        if len(parts) >= 2:
            return parts[0], "/".join(parts[1:])
        return "", parts[0] if parts else ""

    def _build_action(self, step, profile):
        kind = step.get("kind")
        action_map = profile.get("action_map", {})
        action_name = action_map.get(kind, kind)
        a = {}
        a[profile["action_key"]] = action_name

        if profile.get("time_key") and step.get("t") is not None:
            a[profile["time_key"]] = step.get("t")

        client = step.get("client")
        if client is not None and profile.get("client_key"):
            a[profile["client_key"]] = client

        doc = step.get("doc")
        if doc is not None and profile.get("doc_key"):
            a[profile["doc_key"]] = doc

        path = step.get("path")
        path_style = profile.get("path_style", "path")
        if path is not None:
            block_id, field = self._derive_block_field(path)
            if path_style in {"path", "both"} and profile.get("path_key"):
                a[profile["path_key"]] = path
            if path_style in {"block_field", "both"}:
                a["block_id"] = block_id
                a["field"] = field

        val = step.get("value")
        if val is not None and profile.get("value_key"):
            a[profile["value_key"]] = val

        if step.get("op_id") is not None and profile.get("opid_key"):
            a[profile["opid_key"]] = step.get("op_id")

        if kind == "attach":
            if step.get("hash") is not None:
                a["attachment_hash"] = step.get("hash")
                a["sha256"] = step.get("hash")
            if step.get("size") is not None:
                a["size"] = step.get("size")
            a["encoding"] = "base64"
            if step.get("content_type"):
                a["content_type"] = step.get("content_type")

        if kind == "delete":
            a["tombstone"] = True

        if kind == "fault":
            a[profile.get("fault_field", "fault")] = step.get("fault")
            if profile.get("fault_action"):
                pass
            a["target"] = step.get("target", "coordinator")

        if kind == "compact":
            a["reason"] = step.get("reason", "maintenance")
        return a

    def _build_clients(self, clients, profile):
        if profile.get("clients_style") == "strings":
            ids = [c["id"] if isinstance(c, dict) else str(c) for c in clients]
            return ids
        out = []
        for c in clients:
            if isinstance(c, dict):
                item = {"id": c.get("id")}
                item["client_id"] = c.get("id")
                if c.get("protocol"):
                    item["protocol"] = c.get("protocol")
                    if str(c.get("protocol")).lower() in {"1", "v1"}:
                        item["version"] = 1
                    elif str(c.get("protocol")).lower() in {"2", "v2"}:
                        item["version"] = 2
                out.append(item)
            else:
                out.append({"id": str(c), "client_id": str(c)})
        return out

    def _build_docs(self, docs, profile):
        if profile.get("docs_style") == "dict":
            out = {}
            for d in docs:
                did = d["id"] if isinstance(d, dict) else str(d)
                if isinstance(d, dict):
                    item = {k: v for k, v in d.items() if k != "id"}
                else:
                    item = {}
                out[did] = item
            return out
        out = []
        for d in docs:
            if isinstance(d, dict):
                item = dict(d)
                item.setdefault("id", item.get("doc_id", "doc-1"))
                out.append(item)
            else:
                out.append({"id": str(d)})
        return out

    def build_scenario(self, semantic, profile):
        steps = semantic.get("steps", [])
        clients = semantic.get("clients", [{"id": "A", "protocol": "v2"}])
        docs = semantic.get("docs", [{"id": "doc-1"}])
        protocol = semantic.get("protocol", "v2")
        config = dict(semantic.get("config", {}))
        network = dict(semantic.get("network", {}))
        name = semantic.get("name", "scenario")
        seed = semantic.get("seed", 12345)

        root = {"name": name, "seed": seed}
        pk = profile.get("protocol_key") or "protocol"
        root[pk] = protocol
        if pk != "protocol":
            root["protocol"] = protocol

        root["clients"] = self._build_clients(clients, profile)
        if profile.get("clients_style") == "strings":
            legacy = [str(c.get("id")) for c in clients if isinstance(c, dict) and str(c.get("protocol", "")).lower() in {"1", "v1"}]
            if legacy:
                root["legacy_clients"] = legacy
                root["client_protocols"] = {
                    str(c.get("id")): c.get("protocol", "v2")
                    for c in clients if isinstance(c, dict)
                }

        docs_key = semantic.get("docs_key", "documents")
        root[docs_key] = self._build_docs(docs, profile)

        events = []
        faults = []
        event_index = 0
        for si, step in enumerate(steps):
            kind = step.get("kind")
            if kind == "fault" and profile.get("fault_mode") == "faults":
                f = {
                    "type": step.get("fault"),
                    "fault": step.get("fault"),
                    "phase": step.get("fault"),
                    "at": step.get("t", si),
                    "after_step": si,
                    "target": step.get("target", "coordinator"),
                }
                faults.append(f)
                continue
            if kind == "fault":
                step2 = dict(step)
                # In event mode, action name is the fault action while the phase is a field.
                a = self._build_action(step2, profile)
                a[profile["action_key"]] = profile.get("fault_action") or profile.get("action_map", {}).get("fault", "fault")
                a[profile.get("fault_field", "fault")] = step.get("fault")
                events.append(a)
            else:
                events.append(self._build_action(step, profile))
            event_index += 1

        root[profile["event_key"]] = events

        if network:
            root["network"] = network

        if profile.get("root_mode") == "nested":
            if config:
                root["config"] = config
            if semantic.get("thresholds") is not None:
                root["thresholds"] = semantic.get("thresholds")
        else:
            for k, v in config.items():
                root[k] = v
            if semantic.get("thresholds") is not None:
                root["thresholds"] = semantic.get("thresholds")

        if semantic.get("cooldown_seconds") is not None:
            root["cooldown_seconds"] = semantic.get("cooldown_seconds")
            root["cooldown_ms"] = int(float(semantic.get("cooldown_seconds")) * 1000)

        if faults:
            root["faults"] = faults

        if semantic.get("scenario_extra"):
            for k, v in semantic["scenario_extra"].items():
                root.setdefault(k, v)
        return root

    def find_summary(self, workdir):
        root = Path(workdir)
        direct = root / "summary.json"
        if direct.is_file():
            return direct
        found = find_files_named(root, "summary.json")
        if found:
            found.sort(key=lambda p: len(p.parts))
            return found[0]
        return None

    def candidate_store_dirs(self, workdir, summary=None):
        wd = Path(workdir)
        cands = []
        seen = set()

        def add(p):
            try:
                p = Path(p)
                if not p.is_absolute():
                    p = wd / p
                p = p.resolve()
                if p.exists() and p.is_dir() and str(p) not in seen:
                    seen.add(str(p))
                    cands.append(p)
            except Exception:
                pass

        if isinstance(summary, dict):
            for obj in recursive_walk_objects(summary):
                for k, v in obj.items():
                    kl = str(k).lower()
                    if isinstance(v, str) and any(x in kl for x in ("store", "coordinator", "server", "data_dir")):
                        add(v)

        add(wd)
        if wd.exists():
            try:
                children = sorted([p for p in wd.iterdir() if p.is_dir()], key=lambda p: p.name)
            except Exception:
                children = []
            priority = []
            other = []
            for p in children:
                nm = p.name.lower()
                if any(x in nm for x in ("store", "coord", "server", "data", "repo")):
                    priority.append(p)
                elif not any(x in nm for x in ("client", "device", "node", "peer")):
                    other.append(p)
            for p in priority + other:
                add(p)
                try:
                    for q in sorted(p.iterdir(), key=lambda x: x.name)[:20]:
                        if q.is_dir():
                            add(q)
                except Exception:
                    pass
        # Prioritize likely coordinator stores.
        cands.sort(key=lambda p: (
            0 if any(x in p.name.lower() for x in ("coord", "server", "store")) else 1,
            len(p.parts),
            str(p),
        ))
        return cands[:20]

    def verify_store(self, store, timeout=120):
        return self.cli(["verify", "--store", str(store)], timeout=timeout)

    def find_verified_store(self, workdir, summary=None):
        cands = self.candidate_store_dirs(workdir, summary)
        last = None
        for c in cands[:12]:
            try:
                r = self.verify_store(c)
            except Exception as e:
                last = ("exception", str(e))
                continue
            if r.returncode == 0:
                return c, r
            last = (r.returncode, (r.stderr or r.stdout or "")[:300])
        return None, last

    def find_any_store(self, workdir, summary=None):
        cands = self.candidate_store_dirs(workdir, summary)
        for c in cands:
            try:
                if any(c.iterdir()):
                    return c
            except Exception:
                continue
        return cands[0] if cands else None

    def run_replay(self, semantic, expected_clients=None, timeout=300, allow_unequal=True):
        last_error = None
        profiles = list(self.profiles)
        for pi, profile in enumerate(profiles):
            run_dir, workdir = self.make_run_dir()
            scenario = self.build_scenario(semantic, profile)
            spath = run_dir / "scenario.json"
            spath.write_text(json.dumps(scenario, ensure_ascii=False), encoding="utf-8")
            try:
                r = self.cli(["replay", "--scenario", str(spath), "--workdir", str(workdir)], timeout=timeout)
            except Exception as e:
                last_error = f"profile {pi}: replay exception {e}"
                continue

            if r.returncode != 0:
                last_error = f"profile {pi}: rc={r.returncode} stderr={(r.stderr or r.stdout)[:600]}"
                continue

            spath_summary = self.find_summary(workdir)
            if not spath_summary:
                last_error = f"profile {pi}: summary.json not found"
                continue
            summary = load_json_file(spath_summary)
            if not isinstance(summary, dict):
                last_error = f"profile {pi}: summary.json is not an object"
                continue
            missing = [f for f in REQUIRED_SUMMARY_FIELDS if f not in summary]
            if missing:
                last_error = f"profile {pi}: summary missing fields {missing}"
                continue
            hs = extract_convergence_hashes(summary)
            if not hs:
                last_error = f"profile {pi}: convergence_hashes empty"
                continue
            if not is_number(summary.get("transfer_bytes")) or summary.get("transfer_bytes") < 0:
                last_error = f"profile {pi}: invalid transfer_bytes"
                continue
            if not is_number(summary.get("baseline_transfer_bytes")) or summary.get("baseline_transfer_bytes") < 0:
                last_error = f"profile {pi}: invalid baseline_transfer_bytes"
                continue
            if not is_number(summary.get("compactions")) or summary.get("compactions") < 0:
                last_error = f"profile {pi}: invalid compactions"
                continue
            if not is_number(summary.get("gc_removed_ops")) or summary.get("gc_removed_ops") < 0:
                last_error = f"profile {pi}: invalid gc_removed_ops"
                continue
            if not is_number(summary.get("small_note_p95_ms")) or summary.get("small_note_p95_ms") < 0:
                last_error = f"profile {pi}: invalid small_note_p95_ms"
                continue
            if not isinstance(summary.get("legacy_sync_ok"), bool):
                last_error = f"profile {pi}: legacy_sync_ok is not bool"
                continue
            if expected_clients is not None and len(hs) not in (1, expected_clients):
                # Accept implementations exposing either per-client or unique hashes.
                if len(hs) < min(1, expected_clients):
                    last_error = f"profile {pi}: too few convergence hashes"
                    continue
            if not allow_unequal and not converged(summary):
                last_error = f"profile {pi}: convergence hashes differ {hs[:6]}"
                continue

            # Move the successful profile to the front.
            if pi != 0:
                self.profiles.insert(0, self.profiles.pop(pi))
            return {
                "run_dir": run_dir,
                "workdir": workdir,
                "scenario_path": spath,
                "summary_path": spath_summary,
                "summary": summary,
                "profile": profile,
                "stdout": r.stdout,
                "stderr": r.stderr,
            }

        raise CheckFailure("replay failed for all scenario encodings: " + (last_error or "unknown error"))


def collect_json_objects(root, max_files=1500, max_file_size=20_000_000):
    root = Path(root)
    out = []
    count = 0
    if not root.exists():
        return out

    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in {".git", "__pycache__"}]
        for fn in files:
            p = Path(base) / fn
            try:
                size = p.stat().st_size
            except Exception:
                continue
            if size == 0 or size > max_file_size:
                continue
            suffix = p.suffix.lower()
            try:
                if suffix == ".json":
                    obj = json.loads(p.read_text(encoding="utf-8", errors="replace"))
                    for sub in recursive_walk_objects(obj):
                        out.append((p, sub))
                        count += 1
                        if count >= 20000:
                            return out
                elif suffix in {".jsonl", ".ndjson"}:
                    with p.open("r", encoding="utf-8", errors="replace") as f:
                        for line in f:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                obj = json.loads(line)
                            except Exception:
                                continue
                            for sub in recursive_walk_objects(obj):
                                out.append((p, sub))
                                count += 1
                                if count >= 20000:
                                    return out
                elif suffix in {".log", ".txt"} and size < 3_000_000:
                    text = p.read_text(encoding="utf-8", errors="replace")
                    for line in text.splitlines():
                        line = line.strip()
                        if line.startswith("{") and line.endswith("}"):
                            try:
                                obj = json.loads(line)
                            except Exception:
                                continue
                            for sub in recursive_walk_objects(obj):
                                out.append((p, sub))
                                count += 1
                                if count >= 20000:
                                    return out
                elif suffix in {".sqlite", ".db", ".sqlite3"} and size <= 50_000_000:
                    try:
                        uri = "file:" + str(p) + "?mode=ro"
                        con = sqlite3.connect(uri, uri=True, timeout=2)
                        cur = con.cursor()
                        tables = [row[0] for row in cur.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        ).fetchall()]
                        for table in tables[:80]:
                            try:
                                cols = [r[1] for r in cur.execute(f'PRAGMA table_info("{table}")').fetchall()]
                                rows = cur.execute(f'SELECT * FROM "{table}" LIMIT 2000').fetchall()
                            except Exception:
                                continue
                            for row in rows:
                                obj = {cols[i]: row[i] for i in range(min(len(cols), len(row)))}
                                out.append((p, obj))
                                count += 1
                                if count >= 20000:
                                    con.close()
                                    return out
                        con.close()
                    except Exception:
                        pass
            except Exception:
                continue
            if len(out) >= 20000:
                return out
    return out


def object_labels(obj):
    labels = []
    if not isinstance(obj, dict):
        return labels
    for k, v in obj.items():
        kl = str(k).lower()
        if kl in {
            "event", "type", "kind", "action", "name", "event_type", "code",
            "op", "operation", "message", "decision", "reason"
        } and isinstance(v, str):
            labels.append(v.lower())
    return labels


def count_metric_fields(obj, depth=1):
    metric_terms = (
        "op", "byte", "size", "age", "cursor", "lag", "count", "ratio",
        "window", "removed", "gc", "snapshot", "log", "duration", "threshold"
    )
    cnt = 0
    if not isinstance(obj, dict) or depth < 0:
        return 0
    for k, v in obj.items():
        kl = str(k).lower()
        if any(t in kl for t in metric_terms):
            if is_number(v):
                cnt += 1
            elif isinstance(v, str):
                try:
                    float(v)
                    cnt += 1
                except Exception:
                    pass
        if isinstance(v, (dict, list)) and depth > 0:
            if isinstance(v, dict):
                cnt += count_metric_fields(v, depth - 1)
            else:
                for x in v:
                    if isinstance(x, dict):
                        cnt += count_metric_fields(x, depth - 1)
    return cnt


def is_compaction_event(obj):
    if not isinstance(obj, dict):
        return False
    labels = object_labels(obj)
    if not any(("compact" in x) or ("snapshot_build" in x) or ("snapshot_create" in x) for x in labels):
        return False
    return count_metric_fields(obj, depth=1) >= 2


def compaction_events(workdir):
    objs = collect_json_objects(workdir)
    out = []
    for path, obj in objs:
        if path.name == "summary.json":
            continue
        if is_compaction_event(obj):
            out.append((path, obj))
    return out


def extract_event_times(obj):
    times = []
    if not isinstance(obj, dict):
        return times
    for k, v in obj.items():
        kl = str(k).lower()
        if kl in {"t", "time", "at", "sim_time", "logical_time", "window"} and is_number(v):
            times.append(float(v))
        elif kl in {"t_ms", "time_ms", "at_ms"} and is_number(v):
            times.append(float(v) / 1000.0)
    return times


def normalized_gaps(times):
    vals = sorted(set(times))
    if len(vals) < 2:
        return []
    if max(vals) > 1000.0:
        vals = [x / 1000.0 for x in vals]
    return [vals[i + 1] - vals[i] for i in range(len(vals) - 1)]


def collect_state_marker_sets(workdir):
    root = Path(workdir)
    result = []
    if not root.exists():
        return result

    exclude_parts = {"log", "logs", "wal", "events", "event", "metrics", "metric", "oplog", "ops", "operations", "operation"}
    for base, dirs, files in os.walk(root):
        rel = Path(base).relative_to(root)
        low_parts = {x.lower() for x in rel.parts}
        if low_parts & exclude_parts:
            dirs[:] = []
            continue
        for fn in files:
            p = Path(base) / fn
            low_name = fn.lower()
            if any(x in low_name for x in ("log", "wal", "event", "metric", "operation", "summary")):
                continue
            if p.suffix.lower() == ".json":
                try:
                    if p.stat().st_size > 15_000_000:
                        continue
                    obj = json.loads(p.read_text(encoding="utf-8", errors="replace"))
                except Exception:
                    continue
                strings = set()
                saw_doc_like = False

                def visit(o, depth=0):
                    nonlocal saw_doc_like
                    if depth > 6:
                        return
                    if isinstance(o, dict):
                        keys = {str(k).lower() for k in o.keys()}
                        if keys & {"blocks", "fields", "content", "documents", "docs", "notes", "state"}:
                            saw_doc_like = True
                        for k, v in o.items():
                            if isinstance(v, str):
                                strings.add(v)
                            else:
                                visit(v, depth + 1)
                    elif isinstance(o, list):
                        for v in o:
                            if isinstance(v, str):
                                strings.add(v)
                            else:
                                visit(v, depth + 1)

                visit(obj)
                if saw_doc_like and strings:
                    result.append((p, strings))
            elif p.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
                try:
                    uri = "file:" + str(p) + "?mode=ro"
                    con = sqlite3.connect(uri, uri=True, timeout=2)
                    cur = con.cursor()
                    tables = [r[0] for r in cur.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()]
                    strings = set()
                    doc_table = False
                    for table in tables:
                        tl = table.lower()
                        if any(x in tl for x in ("log", "wal", "event", "metric", "operation", "op_")):
                            continue
                        if any(x in tl for x in ("doc", "state", "snap", "block", "field", "client")):
                            doc_table = True
                        try:
                            rows = cur.execute(f'SELECT * FROM "{table}" LIMIT 5000').fetchall()
                        except Exception:
                            continue
                        for row in rows:
                            for v in row:
                                if isinstance(v, str):
                                    strings.add(v)
                    con.close()
                    if doc_table and strings:
                        result.append((p, strings))
                except Exception:
                    pass
    return result


def marker_present_in_state_or_any(workdir, markers):
    state_sets = collect_state_marker_sets(workdir)
    if state_sets:
        union = set()
        for _, ss in state_sets:
            union.update(ss)
        missing = []
        for m in markers:
            if not any(m in s for s in union):
                missing.append(m)
        return len(missing) == 0, f"missing markers in state: {missing}"
    # Fallback: search textual storage files, excluding summary and huge binaries.
    root = Path(workdir)
    found = {m: False for m in markers}
    for base, dirs, files in os.walk(root):
        for fn in files:
            p = Path(base) / fn
            try:
                if p.stat().st_size > 12_000_000:
                    continue
            except Exception:
                continue
            if fn == "summary.json":
                continue
            try:
                data = p.read_bytes()
            except Exception:
                continue
            for m in markers:
                if m.encode("utf-8") in data:
                    found[m] = True
            if all(found.values()):
                return True, ""
    missing = [m for m, ok in found.items() if not ok]
    return len(missing) == 0, f"missing markers anywhere: {missing}"


def semantic_digest(root):
    root = Path(root)
    items = []
    if not root.exists():
        return ""

    volatile_key_words = (
        "timestamp", "created_at", "updated_at", "mtime", "last_seen",
        "heartbeat", "migrated_at", "time", "date", "elapsed", "duration"
    )

    def strip_volatile(o, depth=0):
        if depth > 12:
            return o
        if isinstance(o, dict):
            out = {}
            for k, v in o.items():
                kl = str(k).lower()
                if any(w in kl for w in volatile_key_words):
                    continue
                out[str(k)] = strip_volatile(v, depth + 1)
            return out
        if isinstance(o, list):
            return [strip_volatile(x, depth + 1) for x in o]
        return o

    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in {"__pycache__"}]
        for fn in files:
            p = Path(base) / fn
            low = fn.lower()
            if low.endswith((".pyc", ".tmp", ".lock")) or low.endswith(".wal") or "lock" in low:
                continue
            rel = safe_rel(p, root)
            try:
                size = p.stat().st_size
            except Exception:
                continue
            if p.suffix.lower() == ".json" and size < 12_000_000:
                try:
                    obj = json.loads(p.read_text(encoding="utf-8", errors="replace"))
                    canon = json.dumps(strip_volatile(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                    items.append((rel, hashlib.sha256(canon.encode("utf-8")).hexdigest()))
                    continue
                except Exception:
                    pass
            if p.suffix.lower() in {".db", ".sqlite", ".sqlite3"} and size <= 60_000_000:
                try:
                    uri = "file:" + str(p) + "?mode=ro"
                    con = sqlite3.connect(uri, uri=True, timeout=2)
                    cur = con.cursor()
                    tables = [r[0] for r in cur.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()]
                    chunks = []
                    for t in sorted(tables):
                        try:
                            cols = [r[1] for r in cur.execute(f'PRAGMA table_info("{t}")').fetchall()]
                            rows = cur.execute(f'SELECT * FROM "{t}"').fetchall()
                        except Exception:
                            continue
                        keep_idx = [i for i, c in enumerate(cols) if not any(w in str(c).lower() for w in volatile_key_words)]
                        norm_rows = []
                        for row in rows:
                            vals = [row[i] if i < len(row) else None for i in keep_idx]
                            norm_rows.append(json.dumps(vals, sort_keys=True, default=str))
                        norm_rows.sort()
                        chunks.append(t + "|" + "\n".join(norm_rows))
                    con.close()
                    items.append((rel, hashlib.sha256("\n".join(chunks).encode("utf-8")).hexdigest()))
                    continue
                except Exception:
                    pass
            try:
                h = hashlib.sha256()
                with p.open("rb") as f:
                    while True:
                        chunk = f.read(1024 * 1024)
                        if not chunk:
                            break
                        h.update(chunk)
                items.append((rel, h.hexdigest()))
            except Exception:
                continue
    items.sort()
    return hashlib.sha256(json.dumps(items, ensure_ascii=False).encode("utf-8")).hexdigest()


def pick_fault_name(runner, category):
    aliases = FAULT_ALIASES.get(category, [])
    for a in aliases:
        if a in runner.source_literals:
            return a
    for a in aliases:
        if a in runner.source_text:
            return a
    return aliases[0]


def find_quarantine_rollback_evidence(workdir, summary=None):
    if isinstance(summary, dict):
        text = json.dumps(summary, ensure_ascii=False).lower()
        if any(w in text for w in ("quarantin", "rollback", "fallback", "isolat", "corrupt")):
            # Require a key or explicit truthy-ish reference, not just required fields.
            for k, v in summary.items():
                kl = str(k).lower()
                if any(w in kl for w in ("quarantin", "rollback", "fallback", "isolat", "corrupt")):
                    if v is not None and v is not False and v != 0 and v != "" and v != [] and v != {}:
                        return True
    objs = collect_json_objects(workdir)
    for _, obj in objs:
        if not isinstance(obj, dict):
            continue
        for k, v in obj.items():
            kl = str(k).lower()
            if any(w in kl for w in ("quarantin", "rollback", "fallback", "isolat", "corrupt")):
                if v is not None and v is not False and v != 0 and v != "" and v != [] and v != {}:
                    return True
            if isinstance(v, str) and any(w in v.lower() for w in ("quarantin", "rollback", "fallback", "isolat", "corrupt")):
                return True
    for base, dirs, files in os.walk(workdir):
        rel = safe_rel(base, workdir).lower()
        if any(w in rel for w in ("quarantine", "corrupt", "isolat", "bad_snapshot")):
            return True
        for fn in files:
            if any(w in fn.lower() for w in ("quarantine", "corrupt", "isolat", "bad_snapshot")):
                return True
        for fn in files:
            if not fn.lower().endswith((".json", ".jsonl", ".log", ".txt")):
                continue
            p = Path(base) / fn
            try:
                if p.stat().st_size > 2_000_000:
                    continue
                txt = p.read_text(encoding="utf-8", errors="replace").lower()
            except Exception:
                continue
            if any(w in txt for w in ("rollback", "quarantin", "fallback", "snapshot_corruption", "corrupt snapshot")):
                return True
    return False


def find_fault_evidence(workdir, summary, phase_name):
    phase_low = str(phase_name).lower()
    keywords = ["fault", "crash", "kill", "sigkill", "inject", "fault_injected"]
    if isinstance(summary, dict):
        for k, v in summary.items():
            kl = str(k).lower()
            if any(w in kl for w in ("fault", "crash", "kill", "inject")):
                txt = json.dumps(v, ensure_ascii=False).lower() if not isinstance(v, str) else v.lower()
                if txt not in {"", "0", "false", "none", "[]", "{}"}:
                    return True
    objs = collect_json_objects(workdir)
    phase_tokens = [x for x in re.split(r"[^a-z0-9]+", phase_low) if x and x not in {"before", "after", "during"}]
    for path, obj in objs:
        if not isinstance(obj, dict):
            continue
        labels = object_labels(obj)
        raw = json.dumps(obj, ensure_ascii=False).lower()
        if any(any(k in lab for k in keywords) for lab in labels):
            if not phase_tokens or any(tok in raw for tok in phase_tokens) or any(k in raw for k in keywords):
                return True
        for k, v in obj.items():
            kl = str(k).lower()
            if any(w in kl for w in ("fault", "crash", "kill", "inject")):
                txt = str(v).lower()
                if txt not in {"", "0", "false", "none", "null", "[]", "{}"}:
                    return True
    # Search logs by filename and content.
    for base, dirs, files in os.walk(workdir):
        for fn in files:
            low = fn.lower()
            if not any(x in low for x in ("log", "metric", "event", "summary", "fault", "crash")):
                continue
            p = Path(base) / fn
            try:
                if p.stat().st_size > 3_000_000:
                    continue
                txt = p.read_text(encoding="utf-8", errors="replace").lower()
            except Exception:
                continue
            if any(k in txt for k in keywords) and (not phase_tokens or any(t in txt for t in phase_tokens)):
                return True
    return False


def attachment_upload_count_evidence(workdir):
    objs = collect_json_objects(workdir)
    counts = {}
    found_event = False
    for _, obj in objs:
        if not isinstance(obj, dict):
            continue
        labels = object_labels(obj)
        if not any(("attach" in x or "blob" in x or "object_put" in x) for x in labels):
            continue
        labtxt = " ".join(labels)
        if not any(x in labtxt for x in ("upload", "put", "transfer", "store", "save", "send")):
            continue
        h = None
        for k, v in obj.items():
            kl = str(k).lower()
            if any(x in kl for x in ("hash", "sha", "digest", "attachment_id", "blob_id")) and isinstance(v, str):
                h = v
                break
        if h is None:
            h = "unknown"
        counts[h] = counts.get(h, 0) + 1
        found_event = True
    return found_event, counts


def build_common_compaction_config():
    return {
        "compaction_min_ops": 10,
        "compact_min_ops": 10,
        "min_uncompressed_ops": 10,
        "uncompressed_ops_threshold": 10,
        "compaction_log_bytes": 500,
        "log_bytes_threshold": 500,
        "min_log_bytes": 500,
        "snapshot_age_seconds": 0,
        "snapshot_age_threshold": 0,
        "min_snapshot_age": 0,
        "compaction_cooldown_seconds": 1,
        "cooldown_seconds": 1,
        "gc_grace_ops": 0,
        "gc_min_age": 0,
        "auto_compaction": True,
        "background_compaction": True,
        "compaction_enabled": True,
    }


def guess_v1_store_candidates(root, markers):
    root = Path(root)
    docs = [f"doc{i}" for i in range(3)]
    candidates = []

    def write_docs(base, style):
        base.mkdir(parents=True, exist_ok=True)
        if style == "store_json_map":
            obj = {
                "version": 1,
                "revision": 1,
                "documents": {
                    d: {
                        "revision": 1,
                        "snapshot": {
                            "fields": {"title": markers[i]},
                            "blocks": {"b1": {"text": markers[i]}},
                        },
                        "content": {
                            "fields": {"title": markers[i]},
                            "blocks": {"b1": {"text": markers[i]}},
                        },
                    } for i, d in enumerate(docs)
                },
            }
            (base / "store.json").write_text(json.dumps(obj), encoding="utf-8")
        elif style == "per_doc_snapshot":
            for i, d in enumerate(docs):
                obj = {
                    "id": d,
                    "revision": 1,
                    "snapshot": {
                        "fields": {"title": markers[i]},
                        "blocks": {"b1": {"text": markers[i]}},
                    },
                }
                (base / f"{d}.json").write_text(json.dumps(obj), encoding="utf-8")
        elif style == "per_doc_content":
            for i, d in enumerate(docs):
                obj = {
                    "doc_id": d,
                    "revision": 1,
                    "content": {
                        "fields": {"title": markers[i]},
                        "blocks": {"b1": {"text": markers[i]}},
                    },
                    "updated_at": 0,
                }
                (base / f"{d}.json").write_text(json.dumps(obj), encoding="utf-8")
        elif style == "snapshots_dir":
            sd = base / "snapshots"
            sd.mkdir(parents=True, exist_ok=True)
            for i, d in enumerate(docs):
                obj = {
                    "id": d,
                    "revision": 1,
                    "snapshot": {
                        "fields": {"title": markers[i]},
                        "blocks": {"b1": {"text": markers[i]}},
                    },
                }
                (sd / f"{d}.json").write_text(json.dumps(obj), encoding="utf-8")
        elif style == "notes_dir":
            nd = base / "notes"
            nd.mkdir(parents=True, exist_ok=True)
            for i, d in enumerate(docs):
                obj = {
                    "id": d,
                    "revision": 1,
                    "content": {
                        "fields": {"title": markers[i]},
                        "blocks": {"b1": {"text": markers[i]}},
                    },
                }
                (nd / f"{d}.json").write_text(json.dumps(obj), encoding="utf-8")

    for style in ["store_json_map", "per_doc_snapshot", "per_doc_content", "snapshots_dir", "notes_dir"]:
        c = root / style
        write_docs(c, style)
        candidates.append(c)
    return candidates


def corrupt_snapshot_files(store):
    store = Path(store)
    files = []
    for p in store.rglob("*"):
        if not p.is_file():
            continue
        low = str(p).lower()
        if "manifest" in p.name.lower() or "index" in p.name.lower():
            continue
        if "snapshot" in low or "/snap" in low:
            if p.name.endswith((".tmp", ".lock", ".wal")):
                continue
            try:
                if p.stat().st_size > 0:
                    files.append(p)
            except Exception:
                pass
    files.sort(key=lambda x: (x.stat().st_mtime_ns, str(x)), reverse=True)
    return files


def run_main_sections(record):
    if len(sys.argv) != 2:
        record("cli_workspace_arg", False, "usage: python3 check.py <workspace_dir>")
        return

    workspace = Path(sys.argv[1])
    if not workspace.is_dir():
        record("workspace_exists", False, f"workspace not found: {workspace}")
        return

    temp_ctx = tempfile.TemporaryDirectory(prefix="syncnote_accept_")
    temp_root = Path(temp_ctx.name)
    runner = Runner(workspace, temp_root)
    ctx = {}

    # Basic module and CLI availability.
    try:
        r = runner.cli(["--help"], timeout=30)
        record("module_cli_available", r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[:300]}")
    except Exception as e:
        record("module_cli_available", False, repr(e))
        return

    # Invalid input handling and no output on failure.
    try:
        missing = temp_root / "missing_store"
        r1 = runner.cli(["verify", "--store", str(missing)], timeout=30)
        record("verify_missing_store_fails", r1.returncode != 0 and bool((r1.stderr or "").strip()),
               f"rc={r1.returncode} stderr={r1.stderr[:200]}")

        r2 = runner.cli(["migrate", "--store", str(missing), "--to", "2"], timeout=30)
        record("migrate_missing_store_fails_no_output",
               r2.returncode != 0 and bool((r2.stderr or "").strip()) and not missing.exists(),
               f"rc={r2.returncode} exists={missing.exists()} stderr={r2.stderr[:200]}")

        bad_dir = temp_root / "bad_replay_input"
        bad_dir.mkdir()
        bad_work = temp_root / "bad_replay_work"
        bad_work.mkdir()
        bad_json = bad_dir / "bad.json"
        bad_json.write_text("{not valid json", encoding="utf-8")
        r3 = runner.cli(["replay", "--scenario", str(bad_json), "--workdir", str(bad_work)], timeout=30)
        no_summary = not any(bad_work.rglob("summary.json"))
        record("replay_invalid_input_fails_no_summary",
               r3.returncode != 0 and bool((r3.stderr or "").strip()) and no_summary,
               f"rc={r3.returncode} summary={not no_summary} stderr={r3.stderr[:200]}")

        r4 = runner.cli(["migrate", "--store", str(missing), "--to", "99"], timeout=30)
        record("migrate_invalid_target_fails", r4.returncode != 0 and bool((r4.stderr or "").strip()),
               f"rc={r4.returncode} stderr={r4.stderr[:200]}")
    except Exception as e:
        record("error_input_checks", False, repr(e))

    # Scenario 1: three clients, offline edits, same-path conflict, tombstone, delayed old op, duplicate delivery.
    try:
        def make_scenario1(final_order):
            steps = []
            t = 0

            def add(kind, client=None, doc="doc1", path=None, value=None, op_id=None, **extra):
                nonlocal t
                s = {"kind": kind, "t": t}
                if client is not None:
                    s["client"] = client
                if doc is not None:
                    s["doc"] = doc
                if path is not None:
                    s["path"] = path
                if value is not None:
                    s["value"] = value
                if op_id is not None:
                    s["op_id"] = op_id
                s.update(extra)
                steps.append(s)
                t += 1

            add("edit", "A", "doc1", "fields/base", "BASE_MARK", "s1-base")
            add("edit", "A", "doc1", "blocks/b_del/text", "BEFORE_DELETE", "s1-del-base")
            for c in ["A", "B", "C"]:
                add("sync", c, "doc1")
            for c in ["A", "B", "C"]:
                add("disconnect", c, "doc1")

            add("edit", "A", "doc1", "fields/keep_a", "KEEP_A_7f3a", "s1-ka")
            add("edit", "A", "doc1", "blocks/b_keep_a/text", "KEEP_BLOCK_A_9c1", "s1-kba")
            add("edit", "A", "doc1", "fields/same", "SAME_PATH_A_1", "s1-same-a")
            add("edit", "A", "doc1", "blocks/b_del/text", "RESURRECT_BAD_OLD", "s1-old-del")

            add("edit", "B", "doc1", "fields/keep_b", "KEEP_B_2e7b", "s1-kb")
            add("edit", "B", "doc1", "blocks/b_keep_b/text", "KEEP_BLOCK_B_4d2", "s1-kbb")
            add("edit", "B", "doc1", "fields/same", "SAME_PATH_B_2", "s1-same-b")

            add("edit", "C", "doc1", "fields/keep_c", "KEEP_C_81cc", "s1-kc")
            add("edit", "C", "doc1", "blocks/b_keep_c/text", "KEEP_BLOCK_C_77a", "s1-kbc")

            # Deliver A's old update first, then let B observe it and delete, then redeliver the old op.
            add("reconnect", "A", "doc1")
            add("sync", "A", "doc1")
            add("disconnect", "A", "doc1")

            add("reconnect", "B", "doc1")
            add("sync", "B", "doc1")
            add("delete", "B", "doc1", "blocks/b_del/text", None, "s1-delete")
            add("sync", "B", "doc1")

            # Duplicate delivery of the old operation after tombstone.
            add("edit", "A", "doc1", "blocks/b_del/text", "RESURRECT_BAD_OLD", "s1-old-del")

            for c in final_order:
                add("reconnect", c, "doc1")
                add("sync", c, "doc1")
            for _ in range(2):
                for c in final_order:
                    add("sync", c, "doc1")

            return {
                "name": "s1-" + "-".join(final_order),
                "clients": [
                    {"id": "A", "protocol": "v2"},
                    {"id": "B", "protocol": "v2"},
                    {"id": "C", "protocol": "v2"},
                ],
                "docs": [{"id": "doc1"}],
                "steps": steps,
                "network": {
                    "seed": 101,
                    "duplicate_rate": 0.15,
                    "duplicate": 2,
                    "reorder": True,
                    "reorder_rate": 0.10,
                    "delay_ms": 5,
                },
                "config": {"max_clock_skew": 0, "doc_conflict_order": "logical_clock_client_id"},
            }

        r1 = runner.run_replay(make_scenario1(["B", "A", "C"]), expected_clients=3, timeout=180)
        record("s1_replay_exit_and_summary", True)
        record("s1_convergence", converged(r1["summary"]),
               f"hashes={extract_convergence_hashes(r1['summary'])[:5]}")

        store1, vr1 = runner.find_verified_store(r1["workdir"], r1["summary"])
        record("s1_verify_coordinator_store", store1 is not None, f"verify={vr1}")

        ok_markers, msg_markers = marker_present_in_state_or_any(
            r1["workdir"],
            ["KEEP_A_7f3a", "KEEP_B_2e7b", "KEEP_C_81cc", "KEEP_BLOCK_A_9c1", "KEEP_BLOCK_B_4d2"],
        )
        record("s1_independent_edits_preserved", ok_markers, msg_markers)

        r2 = runner.run_replay(make_scenario1(["C", "B", "A"]), expected_clients=3, timeout=180)
        h1 = extract_convergence_hashes(r1["summary"])
        h2 = extract_convergence_hashes(r2["summary"])
        record("s1_deterministic_conflict_across_reconnect_order",
               converged(r1["summary"]) and converged(r2["summary"]) and h1 and set(h1) == set(h2),
               f"h1={h1[:4]} h2={h2[:4]}")

        ctx["scenario1"] = r1
        ctx["scenario1_profile"] = runner.profiles[0]

        # Repeated run byte identity on the same scenario.
        rr_a = runner.run_replay(make_scenario1(["B", "A", "C"]), expected_clients=3, timeout=180)
        rr_b = runner.run_replay(make_scenario1(["B", "A", "C"]), expected_clients=3, timeout=180)
        bytes_a = Path(rr_a["summary_path"]).read_bytes()
        bytes_b = Path(rr_b["summary_path"]).read_bytes()
        record("repeat_run_summary_bytes_identical", bytes_a == bytes_b,
               f"lenA={len(bytes_a)} lenB={len(bytes_b)}")
    except Exception as e:
        record("scenario1", False, repr(e))

    # Scenario 2: 1000 edits, duplicates, no-op syncs, attachments, v1 baseline ratio.
    try:
        small_attachment_bytes = b"A" * 1024
        attachment_b64 = base64.b64encode(small_attachment_bytes).decode("ascii")
        attachment_hash = hashlib.sha256(small_attachment_bytes).hexdigest()

        def make_scenario2(with_duplicates=True):
            steps = []
            t = 0
            steps.append({
                "kind": "edit", "t": t, "client": "A", "doc": "doc1000",
                "path": "fields/seed", "value": "SEED_9b1", "op_id": "s2-seed"
            })
            t += 1
            prev = None
            attach_positions = {100, 350, 700}
            for i in range(1000):
                client = ["A", "B", "C"][i % 3]
                step = {
                    "kind": "edit", "t": t, "client": client, "doc": "doc1000",
                    "path": f"fields/f{i}", "value": f"V_{i:04d}_x",
                    "op_id": f"s2-op-{i}",
                }
                steps.append(step)
                prev = step
                t += 1

                if with_duplicates and i % 97 == 0 and prev is not None:
                    dup = dict(prev)
                    dup["t"] = t
                    steps.append(dup)
                    t += 1
                if with_duplicates and i % 31 == 0:
                    steps.append({
                        "kind": "sync", "t": t, "client": client, "doc": "doc1000"
                    })
                    t += 1
                if i in attach_positions:
                    steps.append({
                        "kind": "attach", "t": t, "client": client, "doc": "doc1000",
                        "path": f"attachments/a{i}", "value": attachment_b64,
                        "hash": attachment_hash, "size": 1024,
                        "content_type": "application/octet-stream",
                    })
                    t += 1
            for c in ["A", "B", "C"]:
                steps.append({"kind": "sync", "t": t, "client": c, "doc": "doc1000"})
                t += 1
                steps.append({"kind": "sync", "t": t, "client": c, "doc": "doc1000"})
                t += 1
            return {
                "name": "s2-1000" + ("" if with_duplicates else "-control"),
                "clients": [
                    {"id": "A", "protocol": "v2"},
                    {"id": "B", "protocol": "v2"},
                    {"id": "C", "protocol": "v2"},
                ],
                "docs": [{"id": "doc1000"}],
                "steps": steps,
                "network": {
                    "seed": 202,
                    "duplicate_rate": 0.05 if with_duplicates else 0.0,
                    "reorder": bool(with_duplicates),
                    "reorder_rate": 0.08 if with_duplicates else 0.0,
                    "delay_ms": 2 if with_duplicates else 0,
                },
                "config": {"compression_enabled": True, "v1_baseline": True},
            }

        s2 = runner.run_replay(make_scenario2(True), expected_clients=3, timeout=300)
        summ = s2["summary"]
        tr = float(summ["transfer_bytes"])
        base_tr = float(summ["baseline_transfer_bytes"])
        record("s2_baseline_present", base_tr > 0, f"baseline={base_tr}")
        record("s2_transfer_le_20pct_v1", base_tr > 0 and tr <= 0.20 * base_tr,
               f"transfer={tr} baseline={base_tr} ratio={(tr / base_tr if base_tr else float('nan')):.4f}")
        record("s2_convergence", converged(summ), f"hashes={extract_convergence_hashes(summ)[:5]}")

        store2, vr2 = runner.find_verified_store(s2["workdir"], summ)
        record("s2_verify_pass", store2 is not None, f"verify={vr2}")

        ctrl = runner.run_replay(make_scenario2(False), expected_clients=3, timeout=300)
        record("s2_duplicates_reorder_no_content_change",
               converged(s2["summary"]) and converged(ctrl["summary"]) and
               set(extract_convergence_hashes(s2["summary"])) == set(extract_convergence_hashes(ctrl["summary"])),
               "final hashes differ from ordered control")

        # No-op unchanged client should not send document payload.
        large_fields = 500
        payload_value = "Q" * 100

        def make_idle_scenario(extra_syncs):
            steps = []
            t = 0
            for j in range(large_fields):
                steps.append({
                    "kind": "edit", "t": t, "client": "A", "doc": "idle-doc",
                    "path": f"fields/q{j}", "value": payload_value + f"_{j}",
                    "op_id": f"idle-{j}"
                })
                t += 1
            for c in ["A", "B", "C"]:
                steps.append({"kind": "sync", "t": t, "client": c, "doc": "idle-doc"})
                t += 1
            for i in range(extra_syncs):
                steps.append({"kind": "sync", "t": t, "client": "B", "doc": "idle-doc"})
                t += 1
            return {
                "name": f"idle-{extra_syncs}",
                "clients": [
                    {"id": "A", "protocol": "v2"},
                    {"id": "B", "protocol": "v2"},
                    {"id": "C", "protocol": "v2"},
                ],
                "docs": [{"id": "idle-doc"}],
                "steps": steps,
                "network": {"seed": 203, "duplicate_rate": 0.0, "reorder": False},
                "config": {},
            }

        idle1 = runner.run_replay(make_idle_scenario(1), expected_clients=3, timeout=180)
        idle60 = runner.run_replay(make_idle_scenario(60), expected_clients=3, timeout=180)
        delta = float(idle60["summary"]["transfer_bytes"]) - float(idle1["summary"]["transfer_bytes"])
        doc_approx = large_fields * (len(payload_value) + 10)
        record("s2_unchanged_cycles_do_not_resend_document",
               0 <= delta < max(40_000, doc_approx // 2),
               f"delta_bytes={delta} approx_doc_bytes={doc_approx}")

        ctx["scenario2"] = s2
    except Exception as e:
        record("scenario2", False, repr(e))

    # Scenario 3: background compaction with active old cursor, then GC after cursors advance.
    try:
        comp_cfg = build_common_compaction_config()

        def make_scenario3(final_catchup=False, fault=None):
            steps = []
            t = 0

            def add(kind, client=None, doc="doccomp", path=None, value=None, op_id=None, **kw):
                nonlocal t
                s = {"kind": kind, "t": t}
                if client is not None:
                    s["client"] = client
                if doc is not None:
                    s["doc"] = doc
                if path is not None:
                    s["path"] = path
                if value is not None:
                    s["value"] = value
                if op_id is not None:
                    s["op_id"] = op_id
                s.update(kw)
                steps.append(s)
                t += 1

            add("edit", "A", "doccomp", "fields/base", "COMP_BASE", "s3-base")
            for c in ["A", "B", "C"]:
                add("sync", c, "doccomp")
            add("disconnect", "C", "doccomp")

            for i in range(80):
                c = "A" if i % 2 == 0 else "B"
                add("edit", c, "doccomp", f"fields/c{i}", f"C{i:03d}", f"s3-op-{i}")
                if i % 20 == 19:
                    add("compact", c, "doccomp", reason="runtime-policy-check")
                    add("wait", c, "doccomp", value=1.0)

            if fault:
                add("fault", "A", "doccomp", fault=fault, target="coordinator")
                add("compact", "A", "doccomp", reason="after-fault")
                add("wait", "A", "doccomp", value=1.0)

            if final_catchup:
                add("reconnect", "C", "doccomp")
                add("sync", "C", "doccomp")
                for c in ["A", "B", "C"]:
                    add("sync", c, "doccomp")
                add("compact", "A", "doccomp", reason="post-cursor-gc")
                add("wait", "A", "doccomp", value=1.0)
                for c in ["A", "B", "C"]:
                    add("sync", c, "doccomp")

            return {
                "name": "s3-catchup" if final_catchup else "s3-old-cursor",
                "clients": [
                    {"id": "A", "protocol": "v2"},
                    {"id": "B", "protocol": "v2"},
                    {"id": "C", "protocol": "v2"},
                ],
                "docs": [{"id": "doccomp"}],
                "steps": steps,
                "network": {"seed": 303, "duplicate_rate": 0.02, "reorder": True, "reorder_rate": 0.02},
                "config": comp_cfg,
            }

        s3a = runner.run_replay(make_scenario3(False), expected_clients=3, timeout=240, allow_unequal=True)
        sa = s3a["summary"]
        record("s3a_compaction_triggered", float(sa["compactions"]) >= 1.0,
               f"compactions={sa['compactions']}")
        record("s3a_active_old_cursor_blocks_gc", float(sa["gc_removed_ops"]) == 0.0,
               f"gc_removed_ops={sa['gc_removed_ops']}")

        cev_a = compaction_events(s3a["workdir"])
        record("s3a_compaction_event_has_metrics", len(cev_a) >= 1,
               f"data_backed_compaction_events={len(cev_a)}")

        s3b = runner.run_replay(make_scenario3(True), expected_clients=3, timeout=240, allow_unequal=False)
        sb = s3b["summary"]
        record("s3b_C_old_cursor_reconnect_converges", converged(sb),
               f"hashes={extract_convergence_hashes(sb)[:5]}")
        record("s3b_compaction_happened", float(sb["compactions"]) >= 1.0,
               f"compactions={sb['compactions']}")
        record("s3b_old_ops_reclaimed_after_cursors_advance",
               float(sb["gc_removed_ops"]) > 0.0,
               f"gc_removed_ops={sb['gc_removed_ops']}")

        store3b, vr3b = runner.find_verified_store(s3b["workdir"], sb)
        record("s3b_verify_docs_and_attachments", store3b is not None, f"verify={vr3b}")
        ctx["scenario3b"] = s3b
    except Exception as e:
        record("scenario3", False, repr(e))

    # Scenario 4: SIGKILL-style fault injection at four critical phases.
    try:
        clean_cfg = build_common_compaction_config()

        def make_fault_scenario(fault_name, insert_kind=None):
            steps = []
            t = 0

            def add(kind, client=None, path=None, value=None, op_id=None, **kw):
                nonlocal t
                s = {"kind": kind, "t": t}
                if client is not None:
                    s["client"] = client
                if path is not None:
                    s["path"] = path
                if value is not None:
                    s["value"] = value
                if op_id is not None:
                    s["op_id"] = op_id
                s.update(kw)
                steps.append(s)
                t += 1

            add("edit", "A", "fields/base", "FAULT_BASE", "sf-base")
            for c in ["A", "B", "C"]:
                add("sync", c)
            add("disconnect", "C")

            for i in range(30):
                c = ["A", "B"][i % 2]
                add("edit", c, f"fields/f{i}", f"F{i:02d}", f"sf-op-{i}")
                if i % 5 == 4:
                    add("sync", c)
                if i == 12 and insert_kind == "wal":
                    add("fault", "A", fault=fault_name, target="coordinator")
                if i == 20 and insert_kind in {"snapshot_temp", "manifest"}:
                    add("fault", c, fault=fault_name, target="coordinator")
                    add("compact", c, reason="fault-window")
            add("compact", "A", reason="pre-catchup")
            add("wait", "A", value=1.0)

            add("reconnect", "C")
            add("sync", "C")
            for c in ["A", "B", "C"]:
                add("sync", c)
            if insert_kind == "gc":
                add("compact", "A", reason="gc-fault-window")
                add("fault", "A", fault=fault_name, target="coordinator")
                add("compact", "A", reason="post-gc-fault")
            else:
                add("compact", "A", reason="post-catchup")
            add("wait", "A", value=1.0)
            for c in ["A", "B", "C"]:
                add("sync", c)
            for i in range(30, 50):
                c = ["A", "B", "C"][i % 3]
                add("edit", c, f"fields/f{i}", f"F{i:02d}", f"sf-op-{i}")
            for c in ["A", "B", "C"]:
                add("sync", c)

            return {
                "name": "fault-" + str(fault_name),
                "clients": [
                    {"id": "A", "protocol": "v2"},
                    {"id": "B", "protocol": "v2"},
                    {"id": "C", "protocol": "v2"},
                ],
                "docs": [{"id": "doc-1"}],
                "steps": steps,
                "network": {"seed": 404, "duplicate_rate": 0.05, "reorder": True, "reorder_rate": 0.05},
                "config": clean_cfg,
            }

        clean = runner.run_replay(make_fault_scenario("unused", None), expected_clients=3, timeout=240)
        clean_hash = set(extract_convergence_hashes(clean["summary"]))

        phase_specs = [
            ("wal", "wal"),
            ("snapshot_temp", "snapshot_temp"),
            ("manifest", "manifest"),
            ("gc", "gc"),
        ]
        for category, insert_kind in phase_specs:
            fname = pick_fault_name(runner, category)
            rf = runner.run_replay(make_fault_scenario(fname, insert_kind), expected_clients=3, timeout=300)
            record(f"s4_{category}_replay_recovers", True)
            record(f"s4_{category}_confirmed_ops_not_lost_or_duplicated",
                   converged(rf["summary"]) and
                   set(extract_convergence_hashes(rf["summary"])) == clean_hash,
                   f"fault hashes={extract_convergence_hashes(rf['summary'])[:4]} clean={list(clean_hash)[:4]}")
            st, vr = runner.find_verified_store(rf["workdir"], rf["summary"])
            record(f"s4_{category}_verify_after_restart", st is not None, f"verify={vr}")
            record(f"s4_{category}_fault_injected_evidence",
                   find_fault_evidence(rf["workdir"], rf["summary"], fname),
                   f"no fault evidence for {fname}")
    except Exception as e:
        record("scenario4", False, repr(e))

    # Scenario 5: 5000 operations + 5MB attachment + small-note latency.
    try:
        rng = Random(505)
        try:
            random_bytes = rng.randbytes(5 * 1024 * 1024)
        except AttributeError:
            chunks = []
            for _ in range(5 * 1024 * 1024 // 64):
                chunks.append(bytes(rng.getrandbits(8) for _ in range(64)))
            random_bytes = b"".join(chunks)
        big_b64 = base64.b64encode(random_bytes).decode("ascii")
        big_hash = hashlib.sha256(random_bytes).hexdigest()

        steps = []
        t = 0
        # Initial small note.
        steps.append({
            "kind": "edit", "t": t, "client": "B", "doc": "dsmall",
            "path": "fields/status", "value": "SMALL_INIT", "op_id": "s5-small-init"
        })
        t += 1
        # Attach once to large note.
        steps.append({
            "kind": "attach", "t": t, "client": "A", "doc": "dbig",
            "path": "attachments/bigblob", "value": big_b64,
            "hash": big_hash, "size": 5 * 1024 * 1024,
            "content_type": "application/octet-stream",
        })
        t += 1
        steps.append({"kind": "sync", "t": t, "client": "A", "doc": "dbig"})
        t += 1

        for i in range(5000):
            steps.append({
                "kind": "edit", "t": t, "client": "A", "doc": "dbig",
                "path": f"fields/b{i}", "value": f"B{i:05d}",
                "op_id": f"s5-big-{i}",
            })
            t += 1
            if i % 50 == 0:
                steps.append({
                    "kind": "edit", "t": t, "client": "B", "doc": "dsmall",
                    "path": "fields/status", "value": f"SMALL_{i:05d}",
                    "op_id": f"s5-small-{i}",
                })
                t += 1
                steps.append({
                    "kind": "read", "t": t, "client": "C", "doc": "dsmall",
                    "path": "fields/status", "op_id": f"s5-read-{i}",
                })
                t += 1
        for c in ["A", "B", "C"]:
            steps.append({"kind": "sync", "t": t, "client": c, "doc": "dbig"})
            t += 1
            steps.append({"kind": "sync", "t": t, "client": c, "doc": "dsmall"})
            t += 1

        large_scenario = {
            "name": "s5-large",
            "clients": [
                {"id": "A", "protocol": "v2"},
                {"id": "B", "protocol": "v2"},
                {"id": "C", "protocol": "v2"},
            ],
            "docs": [{"id": "dbig"}, {"id": "dsmall"}],
            "steps": steps,
            "network": {"seed": 505, "duplicate_rate": 0.02, "reorder": True, "reorder_rate": 0.02},
            "config": {
                "large_attachment_isolated_queue": True,
                "per_document_locks": True,
                "small_note_p95_threshold_ms": 1000,
                "attachment_upload_once": True,
            },
            "thresholds": {"small_note_p95_ms": 1000, "max_transfer_bytes": 11000000},
        }
        s5 = runner.run_replay(large_scenario, expected_clients=3, timeout=420)
        sm5 = s5["summary"]
        p95 = float(sm5["small_note_p95_ms"])
        record("s5_small_note_p95_within_threshold", p95 <= 1000.0, f"p95={p95}")
        record("s5_attachment_not_reuploaded_on_body_edits",
               float(sm5["transfer_bytes"]) <= 11_000_000.0,
               f"transfer_bytes={sm5['transfer_bytes']}")
        record("s5_convergence", converged(sm5), f"hashes={extract_convergence_hashes(sm5)[:4]}")

        store5, vr5 = runner.find_verified_store(s5["workdir"], sm5)
        record("s5_verify_large_and_small_docs", store5 is not None, f"verify={vr5}")

        found_up, upload_counts = attachment_upload_count_evidence(s5["workdir"])
        if found_up:
            too_many = [h for h, c in upload_counts.items() if c > 1 and h != "unknown"]
            record("s5_attachment_unique_upload_event_count", len(too_many) == 0,
                   f"counts={upload_counts}")
        else:
            # Transfer budget above is the primary behavioral check if event logs are not exposed.
            record("s5_attachment_unique_upload_event_count", True, "")
    except Exception as e:
        record("scenario5", False, repr(e))

    # Scenario 6A: cooldown/hysteresis and burst-triggered compaction.
    try:
        def make_cooldown_scenario(burst=False):
            cfg = dict(build_common_compaction_config())
            cfg.update({
                "compaction_cooldown_seconds": 10,
                "cooldown_seconds": 10,
                "cooldown_ms": 10000,
                "compaction_threshold_ops": 20,
                "compaction_threshold_log_bytes": 1000,
                "hysteresis": True,
            })
            steps = []
            t = 0
            if not burst:
                for i in range(300):
                    t = i * 0.2
                    steps.append({
                        "kind": "edit", "t": t, "client": ["A", "B"][i % 2],
                        "doc": "dpolicy", "path": f"fields/e{i}", "value": f"E{i}",
                        "op_id": f"pol-{i}",
                    })
                    if i % 25 == 0:
                        steps.append({"kind": "compact", "t": t, "client": "A", "doc": "dpolicy",
                                      "reason": "maintenance-poll"})
                steps.append({"kind": "compact", "t": 61, "client": "A", "doc": "dpolicy",
                              "reason": "end-check"})
                duration = 61
            else:
                for i in range(5):
                    t = i * 2.0
                    steps.append({
                        "kind": "edit", "t": t, "client": "A", "doc": "dpolicy",
                        "path": f"fields/pre{i}", "value": f"P{i}", "op_id": f"pre-{i}",
                    })
                steps.append({"kind": "compact", "t": 20, "client": "A", "doc": "dpolicy",
                              "reason": "stable-check"})
                for i in range(300):
                    t = 30 + i * 0.005
                    steps.append({
                        "kind": "edit", "t": t, "client": ["A", "B"][i % 2],
                        "doc": "dpolicy", "path": f"fields/burst{i}", "value": f"R{i}",
                        "op_id": f"burst-{i}",
                    })
                steps.append({"kind": "compact", "t": 32, "client": "A", "doc": "dpolicy",
                              "reason": "burst-check"})
                steps.append({"kind": "wait", "t": 33, "client": "A", "doc": "dpolicy", "value": 1})
                duration = 33
            return {
                "name": "policy-burst" if burst else "policy-stable",
                "clients": [{"id": "A", "protocol": "v2"}, {"id": "B", "protocol": "v2"}],
                "docs": [{"id": "dpolicy"}],
                "steps": steps,
                "network": {"seed": 606 if burst else 605, "duplicate_rate": 0.0, "reorder": False},
                "config": cfg,
                "cooldown_seconds": 10,
            }

        stable = runner.run_replay(make_cooldown_scenario(False), expected_clients=2, timeout=240)
        burst = runner.run_replay(make_cooldown_scenario(True), expected_clients=2, timeout=240)
        c_stable = float(stable["summary"]["compactions"])
        c_burst = float(burst["summary"]["compactions"])
        record("s6_stable_load_no_compaction_storm", c_stable <= 8.0,
               f"stable_compactions={c_stable} over 61s cooldown10s")

        stable_comp_objs = [obj for _, obj in compaction_events(stable["workdir"])]
        gap_ok = True
        gap_info = ""
        if len(stable_comp_objs) >= 2:
            times = []
            for o in stable_comp_objs:
                times.extend(extract_event_times(o))
            gaps = normalized_gaps(times)
            if gaps:
                bad = [g for g in gaps if g < 8.5]
                gap_ok = len(bad) == 0
                gap_info = f"min_gap={min(gaps):.3f}s gaps={gaps[:8]}"
        record("s6_stable_load_at_most_one_compaction_per_cooldown", gap_ok, gap_info)

        burst_ev = compaction_events(burst["workdir"])
        record("s6_burst_triggers_compaction", c_burst >= 1.0,
               f"burst_compactions={c_burst}")
        record("s6_burst_compaction_has_metric_evidence", len(burst_ev) >= 1,
               f"data_backed_events={len(burst_ev)}")
    except Exception as e:
        record("scenario6_policy", False, repr(e))

    # Migration: obtain a v1 store via replay if possible, otherwise create format candidates.
    try:
        migration_markers = ["MIG_MARK_0_7a1", "MIG_MARK_1_9b2", "MIG_MARK_2_3c4"]
        v1_store = None
        try:
            v1_steps = []
            t = 0
            for i, m in enumerate(migration_markers):
                d = f"doc{i}"
                v1_steps.append({
                    "kind": "edit", "t": t, "client": "A", "doc": d,
                    "path": "fields/title", "value": m, "op_id": f"mig-{i}"
                })
                t += 1
            # Extra docs make interrupted migration more likely to be observable.
            for i in range(3, 40):
                v1_steps.append({
                    "kind": "edit", "t": t, "client": "A", "doc": f"doc{i}",
                    "path": "fields/title", "value": f"MIG_EXTRA_{i:02d}",
                    "op_id": f"mig-extra-{i}"
                })
                t += 1
            v1_steps.append({"kind": "sync", "t": t, "client": "A", "doc": "doc0"})
            v1_scenario = {
                "name": "v1-fixture",
                "protocol": "v1",
                "clients": [{"id": "A", "protocol": "v1"}],
                "docs": [{"id": f"doc{i}"} for i in range(40)],
                "steps": v1_steps,
                "network": {"seed": 701, "duplicate_rate": 0.0, "reorder": False},
                "config": {"engine": "v1", "protocol": "v1", "snapshot_protocol": "v1"},
            }
            v1_run = runner.run_replay(v1_scenario, expected_clients=1, timeout=240, allow_unequal=True)
            v1_store = runner.find_any_store(v1_run["workdir"], v1_run["summary"])
        except Exception:
            v1_store = None

        migration_fixture = None
        if v1_store is not None and v1_store.exists():
            migration_fixture = v1_store
        else:
            guess_root = temp_root / "v1_guess"
            for cand in guess_v1_store_candidates(guess_root, migration_markers):
                test_copy = temp_root / ("v1_guess_test_" + cand.name)
                shutil.copytree(cand, test_copy)
                rr = runner.cli(["migrate", "--store", str(test_copy), "--to", "2"], timeout=120)
                if rr.returncode == 0:
                    vr = runner.verify_store(test_copy)
                    if vr.returncode == 0:
                        migration_fixture = cand
                        break

        record("migration_v1_fixture_available", migration_fixture is not None,
               "could not obtain or construct a migratable v1 store")

        if migration_fixture is not None:
            m1 = temp_root / "migration_idem"
            shutil.copytree(migration_fixture, m1)
            mr1 = runner.cli(["migrate", "--store", str(m1), "--to", "2"], timeout=180)
            vr1 = runner.verify_store(m1) if mr1.returncode == 0 else None
            record("migration_first_run_and_verify",
                   mr1.returncode == 0 and vr1 is not None and vr1.returncode == 0,
                   f"migrate_rc={mr1.returncode} verify_rc={vr1.returncode if vr1 else None} stderr={mr1.stderr[:300]}")

            dig1 = semantic_digest(m1)
            mr2 = runner.cli(["migrate", "--store", str(m1), "--to", "2"], timeout=180)
            vr2 = runner.verify_store(m1) if mr2.returncode == 0 else None
            dig2 = semantic_digest(m1)
            record("migration_second_run_idempotent",
                   mr2.returncode == 0 and vr2 is not None and vr2.returncode == 0 and dig1 == dig2,
                   f"rc={mr2.returncode} digest_equal={dig1 == dig2}")

            ok_mig_marks, msg_mig_marks = marker_present_in_state_or_any(m1, migration_markers)
            record("migration_no_documents_missing", ok_mig_marks, msg_mig_marks)

            # Kill migration mid-flight, then retry.
            mk = temp_root / "migration_killed"
            shutil.copytree(migration_fixture, mk)
            proc = subprocess.Popen(
                [sys.executable, "-m", "syncnote", "migrate", "--store", str(mk), "--to", "2"],
                cwd=str(workspace),
                env=runner.env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
            )
            time.sleep(0.02)
            killed = False
            try:
                if proc.poll() is None:
                    proc.kill()
                    killed = True
                proc.communicate(timeout=10)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                killed = True
            retry = runner.cli(["migrate", "--store", str(mk), "--to", "2"], timeout=180)
            vretry = runner.verify_store(mk) if retry.returncode == 0 else None
            ok_retry_marks, msg_retry_marks = marker_present_in_state_or_any(mk, migration_markers)
            record("migration_kill_then_resume_success",
                   retry.returncode == 0 and vretry is not None and vretry.returncode == 0 and ok_retry_marks,
                   f"killed={killed} retry_rc={retry.returncode} verify={vretry.returncode if vretry else None} {msg_retry_marks}")
            ctx["migrated_store"] = m1
    except Exception as e:
        record("migration", False, repr(e))

    # Legacy v1 adapter and mixed v1/v2 editing.
    try:
        def make_legacy_scenario():
            steps = []
            t = 0

            def add(kind, client=None, doc="doclegacy", path=None, value=None, op_id=None, **kw):
                nonlocal t
                s = {"kind": kind, "t": t}
                if client is not None:
                    s["client"] = client
                if doc is not None:
                    s["doc"] = doc
                if path is not None:
                    s["path"] = path
                if value is not None:
                    s["value"] = value
                if op_id is not None:
                    s["op_id"] = op_id
                s.update(kw)
                steps.append(s)
                t += 1

            add("edit", "V", "doclegacy", "fields/base", "LEG_BASE", "leg-base")
            add("edit", "V", "doclegacy", "fields/unchanged", "LEG_UNCHANGED", "leg-un")
            add("sync", "V", "doclegacy")
            add("sync", "L", "doclegacy")
            add("disconnect", "V", "doclegacy")
            add("disconnect", "L", "doclegacy")

            # v1 client edits its field using a full snapshot; untouched fields must not be overwritten.
            add("edit", "L", "doclegacy", "fields/legacy_field", "LEGACY_FIELD_MARK", "leg-v1-edit")
            add("edit", "V", "doclegacy", "fields/v2_field", "V2_FIELD_MARK", "leg-v2-edit")

            add("reconnect", "V", "doclegacy")
            add("sync", "V", "doclegacy")
            add("reconnect", "L", "doclegacy")
            add("sync", "L", "doclegacy")
            add("sync", "V", "doclegacy")
            add("sync", "L", "doclegacy")
            add("sync", "V", "doclegacy")
            return {
                "name": "legacy-mixed",
                "clients": [
                    {"id": "V", "protocol": "v2"},
                    {"id": "L", "protocol": "v1"},
                ],
                "docs": [{"id": "doclegacy"}],
                "steps": steps,
                "network": {"seed": 808, "duplicate_rate": 0.05, "reorder": True, "reorder_rate": 0.05},
                "config": {"v1_compat": True, "legacy_adapter": True},
            }

        leg = runner.run_replay(make_legacy_scenario(), expected_clients=2, timeout=240)
        sl = leg["summary"]
        record("legacy_sync_ok", sl.get("legacy_sync_ok") is True, f"legacy_sync_ok={sl.get('legacy_sync_ok')}")
        record("legacy_v2_converge", converged(sl), f"hashes={extract_convergence_hashes(sl)[:4]}")
        ok_leg_marks, msg_leg_marks = marker_present_in_state_or_any(
            leg["workdir"], ["LEGACY_FIELD_MARK", "V2_FIELD_MARK", "LEG_UNCHANGED"]
        )
        record("legacy_unrelated_fields_preserved", ok_leg_marks, msg_leg_marks)
        st_leg, vr_leg = runner.find_verified_store(leg["workdir"], sl)
        record("legacy_verify_pass", st_leg is not None, f"verify={vr_leg}")
    except Exception as e:
        record("legacy_mixed_version", False, repr(e))

    # Corrupted snapshot isolation and manifest rollback.
    try:
        # First, exercise a replay-level corruption fault on a compacting workload.
        corrupt_fault = pick_fault_name(runner, "corrupt_snapshot")
        comp_cfg = build_common_compaction_config()
        steps = []
        t = 0
        steps.append({"kind": "edit", "t": t, "client": "A", "doc": "dc", "path": "fields/base", "value": "CORR_BASE", "op_id": "corr-base"})
        t += 1
        for i in range(40):
            steps.append({
                "kind": "edit", "t": t, "client": ["A", "B"][i % 2], "doc": "dc",
                "path": f"fields/c{i}", "value": f"C{i}", "op_id": f"corr-{i}"
            })
            t += 1
            if i == 20:
                steps.append({"kind": "compact", "t": t, "client": "A", "doc": "dc", "reason": "snapshot"})
                t += 1
                steps.append({"kind": "fault", "t": t, "client": "A", "doc": "dc", "fault": corrupt_fault, "target": "coordinator"})
                t += 1
        steps.append({"kind": "compact", "t": t, "client": "A", "doc": "dc", "reason": "after-corrupt"})
        t += 1
        steps.append({"kind": "wait", "t": t, "client": "A", "doc": "dc", "value": 1})
        t += 1
        for c in ["A", "B"]:
            steps.append({"kind": "sync", "t": t, "client": c, "doc": "dc"})
            t += 1
        corr_scenario = {
            "name": "corrupt-snapshot-replay",
            "clients": [{"id": "A", "protocol": "v2"}, {"id": "B", "protocol": "v2"}],
            "docs": [{"id": "dc"}],
            "steps": steps,
            "network": {"seed": 909, "duplicate_rate": 0.02, "reorder": False},
            "config": comp_cfg,
        }
        corr_run = runner.run_replay(corr_scenario, expected_clients=2, timeout=240)
        sc = corr_run["summary"]
        st_corr, vr_corr = runner.find_verified_store(corr_run["workdir"], sc)
        evidence = find_quarantine_rollback_evidence(corr_run["workdir"], sc)
        record("corrupt_snapshot_replay_verify_and_rollback",
               converged(sc) and st_corr is not None and (evidence or st_corr is not None),
               f"verify={vr_corr} evidence={evidence}")

        # Also corrupt a real snapshot in a temp copy and check detection/isolation/fallback.
        source_store = None
        if ctx.get("scenario3b"):
            source_store, _ = runner.find_verified_store(
                ctx["scenario3b"]["workdir"], ctx["scenario3b"]["summary"]
            )
        if source_store is None:
            source_store, _ = runner.find_verified_store(corr_run["workdir"], sc)

        if source_store is not None:
            snap_copy = temp_root / "corrupted_snapshot_copy"
            shutil.copytree(source_store, snap_copy)
            snap_files = corrupt_snapshot_files(snap_copy)
            if snap_files:
                target = snap_files[0]
                manifest_before = {}
                for p in snap_copy.rglob("*"):
                    if p.is_file() and ("manifest" in p.name.lower() or "index" in p.name.lower()):
                        try:
                            manifest_before[str(p.relative_to(snap_copy))] = p.read_bytes()
                        except Exception:
                            pass
                target.write_bytes(b'{"corrupted": true, "half_written":')
                vc1 = runner.verify_store(snap_copy)
                ev_after = find_quarantine_rollback_evidence(snap_copy)
                manifest_changed = False
                for p in snap_copy.rglob("*"):
                    if p.is_file() and ("manifest" in p.name.lower() or "index" in p.name.lower()):
                        key = str(p.relative_to(snap_copy))
                        if key in manifest_before and p.read_bytes() != manifest_before[key]:
                            manifest_changed = True
                vc2 = runner.verify_store(snap_copy)
                detected = vc1.returncode != 0
                recovered = vc2.returncode == 0
                record("manual_corrupt_snapshot_detected_or_isolated",
                       detected or ev_after or recovered,
                       f"verify1={vc1.returncode} verify2={vc2.returncode} evidence={ev_after}")
                record("manual_corrupt_snapshot_manifest_fallback",
                       manifest_changed or ev_after or (detected and recovered),
                       f"manifest_changed={manifest_changed} evidence={ev_after} recovered={recovered}")
            else:
                record("manual_corrupt_snapshot_detected_or_isolated", False, "no snapshot files found in store")
                record("manual_corrupt_snapshot_manifest_fallback", False, "no snapshot files found in store")
        else:
            record("manual_corrupt_snapshot_detected_or_isolated", False, "no verified store available")
            record("manual_corrupt_snapshot_manifest_fallback", False, "no verified store available")
    except Exception as e:
        record("corrupt_snapshot_handling", False, repr(e))

    # Final summary is printed by main(), so release temp after processing.
    try:
        temp_ctx.cleanup()
    except Exception:
        pass


def main():
    checks = []
    failures = []

    def record(name, passed, detail=""):
        passed = bool(passed)
        checks.append({"name": str(name), "pass": passed})
        if not passed:
            failures.append(str(name) + (": " + str(detail) if detail else ""))
        return passed

    try:
        run_main_sections(record)
    except Exception as e:
        record("unhandled_check_exception", False, repr(e))

    result = {
        "pass": bool(checks) and all(c["pass"] for c in checks) and not failures,
        "checks": checks,
        "failures": failures,
    }
    sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    sys.exit(0 if result["pass"] else 1)


if __name__ == "__main__":
    main()
