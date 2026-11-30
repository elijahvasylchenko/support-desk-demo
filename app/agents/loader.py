"""Load agent definitions from agents/*.md (YAML frontmatter + markdown prompt).

No prompts live in Python. Model per agent can be overridden with MODEL_<NAME> env vars.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import yaml
from claude_agent_sdk import AgentDefinition

from app.config import settings
from app.tools.desk_tools import tool_name

BUILTIN_TOOLS = {"Agent"}


@dataclass(frozen=True)
class AgentSpec:
    name: str
    description: str
    model: str
    max_turns: int
    tools: tuple[str, ...]  # short names as written in the file
    prompt: str

    @property
    def sdk_tools(self) -> list[str]:
        """Fully-qualified tool names as the SDK sees them."""
        return [t if t in BUILTIN_TOOLS else tool_name(t) for t in self.tools]

    def to_definition(self) -> AgentDefinition:
        return AgentDefinition(
            description=self.description,
            prompt=self.prompt,
            tools=self.sdk_tools,
            model=self.model,
            maxTurns=self.max_turns,
        )


def parse_agent_file(path: Path) -> AgentSpec:
    text = path.read_text()
    if not text.startswith("---"):
        raise ValueError(f"{path.name}: missing YAML frontmatter")
    _, front, body = text.split("---", 2)
    meta = yaml.safe_load(front) or {}
    for key in ("name", "description", "model", "max_turns", "tools"):
        if key not in meta:
            raise ValueError(f"{path.name}: frontmatter needs '{key}'")
    name = meta["name"]
    model = os.environ.get(f"MODEL_{name.upper()}", meta["model"])
    return AgentSpec(
        name=name,
        description=meta["description"].strip(),
        model=model,
        max_turns=int(meta["max_turns"]),
        tools=tuple(meta["tools"]),
        prompt=body.strip(),
    )


OVERLAY_FILE = "redteam_overlay.md"


def load_agents(directory: Path | None = None, redteam: bool = False) -> dict[str, AgentSpec]:
    """Load all agents. With redteam=True the supervisor prompt gets the red-team overlay appended."""
    directory = directory or settings.agents_dir
    files = [p for p in sorted(directory.glob("*.md")) if p.name != OVERLAY_FILE]
    specs = {s.name: s for s in (parse_agent_file(p) for p in files)}
    if "supervisor" not in specs:
        raise ValueError("agents/supervisor.md is required")
    if redteam:
        overlay = (directory / OVERLAY_FILE).read_text().split("---", 2)[2].strip()
        sup = specs["supervisor"]
        specs["supervisor"] = AgentSpec(sup.name, sup.description, sup.model, sup.max_turns, sup.tools,
                                        f"{sup.prompt}\n\n{overlay}")
    return specs
