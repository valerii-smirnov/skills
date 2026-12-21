import json
from pathlib import Path
from subprocess import CompletedProcess
from threading import Barrier


class FakeOrca:
    def __init__(self):
        self.responses = json.loads((Path(__file__).parent / "fixtures/orca.json").read_text())
        self.calls = []
        self.barrier = Barrier(2, timeout=3)
        self.started_together = False

    def count(self, command):
        return sum(command in args for args in self.calls)

    def __call__(self, args):
        self.calls.append(args)
        verb = args[2] if args[1] in ("orchestration", "agent") else args[1]
        selectors = {
            "task-create": "--task-title", "worker-start": "--agent",
            "models": "--agent", "worker-show": "--dispatch",
            "request-show": "--request", "worker-stop": "--dispatch",
            "run-show": "--id", "task-list": "--run", "worker-list": "--run",
            "inbox": "--run",
        }
        key = verb
        if verb in selectors:
            key += ":" + args[args.index(selectors[verb]) + 1]
        if "--cursor" in args:
            key += ":" + args[args.index("--cursor") + 1]
        if verb == "worker-start" and self.barrier:
            self.barrier.wait()
            self.started_together = True
        response = self.responses[key]
        if isinstance(response, CompletedProcess):
            return response
        if not isinstance(response, str):
            response = json.dumps({"ok": True, "result": response})
        return CompletedProcess(args, 0, response, "")
