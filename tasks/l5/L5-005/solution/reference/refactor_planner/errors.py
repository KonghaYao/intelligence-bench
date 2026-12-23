class GraphSpecError(Exception):
    """Raised when the input graph is invalid."""

    def __init__(self, code, message):
        self.code = code
        self.message = message
        super().__init__("{}: {}".format(code, message))

    def __str__(self):
        return "{}: {}".format(self.code, self.message)
