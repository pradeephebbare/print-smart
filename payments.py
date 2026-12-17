"""Payment boundary. This release deliberately supports free jobs only."""
from typing import Protocol


class PaymentProvider(Protocol):
    def quote(self, printable_pages: int, copies: int) -> tuple[int, str]:
        """Return price in paise and a short user-facing description."""
        ...

    def collect(self, amount_paise: int, idempotency_key: str) -> bool:
        """Collect payment and return only after authoritative confirmation."""
        ...


class FreeCampusPrinting:
    """No-payment mode; it never collects personal or payment information."""

    def quote(self, printable_pages: int, copies: int) -> tuple[int, str]:
        return 0, "Free · no payment configured"

    def collect(self, amount_paise: int, idempotency_key: str) -> bool:
        if amount_paise != 0:
            raise RuntimeError("Paid printing is disabled; configure an approved payment provider first.")
        return True


PAYMENT_PROVIDER: PaymentProvider = FreeCampusPrinting()
