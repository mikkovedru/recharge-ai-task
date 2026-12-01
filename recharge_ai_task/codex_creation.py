"""Create Codex threads in an owned process and release its writer on exit."""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time

from . import __version__
from .codex_ipc import DeliveryUncertain
from .config import AppConfig
from .quota import discover_codex


class CreationServer:
    """A short-lived stdio app-server, never the user's shared daemon.

    Callers must persist the new thread before leaving the context. A clean
    process exit releases its writer before the desktop is asked to open it.
    """

    def __init__(self, home, *, executable=None, timeout=15, shutdown_timeout=10):
        if not home:
            raise ValueError("A Codex profile is required")
        self.home = str(Path(home).expanduser().resolve())
        self.executable = executable
        self.timeout = timeout
        self.shutdown_timeout = shutdown_timeout
        self.process = None
        self.reader = None
        self.messages = queue.Queue()
        self.counter = 0

    def __enter__(self):
        executable = discover_codex(self.executable or AppConfig.load().codex_path)
        self.process = subprocess.Popen([executable, "app-server"],
            env={**os.environ, "CODEX_HOME": self.home}, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            encoding="utf-8", errors="replace", bufsize=1)

        def read():
            try:
                for line in self.process.stdout:
                    self.messages.put(line)
            finally:
                self.messages.put(None)
        self.reader = threading.Thread(target=read, daemon=True)
        self.reader.start()
        try:
            self.call("initialize", {"clientInfo": {"name": "recharge-ai-task", "version": __version__},
                                     "capabilities": {"experimentalApi": True}})
            self._write({"method": "initialized"})
            return self
        except BaseException:
            self._shutdown()
            raise

    def _write(self, message):
        self.process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.process.stdin.flush()

    def call(self, method, params):
        # Creation never needs to start a model turn or approve tool use.
        if method.startswith("turn/") or method == "thread/resume":
            raise ValueError("Creation server cannot start or resume turns")
        self.counter += 1
        request_id = self.counter
        self._write({"id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Codex creation request timed out: {method}")
            try:
                line = self.messages.get(timeout=remaining)
            except queue.Empty as exc:
                raise TimeoutError(f"Codex creation request timed out: {method}") from exc
            if line is None:
                raise RuntimeError("Codex creation server closed unexpectedly")
            try:
                message = json.loads(line)
            except (TypeError, ValueError):
                continue
            if not isinstance(message, dict):
                continue
            if "method" in message and "id" in message:
                # Reject server requests; this connection never grants approvals.
                self._write({"id": message["id"], "error": {"code": -32601,
                    "message": "Client requests are unavailable during chat creation"}})
                continue
            if message.get("id") != request_id:
                continue
            if "error" in message:
                error = message["error"]
                raise RuntimeError(error.get("message", "Codex creation request failed")
                                   if isinstance(error, dict) else "Codex creation request failed")
            if "result" not in message:
                raise ValueError("Invalid Codex creation response")
            return message["result"]

    def get(self, thread_id):
        result = self.call("thread/goal/get", {"threadId": thread_id})
        if not isinstance(result, dict) or "goal" not in result:
            raise ValueError("Codex did not return a goal state")
        goal = result["goal"]
        if goal is not None and (not isinstance(goal, dict) or goal.get("threadId") != thread_id):
            raise ValueError("Codex returned an invalid goal identity")
        return goal

    def _shutdown(self):
        if self.process is None:
            return
        process = self.process
        uncertain = False
        try:
            if process.stdin and not process.stdin.closed:
                try:
                    process.stdin.close()
                except OSError:
                    uncertain = True
            try:
                result = process.wait(timeout=self.shutdown_timeout)
                uncertain |= result != 0
            except subprocess.TimeoutExpired:
                uncertain = True
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
        finally:
            if self.reader:
                self.reader.join(timeout=1)
            if process.stdout:
                process.stdout.close()
            self.process = None
        if uncertain:
            raise DeliveryUncertain("Codex creation server did not shut down cleanly; check the new chat before retrying")

    def __exit__(self, *_):
        self._shutdown()
