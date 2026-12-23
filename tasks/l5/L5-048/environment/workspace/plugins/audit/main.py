"""Smoke-testable plugin audit."""


def register(ctx):
    def handler(args):
        return {
            "plugin": ctx["plugin_id"],
            "command": "run_audit",
            "ok": True,
            "args": args,
            "config": ctx["config"],
        }

    return {"run_audit": handler}
