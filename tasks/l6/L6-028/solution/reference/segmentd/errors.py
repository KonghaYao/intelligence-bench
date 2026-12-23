class SegmentDError(Exception):
    def __init__(self, code, message, retryable=False, details=None, exit_code=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = bool(retryable)
        self.details = details or {}
        self.exit_code = exit_code if exit_code is not None else (2 if retryable else 1)

    def to_dict(self):
        return {
            'code': self.code,
            'message': self.message,
            'retryable': self.retryable,
            'details': self.details,
        }
