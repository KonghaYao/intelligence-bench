"""Smoke-testable plugin report."""


def register(ctx):
    def handler(args):
        return {
            "plugin": ctx["plugin_id"],
            "command": "run_report",
            "ok": True,
            "args": args,
            "config": ctx["config"],
        }

    return {"run_report": handler}
