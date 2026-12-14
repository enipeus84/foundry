"""Finance's RFC-015 descriptor provider for Core's target projection."""

from __future__ import annotations

from foundry.core.acquisition import AssetRegistry
from foundry.core.capture_targets import CaptureTargetEntity
from foundry.eventlog import EventLog
from foundry.finance.entities import FinanceEntityProjection


_SUPPORTED_PROPERTIES = {
    "pension_balance": {"account:pension"},
    "pension_provider_projection": {"account:pension"},
    # Brokerage accounts, including ISA-wrapped accounts, have the same
    # point-in-time balance-observation semantics as cash accounts.  The
    # wrapper remains an economic-resource fact; it does not need a separate
    # capture contract.
    "cash_balance": {"account:checking", "account:savings", "account:brokerage"},
    "property_valuation": {"asset:property"},
}


class FinanceCaptureTargetResolver:
    """Resolves Finance entities and owns the frozen §5.2 compatibility table."""

    def __init__(self, finance: FinanceEntityProjection):
        self.finance = finance

    def resolve(self, subject_id: str) -> CaptureTargetEntity | None:
        account = self.finance.accounts.get(subject_id)
        if account is not None:
            return CaptureTargetEntity(account.id, account.name, f"account:{account.account_type}", account.status)
        asset = self.finance.assets.get(subject_id)
        if asset is not None:
            return CaptureTargetEntity(asset.id, asset.name, f"asset:{asset.asset_category}", asset.status)
        obligation = self.finance.obligations.get(subject_id)
        if obligation is not None:
            return CaptureTargetEntity(
                obligation.id, obligation.liability_category.title(),
                f"obligation:{obligation.liability_category}", obligation.status)
        return None

    def supports(self, entity: CaptureTargetEntity, property_name: str) -> bool:
        return entity.entity_type in _SUPPORTED_PROPERTIES.get(property_name, set())

    def bootstrap_properties(self, entity: CaptureTargetEntity) -> tuple[str, ...]:
        """Canonical type decides which manual properties may be bootstrapped.

        Property assets have an additional canonical primary-residence proof,
        applied by the bootstrapper; the resolver owns type compatibility.
        """
        return tuple(sorted(property_name for property_name, entity_types in _SUPPORTED_PROPERTIES.items()
                            if entity.entity_type in entity_types))


def finance_asset_registry(log: EventLog) -> AssetRegistry:
    """Build the only production Finance-aware asset registry."""
    resolver = FinanceCaptureTargetResolver(FinanceEntityProjection(log))
    return AssetRegistry(log, entity_exists=lambda subject_id: resolver.resolve(subject_id) is not None)
