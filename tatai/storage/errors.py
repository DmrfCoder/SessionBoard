"""Exception hierarchy for the consolidated SQLite board state storage layer."""


class StorageError(RuntimeError):
    """Base error for board state storage failures."""


class UnsafeStoragePathError(StorageError):
    """Raised when a database path, directory, or target file violates safety rules (e.g. symlink)."""

    def __init__(self, message, path=None):
        self.path = str(path) if path is not None else None
        full = f'{message} ({self.path})' if self.path else message
        super().__init__(full)


class UnsupportedSchemaVersionError(StorageError):
    """Raised when board-state.sqlite3 has a schema version newer than this code supports."""

    def __init__(self, db_version, supported_version, path=None):
        self.db_version = int(db_version)
        self.supported_version = int(supported_version)
        self.path = str(path) if path is not None else None
        msg = (
            f'Unsupported board-state.sqlite3 schema version {self.db_version} '
            f'(maximum supported by this build is {self.supported_version}); '
            'refusing to open or overwrite newer data'
        )
        if self.path:
            msg = f'{msg}: {self.path}'
        super().__init__(msg)
