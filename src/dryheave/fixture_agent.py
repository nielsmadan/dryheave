from collections.abc import Mapping
from pathlib import Path

from dryheave.bench_models import FixtureTurn
from dryheave.drivers.fake import FakeEventSource, FakeTerminal
from dryheave.drivers.models import LaunchObservation, NativeEvent, Screen
from dryheave.errors import InputError
from dryheave.filesystem import atomic_write
from dryheave.models import AgentKind
from dryheave.profile_models import LaunchPlan


class FixtureTerminal(FakeTerminal):
    def __init__(
        self, turns: tuple[FixtureTurn, ...], source: FakeEventSource, agent: AgentKind
    ) -> None:
        super().__init__([])
        self.turns = turns
        self.source = source
        self.agent = agent
        self.marker = "\u203a" if agent == AgentKind.CODEX else "\u276f"
        self.current = self._screen("", "")

    def _screen(self, body: str, content: str, cwd: str = "/fixture") -> Screen:
        if self.agent != AgentKind.PI:
            prefix = (body + "\n") if body else ""
            return Screen(
                text=prefix + self.marker + ((" " + content) if content else ""), exited=None
            )
        rule = "\u2500" * 60
        prefix = (body + "\n") if body else ""
        return Screen(
            text=f"{prefix}{rule}\n{content}\n{rule}\n{cwd} (main)\n0.0%/33k (auto)  fixture-model",
            exited=None,
        )

    def start(self, plan: LaunchPlan, environment: Mapping[str, str]) -> LaunchObservation:
        observed = super().start(plan, environment)
        return observed.model_copy(
            update={"transport": "offline-fixture", "observed_cwd": plan.cwd}
        )

    def paste(self, text: str) -> None:
        super().paste(text)
        cwd = self.plan.cwd if self.plan is not None else "/fixture"
        self.current = self._screen("", text, cwd)

    def enter(self) -> None:
        if self.plan is None:
            raise InputError("Fixture was not started.")
        index = self.enters
        super().enter()
        if index >= len(self.turns) or self.pastes[-1] != self.turns[index].prompt.strip():
            raise InputError("Offline agent fixture diverged from its exact expected prompt.")
        turn = self.turns[index]
        for name, text in turn.files.items():
            atomic_write(Path(self.plan.cwd) / name, text.encode())
        identifier = f"turn-{index}"
        fields = {"session_id": "fixture-root", "thread_id": "fixture-root", "turn_id": identifier}
        self.source.batches.append(
            [
                NativeEvent.model_validate(
                    {"kind": "metadata", "data": {"cwd": self.plan.cwd}, **fields}
                ),
                NativeEvent.model_validate(
                    {
                        "kind": "accepted",
                        "text": self.pastes[-1],
                        "native_id": identifier + "-user",
                        **fields,
                    }
                ),
                NativeEvent.model_validate({"kind": "started", **fields}),
                NativeEvent.model_validate({"kind": "assistant", "text": turn.assistant, **fields}),
                NativeEvent.model_validate(
                    {
                        "kind": "aborted" if turn.state == "cancelled" else "completed",
                        "text": turn.assistant,
                        **fields,
                    }
                ),
            ]
        )
        if turn.state == "approval":
            screen = (
                "Trust project folder?\n"
                + self.plan.cwd
                + "\n\u2192 Trust\n  Do not trust\n\u2191\u2193 navigate  enter select  escape/ctrl+c cancel"
                if self.agent == AgentKind.PI
                else "Would you like to run the following command?\n\n\u203a 1. Yes, proceed (y)\n  2. No, and tell Codex what to do differently (esc)\n\nPress enter to confirm or esc to cancel"
            )
            self.current = Screen(text=screen, exited=None)
        elif turn.state == "unsupported":
            screen = (
                "Select an option\n\u2192 Proceed\n  Cancel\n\u2191\u2193 navigate  enter select  escape/ctrl+c cancel"
                if self.agent == AgentKind.PI
                else "Unknown service: select an option\n\u203a 1. Proceed\n  2. Cancel\n\nPress enter to confirm or esc to cancel"
            )
            self.current = Screen(text=screen, exited=None)
        else:
            self.current = self._screen(turn.assistant, "", self.plan.cwd)
