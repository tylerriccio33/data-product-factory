"""Exceptions that the CLI turns into clean messages and stable exit codes."""


class FactoryError(Exception):
    """A problem the user or agent must fix before the factory can continue."""


class ConfigError(FactoryError):
    """factory.yaml, a catalog, or the plugin configuration is invalid."""


class PluginError(FactoryError):
    """A plugin failed to load, register, or honor the plugin API."""
