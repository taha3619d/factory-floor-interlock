"""Controller adapter: simulates a physical PLC / signal controller.

The domain engine never drives signals directly. It *transmits* a desired
signal snapshot to this adapter and waits for an acknowledgement:

  behaviour ACK     -> the controller applies the snapshot immediately
  behaviour DELAYED -> the controller applies it after `delay_seconds`
  behaviour NACK    -> the controller actively rejects the command
  behaviour OFFLINE -> the controller never answers (timeout path)

The behaviour is switched at runtime through POST /api/controller/ack so an
operator (or a test) can simulate link failures. The adapter is a pure,
clock-injected object: `transmit()` returns when the ACK will land, which
keeps the engine fully deterministic under a fake clock in unit tests.
"""
from __future__ import annotations

BEHAVIOUR_ACK = "ACK"
BEHAVIOUR_NACK = "NACK"
BEHAVIOUR_OFFLINE = "OFFLINE"
BEHAVIOUR_DELAYED = "DELAYED"
BEHAVIOURS = (BEHAVIOUR_ACK, BEHAVIOUR_NACK, BEHAVIOUR_OFFLINE, BEHAVIOUR_DELAYED)

# transmit() outcomes
RESULT_ACK = "ACK"        # will be / was acknowledged at `ack_at`
RESULT_NACK = "NACK"      # actively rejected
RESULT_SILENCE = "SILENCE"  # no answer will ever come (offline)


class ControllerAdapter:
    def __init__(self) -> None:
        self.behaviour: str = BEHAVIOUR_ACK
        self.delay_seconds: float = 0.0

    # -- simulation control -------------------------------------------------
    def set_behaviour(self, behaviour: str, delay_seconds: float = 0.0) -> None:
        if behaviour not in BEHAVIOURS:
            from app.domain.models import ValidationError

            raise ValidationError(f"invalid controller response: {behaviour!r}")
        self.behaviour = behaviour
        self.delay_seconds = max(0.0, float(delay_seconds or 0.0))

    @property
    def status(self) -> str:
        """Coarse link status shown to operators."""
        return "OFFLINE" if self.behaviour == BEHAVIOUR_OFFLINE else "ONLINE"

    # -- engine-facing link ---------------------------------------------------
    def transmit(self, desired_signals: dict, now: float) -> tuple[str, float | None]:
        """Send a desired snapshot. Returns (outcome, ack_at).

        ack_at is the absolute time the ACK lands (None when it never will).
        The payload itself is not stored: the engine owns desired/actual and
        applies `desired_signals` to `actual` when the ACK lands.
        """
        if self.behaviour == BEHAVIOUR_NACK:
            return RESULT_NACK, now
        if self.behaviour == BEHAVIOUR_OFFLINE:
            return RESULT_SILENCE, None
        if self.behaviour == BEHAVIOUR_DELAYED:
            return RESULT_ACK, now + self.delay_seconds
        return RESULT_ACK, now

    def to_dict(self) -> dict:
        return {"behaviour": self.behaviour, "delay_seconds": self.delay_seconds}

    @classmethod
    def from_dict(cls, d: dict) -> "ControllerAdapter":
        adapter = cls()
        if d:
            adapter.behaviour = d.get("behaviour", BEHAVIOUR_ACK)
            adapter.delay_seconds = float(d.get("delay_seconds", 0.0))
        return adapter
