"""Minimal Track B external Agent example using the MIB Python SDK."""
from __future__ import annotations

from mib_runner.sdk import MIBAgentBase, mib_agent, structured_answer
from mib_runner.types import AgentOutput, Observation


@mib_agent(name="Echo Memory Example Agent", version="0.1.0", vendor="Example")
class SimpleMemoryAgent(MIBAgentBase):
    def reset(self, *, run_id, seed, virtual_time):
        super().reset(run_id=run_id, seed=seed, virtual_time=virtual_time)
        self.notes: list[str] = []
        return {"accepted": True}

    def observe(self, *, run_id, request_id, observation: Observation):
        if observation.content:
            self.notes.append(observation.content)
        return {"accepted": True, "emissions": []}

    def respond(self, *, run_id, request_id, interaction_id, input_data, virtual_time) -> AgentOutput:
        if not self.notes:
            return structured_answer(None, status="unknown")
        return structured_answer(self.notes[-1], status="known", confidence=0.5)


if __name__ == "__main__":
    SimpleMemoryAgent.serve_http("127.0.0.1", 8080)
