"""Simulated engine lock/unlock state controller (no physical vehicle hardware)."""

from dataclasses import dataclass
from datetime import datetime, timezone

from telematics.models import EngineState


class InvalidStateTransitionError(ValueError):
    """Raised when an invalid engine lock/unlock state transition is requested."""


@dataclass(frozen=True)
class StateTransitionEvent:
    """Audit record for a simulated engine state transition."""

    timestamp: datetime
    from_state: EngineState
    to_state: EngineState
    reason: str


class SimulatedEngineController:
    """Manages simulated engine lock/unlock state transitions in memory only."""

    def __init__(self, initial_state: EngineState = EngineState.UNLOCKED) -> None:
        if not isinstance(initial_state, EngineState):
            raise InvalidStateTransitionError(f"Invalid initial engine state: {initial_state!r}.")
        self._state = initial_state
        self._history: list[StateTransitionEvent] = []

    @property
    def state(self) -> EngineState:
        """Current simulated engine state."""
        return self._state

    @property
    def history(self) -> list[StateTransitionEvent]:
        """Copy of recorded simulated state transitions."""
        return list(self._history)

    def transition_to(self, target_state: EngineState, reason: str = "manual") -> EngineState:
        """Transition to target_state, rejecting invalid or redundant transitions."""
        if not isinstance(target_state, EngineState):
            raise InvalidStateTransitionError(f"Invalid target engine state: {target_state!r}.")
        if target_state == self._state:
            raise InvalidStateTransitionError(
                f"Engine is already in state {self._state.value}; cannot transition to {target_state.value}."
            )
        clean_reason = reason.strip() if isinstance(reason, str) and reason.strip() else "manual"
        event = StateTransitionEvent(
            timestamp=datetime.now(timezone.utc),
            from_state=self._state,
            to_state=target_state,
            reason=clean_reason,
        )
        self._state = target_state
        self._history.append(event)
        return self._state

    def lock(self, reason: str = "manual") -> EngineState:
        """Simulate locking the engine."""
        return self.transition_to(EngineState.LOCKED, reason=reason)

    def unlock(self, reason: str = "manual") -> EngineState:
        """Simulate unlocking the engine."""
        return self.transition_to(EngineState.UNLOCKED, reason=reason)
