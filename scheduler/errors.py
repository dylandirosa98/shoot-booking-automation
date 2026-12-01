"""An error a user can act on, with the HTTP status the Studio API answers with.

Subclasses ValueError, so the Django pages that already catch ValueError and show the message keep working.
"""


class SchedulingError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message
