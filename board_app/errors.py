"""Typed API errors shared by the store and HTTP layers."""


class ApiError(Exception):
    """An error that maps cleanly onto an HTTP JSON response."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def to_dict(self) -> dict:
        return {"error": {"code": self.code, "message": self.message}}


def bad_request(message: str) -> ApiError:
    return ApiError(400, "validation_error", message)


def unauthorized(message: str = "A valid X-User-Id header is required.") -> ApiError:
    return ApiError(401, "unauthorized", message)


def forbidden(message: str = "You do not have access to this board.") -> ApiError:
    return ApiError(403, "forbidden", message)


def not_found(what: str) -> ApiError:
    return ApiError(404, "not_found", f"{what} was not found.")


def conflict(message: str) -> ApiError:
    return ApiError(409, "conflict", message)
