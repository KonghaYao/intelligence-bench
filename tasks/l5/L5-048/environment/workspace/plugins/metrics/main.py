"""Smoke-testable plugin metrics."""


def register(ctx):
    def handler(args):
        return {
            "plugin": ctx["plugin_id"],
            "command": "run_metrics",
            "ok": True,
            "args": args,
            "config": ctx["config"],
        }

    return {"run_metrics": handler}
