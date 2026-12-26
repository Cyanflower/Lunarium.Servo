"""Controller registry with built-in factories and entry-point plugin discovery."""

from __future__ import annotations

from collections.abc import Callable
from importlib.metadata import entry_points

from servo.core.config import ConfigError, ControllerConfig
from servo.interfaces import ServiceController

ControllerFactory = Callable[[ControllerConfig], ServiceController]

ENTRY_POINT_GROUP = "servo.controllers"


class ControllerRegistry:
    """Maps controller type names to factories, supporting external plugin packages."""

    def __init__(self, *, load_entry_points: bool = True) -> None:
        self._factories: dict[str, ControllerFactory] = {}
        self._register_builtins()
        if load_entry_points:
            self._discover_entry_points()

    def _register_builtins(self) -> None:
        from servo.controllers.container import (
            create_container_controller,
            create_docker_controller,
            create_podman_controller,
        )
        from servo.controllers.mock import create_mock_controller
        from servo.controllers.pm2 import create_pm2_controller
        from servo.controllers.systemd import create_systemd_controller

        self.register("systemd", create_systemd_controller)
        self.register("pm2", create_pm2_controller)
        self.register("docker", create_docker_controller)
        self.register("podman", create_podman_controller)
        self.register("container", create_container_controller)
        self.register("mock", create_mock_controller)

    def _discover_entry_points(self) -> None:
        try:
            eps = entry_points(group=ENTRY_POINT_GROUP)
        except Exception:
            return
        for ep in eps:
            if ep.name in self._factories:
                continue
            try:
                factory = ep.load()
                if callable(factory):
                    self._factories[ep.name] = factory
            except Exception:
                continue

    def register(self, type_name: str, factory: ControllerFactory) -> None:
        self._factories[type_name] = factory

    @property
    def types(self) -> list[str]:
        return sorted(self._factories.keys())

    def create(self, cfg: ControllerConfig) -> ServiceController:
        factory = self._factories.get(cfg.type)
        if factory is None:
            known = ", ".join(self.types) or "(none)"
            raise ConfigError(
                f"未知的控制器类型 {cfg.type!r} (controller id={cfg.id!r})；可用类型: {known}"
            )
        return factory(cfg)

    def create_all(self, configs: list[ControllerConfig]) -> list[ServiceController]:
        return [self.create(cfg) for cfg in configs if cfg.enabled]
