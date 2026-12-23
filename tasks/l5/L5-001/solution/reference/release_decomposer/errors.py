class DecomposerError(Exception):
    def __init__(self, code, message, exit_code=2):
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code


class InvalidBrief(DecomposerError):
    def __init__(self, message):
        super().__init__('INVALID_BRIEF', message, 2)


class UnknownDependency(DecomposerError):
    def __init__(self, message):
        super().__init__('UNKNOWN_DEPENDENCY', message, 2)


class ComponentCycle(DecomposerError):
    def __init__(self, message):
        super().__init__('DEPENDENCY_CYCLE', message, 2)


class ValidationError(DecomposerError):
    def __init__(self, code, message):
        super().__init__(code, message, 1)
