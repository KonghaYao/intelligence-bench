from typing import Protocol


class ClockPort(Protocol):
    def next_clock(self, doc_id: str, observed_max: int) -> int:
        ...

    def timestamp(self) -> str:
        ...


class IdGeneratorPort(Protocol):
    def new_id(self) -> str:
        ...
