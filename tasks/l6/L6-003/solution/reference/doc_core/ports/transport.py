from typing import List, Protocol


class TransportPort(Protocol):
    def write_batch(self, filename: str, data: bytes) -> str:
        ...

    def list_batches(self) -> List[str]:
        ...

    def read_batch(self, filename: str) -> bytes:
        ...
