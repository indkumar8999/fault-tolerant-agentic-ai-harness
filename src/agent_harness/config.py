"""Loads the YAML file that says which agents, tool server and policies a worker uses."""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

import yaml
from mcp import StdioServerParameters
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .compaction import CompactionSettings, WritesText, find_strategy
from .models import Agent
from .policy import ToolPolicy


class ToolServer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command: str | None = None
    args: list[str] = []
    env: dict[str, str] = {}
    url: str | None = None

    @model_validator(mode="after")
    def _one_transport(self) -> ToolServer:
        if (self.command is None) == (self.url is None):
            raise ValueError("tool_server needs either command or url")
        return self

    def target(self) -> StdioServerParameters | str:
        if self.url:
            return self.url
        # The SDK adds a few basics such as PATH. The worker's secrets are not passed on.
        return StdioServerParameters(command=self.command, args=self.args, env=self.env)


class AgentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factory: str  # "module:callable"
    options: dict[str, Any] = {}  # passed to the factory as keyword arguments
    compaction: CompactionSettings = CompactionSettings()


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool_server: ToolServer
    agents: dict[str, str | AgentConfig] = Field(min_length=1)  # a string is just the factory
    tools: dict[str, ToolPolicy] = {}
    unlisted_tools: ToolPolicy = ToolPolicy(requires_approval=True)
    lease_seconds: float = Field(default=30, gt=0)
    concurrency: int = Field(default=4, ge=1)

    @classmethod
    def load(cls, path: str | Path) -> Config:
        return cls.model_validate(yaml.safe_load(Path(path).read_text()))

    def load_agents(self) -> dict[str, Agent]:
        agents = {}
        for name, agent in self.agents.items():
            if isinstance(agent, str):
                agent = AgentConfig(factory=agent)
            module, _, factory = agent.factory.partition(":")
            agents[name] = getattr(importlib.import_module(module), factory)(**agent.options)
        for name, settings in self.compaction().items():
            find_strategy(settings.strategy)  # so that a mistake stops the worker at start-up
            if settings.strategy == "summarize" and not isinstance(agents[name], WritesText):
                raise ValueError(f"agent {name!r} can't summarize: it has no complete() method")
        return agents

    def compaction(self) -> dict[str, CompactionSettings]:
        return {
            name: agent.compaction
            for name, agent in self.agents.items()
            if isinstance(agent, AgentConfig)
        }
