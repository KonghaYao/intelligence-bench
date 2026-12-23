class ProtoEvolveError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class PlanValidationError(Exception):
    pass


class RolloutError(Exception):
    pass
