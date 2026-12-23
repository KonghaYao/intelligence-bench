"""Subprocess plugin host and process manager."""

import json
import os
import queue as pyqueue
import subprocess
import sys
import threading
from typing import Any, Dict, Optional


class PluginError(Exception):
    pass


class PluginTimeout(PluginError):
    pass


class PluginCrashed(PluginError):
    pass


class PluginProtocolError(PluginError):
    pass


class SubprocessPluginHost:
    def __init__(
        self,
        manifest: Dict[str, Any],
        role: str,
        instance: str,
        config: Dict[str, Any],
        timeout: float,
        logger: Any = None,
    ) -> None:
        self.manifest = manifest
        self.role = role
        self.instance = instance
        self.config = config
        self.timeout = float(timeout)
        self.logger = logger
        self.proc = None  # type: Optional[subprocess.Popen]
        self.pid = None  # type: Optional[int]
        self._inbox = pyqueue.Queue()
        self._stderr_lines = []  # type: list
        self._lock = threading.RLock()
        self._closed = False

    @property
    def alive(self) -> bool:
        return self.proc is not None and not self._closed and self.proc.poll() is None

    def _stderr_tail(self) -> str:
        with self._lock:
            return " | ".join(self._stderr_lines[-8:])

    def _read_stdout(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                if not line:
                    break
                try:
                    obj = json.loads(line.decode("utf-8"))
                except Exception as exc:
                    self._inbox.put(("protocol", "invalid JSON frame: %s; raw=%r" % (exc, line[:200])))
                    continue
                self._inbox.put(("msg", obj))
        except Exception as exc:
            self._inbox.put(("protocol", "stdout reader error: %s" % exc))
        finally:
            code = None
            try:
                if proc is not None:
                    code = proc.wait(timeout=0.5)
            except Exception:
                if proc is not None:
                    code = proc.poll()
            self._inbox.put(("eof", code))

    def _read_stderr(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                text = line.decode("utf-8", errors="replace").strip()
                if text:
                    with self._lock:
                        self._stderr_lines.append(text)
                        if len(self._stderr_lines) > 40:
                            del self._stderr_lines[:-40]
        except Exception:
            pass

    def start(self) -> "SubprocessPluginHost":
        entry = self.manifest.get("_entry_path")
        if not entry:
            entry = os.path.join(self.manifest.get("_dir", "."), self.manifest.get("entry", ""))
        if not os.path.isfile(entry):
            raise PluginError("plugin entry not found: %s" % entry)
        cmd = [sys.executable, "-u", entry]
        env = os.environ.copy()
        env["TELEMETRY_STAGE_ROLE"] = self.role
        try:
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                env=env,
            )
        except Exception as exc:
            raise PluginError("cannot start plugin %s: %s" % (self.manifest.get("name"), exc))
        self.pid = self.proc.pid
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()
        response = self.request(
            {
                "type": "init",
                "role": self.role,
                "instance": self.instance,
                "config": self.config,
                "manifest": {
                    "name": self.manifest.get("name"),
                    "kind": self.manifest.get("kind"),
                    "version": self.manifest.get("version"),
                },
            },
            timeout=self.timeout,
        )
        if not isinstance(response, dict) or response.get("type") != "ready":
            self._kill_process()
            raise PluginProtocolError("plugin %s failed init: %r" % (self.manifest.get("name"), response))
        return self

    def _kill_process(self) -> None:
        proc = self.proc
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=0.3)
                except Exception:
                    proc.kill()
                    try:
                        proc.wait(timeout=0.3)
                    except Exception:
                        pass
        except Exception:
            pass

    def request(self, message: Dict[str, Any], timeout: Optional[float] = None) -> Dict[str, Any]:
        wait_timeout = self.timeout if timeout is None else float(timeout)
        with self._lock:
            if self._closed or self.proc is None:
                raise PluginCrashed("plugin %s is closed" % self.manifest.get("name"))
            if self.proc.poll() is not None:
                raise PluginCrashed(
                    "plugin %s exited with code %s: %s"
                    % (self.manifest.get("name"), self.proc.poll(), self._stderr_tail())
                )
            payload = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
            try:
                if self.proc.stdin is None:
                    raise BrokenPipeError("stdin unavailable")
                self.proc.stdin.write(payload)
                self.proc.stdin.flush()
            except Exception as exc:
                self._kill_process()
                raise PluginCrashed("cannot write to plugin %s: %s" % (self.manifest.get("name"), exc))
        try:
            kind, value = self._inbox.get(timeout=wait_timeout)
        except pyqueue.Empty:
            self._kill_process()
            raise PluginTimeout(
                "plugin %s timed out after %.3fs" % (self.manifest.get("name"), wait_timeout)
            )
        if kind == "msg":
            if not isinstance(value, dict):
                self._kill_process()
                raise PluginProtocolError("plugin %s returned non-object frame" % self.manifest.get("name"))
            return value
        if kind == "eof":
            code = self.proc.poll() if self.proc is not None else value
            raise PluginCrashed(
                "plugin %s exited with code %s: %s"
                % (self.manifest.get("name"), code, self._stderr_tail())
            )
        if kind == "protocol":
            self._kill_process()
            raise PluginProtocolError("plugin %s protocol error: %s" % (self.manifest.get("name"), value))
        self._kill_process()
        raise PluginProtocolError("plugin %s unknown reader event" % self.manifest.get("name"))

    def close(self) -> Dict[str, Any]:
        with self._lock:
            if self._closed:
                return {"pid": self.pid, "exit_code": self.proc.poll() if self.proc is not None else None}
            self._closed = True
            proc = self.proc
            if proc is not None and proc.poll() is None:
                try:
                    if proc.stdin is not None:
                        proc.stdin.write(b'{"type":"shutdown"}\n')
                        proc.stdin.flush()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.terminate()
                        proc.wait(timeout=0.5)
                    except Exception:
                        try:
                            proc.kill()
                            proc.wait(timeout=0.5)
                        except Exception:
                            pass
            exit_code = proc.poll() if proc is not None else None
            for stream in (proc.stdin if proc else None, proc.stdout if proc else None, proc.stderr if proc else None):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            return {"pid": self.pid, "exit_code": exit_code}


class PluginProcessManager:
    def __init__(self, logger: Any = None) -> None:
        self.logger = logger
        self.hosts = []  # type: list

    def start_instance(
        self,
        manifest: Dict[str, Any],
        role: str,
        instance: str,
        config: Dict[str, Any],
        timeout: float,
    ) -> SubprocessPluginHost:
        host = SubprocessPluginHost(manifest, role, instance, config, timeout, logger=self.logger)
        try:
            host.start()
        except Exception:
            host.close()
            raise
        self.hosts.append(host)
        if self.logger is not None:
            self.logger.info(
                "plugin_started",
                plugin=manifest.get("name"),
                role=role,
                instance=instance,
                pid=host.pid,
            )
        return host
