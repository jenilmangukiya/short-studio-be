"""Audio library exceptions."""

from typing import Any


class AudioLibraryError(Exception):
    """Base exception for all audio library operations."""
    pass


class AssetNotFoundError(AudioLibraryError):
    """Raised when a requested audio asset ID is not found in the catalog."""
    pass


class DuplicateAssetIdError(AudioLibraryError):
    """Raised when attempting to register an asset with an already existing asset ID."""
    pass


class DuplicateContentError(AudioLibraryError):
    """Raised when attempting to register an asset whose checksum matches an existing asset."""
    def __init__(self, message: str, existing_asset_id: str | None = None):
        super().__init__(message)
        self.existing_asset_id = existing_asset_id


class DuplicateProviderAssetError(AudioLibraryError):
    """Raised when attempting to register an asset whose provider and provider asset ID match an existing asset."""
    def __init__(self, message: str, existing_asset_id: str | None = None):
        super().__init__(message)
        self.existing_asset_id = existing_asset_id


class AudioValidationError(AudioLibraryError):
    """Raised when an audio asset fails validation rules."""
    def __init__(self, message: str, errors: list[str] | None = None):
        super().__init__(message)
        self.errors = errors or []


class UnsafePathError(AudioValidationError):
    """Raised when an audio file path attempts path traversal or escapes the library root."""
    pass


class CorruptedAudioError(AudioValidationError):
    """Raised when an audio file cannot be decoded or is truncated/corrupt."""
    pass


class IneligibleLicenseError(AudioValidationError):
    """Raised when an audio asset has an invalid or incompatible license for commercial production."""
    pass
