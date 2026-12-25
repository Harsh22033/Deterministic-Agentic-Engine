from .schemas import Error


class Rejected(Exception):
    def __init__(self, code, message, *, review=False, fields=()):
        self.error = Error(
            code=code, message=message, human_review=review, fields=fields
        )
        super().__init__(code)
