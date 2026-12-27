"""Schedule providers: adapters that turn a source API into sunday-service Events."""

from sunday_service.providers.base import ProviderError, ScheduleProvider

__all__ = ["ProviderError", "ScheduleProvider"]
