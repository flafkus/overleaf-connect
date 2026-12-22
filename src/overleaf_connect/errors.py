class OverleafError(Exception):
    """Base error for Overleaf client failures."""


class AuthenticationError(OverleafError):
    """Session cookie is missing, invalid, or expired."""


class LoginError(OverleafError):
    """Browser sign-in could not be started or finished."""


class PermissionDeniedError(OverleafError):
    """The login works, but Overleaf refused this request."""


class ProjectNotFoundError(OverleafError):
    """No project matches the given id or name."""


class RemoteFileNotFoundError(OverleafError):
    """Path does not exist in the project."""


class WriteConflictError(OverleafError):
    """Remote file changed since the last read."""


class EditError(OverleafError):
    """Exact string replace failed (missing or ambiguous match)."""


class RealtimeError(OverleafError):
    """Socket.IO project join failed."""


class CompileError(OverleafError):
    """Compile request or PDF download failed."""
