class HandlerError(Exception):
    pass


class UnknownHandlerError(HandlerError):
    pass


class PermanentHandlerError(HandlerError):
    pass


def _validate_key(key):
    if not isinstance(key, str) or not key:
        raise PermanentHandlerError("write handler requires a non-empty string key")
    if key in (".", ".."):
        raise PermanentHandlerError("invalid write key")
    if "/" in key or chr(92) in key or "\x00" in key:
        raise PermanentHandlerError("write key must be a file-name component")
    return key


def plan_write(args):
    if not isinstance(args, dict):
        raise PermanentHandlerError("write handler args must be an object")
    if "key" not in args:
        raise PermanentHandlerError("write handler requires args.key")
    if "value" not in args:
        raise PermanentHandlerError("write handler requires args.value")
    key = _validate_key(args["key"])
    value = args["value"]
    return {
        "kind": "write",
        "target": key + ".json",
        "payload": value,
    }


def resolve_handler(name, args):
    if name == "write":
        return plan_write(args)
    raise UnknownHandlerError("unknown handler: " + str(name))


HANDLERS = {"write": plan_write}
