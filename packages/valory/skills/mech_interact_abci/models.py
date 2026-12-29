# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2023-2026 Valory AG
#
#   Licensed under the Apache License, Version 2.0 (the "License");
#   you may not use this file except in compliance with the License.
#   You may obtain a copy of the License at
#
#       http://www.apache.org/licenses/LICENSE-2.0
#
#   Unless required by applicable law or agreed to in writing, software
#   distributed under the License is distributed on an "AS IS" BASIS,
#   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#   See the License for the specific language governing permissions and
#   limitations under the License.
#
# ------------------------------------------------------------------------------

"""This module contains the models for the abci skill of MechInteractAbciApp."""

from dataclasses import dataclass
from enum import Enum
from typing import Any, ClassVar, Dict, FrozenSet, List, Mapping, Optional, Tuple, cast

from aea.exceptions import enforce
from aea.skills.base import SkillContext

from autonomy.chain.config import ChainType
from autonomy.chain.service import NULL_ADDRESS

from packages.valory.contracts.multisend.contract import MultiSendOperation
from packages.valory.protocols.http import HttpMessage
from packages.valory.skills.abstract_round_abci.models import (
    ApiSpecs,
    BaseParams,
)
from packages.valory.skills.abstract_round_abci.models import (
    BenchmarkTool as BaseBenchmarkTool,
)
from packages.valory.skills.abstract_round_abci.models import Requests as BaseRequests
from packages.valory.skills.abstract_round_abci.models import (
    SharedState as BaseSharedState,
)
from packages.valory.skills.mech_interact_abci.payment_types import PaymentType
from packages.valory.skills.mech_interact_abci.rounds import MechInteractAbciApp
from packages.valory.skills.mech_interact_abci.states.base import MechInfo, MechsInfo
from packages.valory.skills.mech_interact_abci.utils import json_depth_exceeds

Requests = BaseRequests
BenchmarkTool = BaseBenchmarkTool
MechsSubgraphResponseType = Optional[MechsInfo]


PLAN_DID_PREFIX = "did:nv:"
Ox = "0x"

# How an off-chain request's nonce is chosen, which decides the marketplace
# view its request id mirrors and the path that settles it.
#
# ``explicit`` (the default): the request carries its own nonce and the id is
# domain-separated from the sequential one, so the marketplace's per-request
# record is the only replay guard and requests settle in any order. A mech
# that does not accept the path turns the request away with a 503 and the
# cycle resends it sequentially.
# ``sequential``: the nonce is the requester's ``mapNonces`` counter, which
# settlement consumes in order. It sends the payload every mech has always
# accepted.
NONCE_MODE_EXPLICIT = "explicit"
NONCE_MODE_SEQUENTIAL = "sequential"
# The least room an explicit-nonce window must leave above the mech's floor, for
# the IPFS upload, signing and failover POSTs that run before a mech checks it.
EXPLICIT_CYCLE_SLACK_SECONDS = 300
NONCE_MODES = frozenset({NONCE_MODE_EXPLICIT, NONCE_MODE_SEQUENTIAL})


class MechBodySpecs(ApiSpecs):
    """ApiSpecs for bodies a mech publishes, which may be of any shape."""

    def process_response(self, response: HttpMessage) -> Any:
        """Process the response; a body the JSON parser rejects is unusable."""
        body = getattr(response, "body", None)
        if isinstance(body, (bytes, str)) and json_depth_exceeds(body):
            self.context.logger.error("Could not parse the response body!")
            return None
        try:
            return super().process_response(response)
        except (ValueError, RecursionError):
            self.context.logger.error("Could not parse the response body!")
            return None


class MechToolsSpecs(MechBodySpecs):
    """A model that wraps ApiSpecs for the Mech agent's tools specifications."""

    # Substrings (case-insensitive) in a 5xx response body that indicate the
    # CID is structurally invalid and will never resolve. 5xx without any
    # marker is treated as transient (gateway flake).
    _PERMANENT_5XX_BODY_MARKERS: ClassVar[Tuple[str, ...]] = (
        "invalid wiretype",
        "cid not found",
    )

    # Only the first slice of a 5xx body is scanned for permanent markers:
    # gateway error lines always appear at the top, and unbounded decode of
    # hostile/misconfigured multi-MB bodies is wasteful.
    _PERMANENT_5XX_BODY_SCAN_BYTES: ClassVar[int] = 4096

    def is_permanent_error(self, response: HttpMessage) -> bool:
        """Classify a failed response as permanent (never retry) or transient.

        Called by populate_tools only when process_response returned None.
        Permanent means quarantine immediately; transient means defer to the
        retry counter. Caller guarantees `response` is non-None and
        `response.status_code` is a populated int: the framework contract for
        `get_http_response` returns a fully-formed `HttpMessage` or raises
        (transport failures raise `TimeoutException`, they do not synthesize a
        partial message).

        2xx is treated as permanent because `process_response` currently only
        returns None on a 2xx when the body is malformed content (not a flake).
        If `process_response` is ever widened to signal other failure modes on
        2xx, this branch must be revisited.

        :param response: the HTTP response whose body/status is classified.
        :return: True if the error is permanent and retries should be skipped.
        """
        status = response.status_code
        if 200 <= status < 300:
            return True
        if 400 <= status < 500:
            # Gateway rejected the request (404 CID not found, etc.).
            return True
        if 500 <= status < 600:
            body = (
                response.body[: self._PERMANENT_5XX_BODY_SCAN_BYTES]
                .decode(errors="ignore")
                .lower()
            )
            return any(marker in body for marker in self._PERMANENT_5XX_BODY_MARKERS)
        self.context.logger.warning(
            f"Unclassified failure status {status} for {self.url}; "
            f"treating as transient. Investigate if this recurs."
        )
        return False


DeliveryRateCaps = Dict[PaymentType, int]


def parse_delivery_rate_caps(raw: Mapping[str, Any]) -> DeliveryRateCaps:
    """Parse the `delivery_rate_caps` param.

    :param raw: payment type name (lowercase `PaymentType` member) to the cap
        on a mech's `maxDeliveryRate`, in that asset's smallest unit.
    :return: the caps by payment type.
    :raises ValueError: on an unknown payment type or a cap that is not a
        non-negative integer.
    """
    names = [member.name.lower() for member in PaymentType]
    caps: DeliveryRateCaps = {}
    for name, cap in raw.items():
        try:
            payment_type = PaymentType[str(name).upper()]
        except KeyError:
            raise ValueError(
                f"Unknown payment type {name!r} in `delivery_rate_caps`; "
                f"expected one of {names}."
            )
        if isinstance(cap, bool) or not isinstance(cap, int) or cap < 0:
            raise ValueError(
                f"The `delivery_rate_caps` entry for {name!r} must be a "
                f"non-negative integer, got {cap!r}."
            )
        caps[payment_type] = cap
    return caps


# The off-chain offer to a priced mech is this many times the tool's
# expected cost, as mech-client signs by default.
EXPECTED_COST_FACTOR = 2


def offchain_offer(
    bound: int, expected_cost: Optional[int], max_delivery_rate: int
) -> int:
    """The rate to sign into an off-chain request, never above ``bound``.

    A priced mech publishes the tool's expected cost and charges the run's
    actual cost, at least that much; it is offered ``EXPECTED_COST_FACTOR``
    times it. A mech that publishes none charges the full signed rate, so it
    is offered its on-chain ``maxDeliveryRate``.

    :param bound: the most the agent signs for this mech (``delivery_rate_bound``).
    :param expected_cost: the tool's expected cost in the mech's payment
        asset, or None when the mech publishes none.
    :param max_delivery_rate: the mech's on-chain rate; 0 when unknown.
    :return: the offer, at most ``bound``.
    """
    if expected_cost is not None and expected_cost > 0:
        return min(bound, EXPECTED_COST_FACTOR * expected_cost)
    if max_delivery_rate > 0:
        return min(bound, max_delivery_rate)
    return bound


def delivery_rate_bound(
    address: str,
    payment_type_id: str,
    caps: DeliveryRateCaps,
    approved_rates: Mapping[str, int],
) -> Optional[int]:
    """The most a mech may charge per request, or None when it may not be requested.

    :param address: the mech's address.
    :param payment_type_id: the mech's `paymentType` selector, hex.
    :param caps: the configured per-asset caps.
    :param approved_rates: the rate the consumer accepted per approved mech.
    :return: the asset's cap, lowered to the accepted rate for an approved
        mech; None for an unknown payment type or an asset without a cap.
    """
    try:
        payment_type = PaymentType(str(payment_type_id).lower())
    except ValueError:
        return None
    cap = caps.get(payment_type)
    if cap is None:
        return None
    accepted = approved_rates.get(str(address).lower())
    return cap if accepted is None else min(cap, accepted)


def priced_mechs_with_metadata(
    unfiltered: List[Dict[str, Any]],
) -> Tuple[MechsInfo, List[Any]]:
    """Split the subgraph's mechs into those that can be used and the addresses without a price.

    A mech listed without `maxDeliveryRate` cannot be bounded, so it is left out
    instead of failing the whole batch; a mech without metadata has no tools.

    :param unfiltered: the subgraph's mech entries.
    :return: the usable mechs, and the addresses of those left out for having no price.
    """
    kept: MechsInfo = []
    unpriced: List[Any] = []
    for info in unfiltered:
        if info.get("maxDeliveryRate") is None:
            unpriced.append(info.get("address"))
            continue
        mech_info = MechInfo(**info)
        if not mech_info.empty_metadata:
            kept.append(mech_info)
    return kept, unpriced


class QueryDialect(Enum):
    """The GraphQL syntax the marketplace source accepts."""

    GRAPH = "graph"
    SQUID = "squid"


def parse_query_dialect(raw: Any) -> QueryDialect:
    """Parse the `query_dialect` argument.

    :param raw: the configured value.
    :return: the dialect.
    :raises ValueError: on a value that names no dialect.
    """
    try:
        return QueryDialect(raw)
    except ValueError:
        allowed = [dialect.value for dialect in QueryDialect]
        raise ValueError(
            f"Unknown `query_dialect` {raw!r} for the mechs' subgraph; "
            f"expected one of {allowed}."
        )


class MechsSubgraph(ApiSpecs):
    """Specifies `ApiSpecs` with common functionality for the Mechs' subgraph."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the mechs' subgraph specifications."""
        # `ApiSpecs.__init__` freezes the model, so this must be set before it
        self.query_dialect: QueryDialect = parse_query_dialect(
            kwargs.pop("query_dialect", QueryDialect.GRAPH.value)
        )
        super().__init__(*args, **kwargs)

    def filter_info(
        self, unfiltered: List[Dict[str, Any]]
    ) -> MechsInfo:  # pragma: no cover
        """Keep the mechs that have metadata and a price; the rate bound is applied by the fetching behaviour."""
        kept, unpriced = priced_mechs_with_metadata(unfiltered)
        if unpriced:
            self.context.logger.info(
                f"Excluding {len(unpriced)} mech(s) the subgraph has no price for: "
                f"{unpriced}"
            )
        return kept

    def process_response(
        self, response: HttpMessage
    ) -> MechsSubgraphResponseType:  # pragma: no cover
        """Process the response."""
        res = super().process_response(response)
        if res is None:
            return None
        return self.filter_info(res)


@dataclass
class NVMConfig:
    """NVM configuration."""

    balance_tracker_address: str
    did_registry_address: str
    agreement_store_manager_address: str
    lock_payment_condition_address: str
    transfer_nft_condition_address: str
    escrow_payment_condition_address: str
    plan_fee_nvm: int
    plan_price_mech: int
    subscription_nft_address: str
    nft_sales_address: str
    subscription_token_address: str
    subscription_provider_address: str
    plan_did: str
    subscription_credits: int = int(1e6)
    subscription_cost: int = 0
    agreement_cost: int = 0

    @property
    def did(self) -> str:
        """Get the did."""
        return self.plan_did.replace(PLAN_DID_PREFIX, Ox)


# false positives for [B105:hardcoded_password_string] Possible hardcoded password
CHAIN_TO_NVM_CONFIG = {
    ChainType.GNOSIS: NVMConfig(  # nosec
        balance_tracker_address="0x7D686bD1fD3CFF6E45a40165154D61043af7D67c",
        did_registry_address="0xCB0A331cB1F57E01FF0FA2d664f2F100081cbc3b",
        agreement_store_manager_address="0x4Cd9b03bEB7D68bC397B64521DF0A272bE94a4Df",
        lock_payment_condition_address="0x2749DDEd394196835199471027713773736bffF2",
        transfer_nft_condition_address="0x659fCA7436936e9fe8383831b65B8B442eFc8Ea8",
        escrow_payment_condition_address="0x31B2D187d674C9ACBD2b25f6EDce3d2Db2B7f446",
        plan_fee_nvm=10000000000000000,
        plan_price_mech=990000000000000000,
        subscription_nft_address="0x1b5DeaD7309b56ca7663b3301A503e077Be18cba",
        nft_sales_address="0x72201948087aE83f8Eac22cf7A9f2139e4cFA829",
        subscription_token_address="0x0000000000000000000000000000000000000000",
        subscription_provider_address="0x4a2f40E14309c20c0C3803c3CcCd5E9B5F2D4eCA",
        plan_did="did:nv:b0b28402e5a7229804579d4ac55b98a1dd94660d7a7eb4add78e5ca856f2aab7",
        agreement_cost=10**18,
    ),
    ChainType.BASE: NVMConfig(  # nosec
        balance_tracker_address="0xaaFBeef195BDAb1Bb6f3Dc9cEbA875Cd72499230",
        did_registry_address="0x5FD091093152403BEE33a5c4Db60721Fc513985D",
        agreement_store_manager_address="0x173CFb11baa0Cf18FDA698cF82AEf6181D84B845",
        lock_payment_condition_address="0x7d1b782A347234d1442e57721444B778D5B2E6B7",
        transfer_nft_condition_address="0x17a49d0942b987ebDE9D6400A045159bd3936541",
        escrow_payment_condition_address="0xA33f6149563CfEC51C9e7961A3FB5DdF5F9D5B68",
        plan_fee_nvm=10000,
        plan_price_mech=990000,
        subscription_nft_address="0xd5318d1A17819F65771B6c9277534C08Dd765498",
        nft_sales_address="0x468dC6d758129c4563005B49aC58DfF2e6f7F08e",
        subscription_token_address="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        subscription_provider_address="0x5050c577583D25Ff9C9492A39e8D1B94028ffA55",
        plan_did="did:nv:6f74c18fae7e5c3589b99d7cd0ba317593f00dee53c81a2ba4ac2244232f99da",
        subscription_cost=10**6,
    ),
}

# This mapping means that we only support one token per chain.
CHAIN_TO_PRICE_TOKEN = {
    # Eth supports OLAS.
    ChainType.ETHEREUM: "0x0001A500A6B18995B03f44bb040A5fFc28E45CB0",
    # Op supports USDC.
    ChainType.OPTIMISM: "0x0b2C639c533813f4Aa9D7837CAf62653d097Ff85",
    # Gnosis supports OLAS.
    ChainType.GNOSIS: "0xcE11e14225575945b8E6Dc0D4F2dD4C570f79d9f",
    # Polygon supports USDC.
    ChainType.POLYGON: "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
    # Base supports USDC.
    ChainType.BASE: "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
    # Celo supports OLAS.
    ChainType.CELO: "0x96ffa56a963EC33e5bC7057B9002722D1884fc01",
}


class MechResponseSpecs(MechBodySpecs):
    """A model that wraps ApiSpecs for the Mech's response specifications."""


@dataclass(frozen=True)
class MechMarketplaceConfig:
    """The configuration for the Mech marketplace."""

    mech_marketplace_address: str
    response_timeout: int
    priority_mech_address: Optional[str] = None
    priority_mech_staking_instance_address: str = NULL_ADDRESS
    priority_mech_service_id: int = 975
    requester_staking_instance_address: Optional[str] = NULL_ADDRESS
    use_dynamic_mech_selection: bool = True
    # Static fallback URL for the off-chain branch (top-level
    # ``MechParams.use_offchain``). When unset the URL is discovered per-mech
    # from the on-chain manifest via ``use_dynamic_mech_selection``.
    offchain_url: Optional[str] = None
    auto_deposit_cap_per_cycle: Optional[int] = None
    # Polling cadence for ``/fetch_offchain_info``. Mirrors mech-client's
    # ``WAIT_SLEEP``; intentionally generous to let LLM-bound responses
    # finish without burning agent cycles.
    offchain_poll_interval_seconds: float = 3.0
    # Total polling budget for ``/fetch_offchain_info`` before declaring the
    # response timeout. 300s mirrors mech-client's default.
    offchain_poll_timeout_seconds: float = 300.0
    # Maximum retries across the ranked mech list on HTTP timeout or 503.
    # Default 2 (three mechs total per request) per the prepay spec.
    offchain_failover_max_retries: int = 2
    # ``explicit`` or ``sequential``; see :data:`NONCE_MODES`.
    offchain_nonce_mode: str = NONCE_MODE_EXPLICIT
    # How long, from the round transition that starts the request, an
    # explicit-nonce authorisation stays settleable. Settlement past the
    # signed deadline reverts, so the window covers the mech's execution and
    # settlement, not only its answer; a mech refuses a deadline closer than
    # its own floor.
    offchain_explicit_deadline_seconds: int = 20 * 60
    # The least time a mech needs between accepting an explicit-nonce request
    # and its deadline (the mech's own floor, 600 s by default). A resend
    # after a deposit with less than this left is not attempted, and the
    # window above must exceed it by :data:`EXPLICIT_CYCLE_SLACK_SECONDS`,
    # the time the cycle itself may take before a mech receives the request.
    offchain_explicit_min_remaining_seconds: int = 600

    def __post_init__(self) -> None:
        """Validate configuration after initialization."""
        # Coerce so the float annotations hold even when the values arrive
        # as ints from yaml config; readers can then trust the types without
        # re-wrapping in float(). Done via ``object.__setattr__`` because
        # the dataclass is frozen.
        object.__setattr__(
            self,
            "offchain_poll_interval_seconds",
            float(self.offchain_poll_interval_seconds),
        )
        object.__setattr__(
            self,
            "offchain_poll_timeout_seconds",
            float(self.offchain_poll_timeout_seconds),
        )
        if self.response_timeout <= 0:
            raise ValueError("response_timeout must be positive")
        if (
            self.auto_deposit_cap_per_cycle is not None
            and self.auto_deposit_cap_per_cycle < 0
        ):
            raise ValueError("auto_deposit_cap_per_cycle must be non-negative")
        if self.offchain_poll_interval_seconds <= 0:
            raise ValueError("offchain_poll_interval_seconds must be positive")
        if self.offchain_poll_timeout_seconds <= 0:
            raise ValueError("offchain_poll_timeout_seconds must be positive")
        if self.offchain_failover_max_retries < 0:
            raise ValueError("offchain_failover_max_retries must be non-negative")
        if self.offchain_nonce_mode not in NONCE_MODES:
            raise ValueError(
                f"offchain_nonce_mode must be one of {sorted(NONCE_MODES)}; "
                f"got {self.offchain_nonce_mode!r}"
            )
        if int(self.offchain_explicit_deadline_seconds) <= 0:
            raise ValueError("offchain_explicit_deadline_seconds must be positive")
        if int(self.offchain_explicit_min_remaining_seconds) < 0:
            raise ValueError(
                "offchain_explicit_min_remaining_seconds must be non-negative"
            )
        slack = int(self.offchain_explicit_deadline_seconds) - int(
            self.offchain_explicit_min_remaining_seconds
        )
        if slack < EXPLICIT_CYCLE_SLACK_SECONDS:
            raise ValueError(
                "offchain_explicit_deadline_seconds must exceed "
                "offchain_explicit_min_remaining_seconds by at least "
                f"{EXPLICIT_CYCLE_SLACK_SECONDS} s, or the cycle has no time to "
                "upload, sign and post before the mech finds the deadline too close"
            )


_LEGACY_MARKETPLACE_KEYS = frozenset({"use_offchain", "offchain_deposit_target_calls"})


def validate_offchain_params(
    use_offchain: bool,
    marketplace_config: "MechMarketplaceConfig",
    offchain_deposit_target_calls: int,
) -> None:
    """Validate the hoisted off-chain params against the marketplace config.

    Called from ``MechParams.validate_configuration``; kept as a module-
    level function (not a method) so unit tests can exercise it directly
    without wiring the full ``skill_context`` harness `_ensure` needs.

    :param use_offchain: whether off-chain dispatch is enabled.
    :param marketplace_config: the surrounding marketplace config; the
        ``offchain_url`` / ``use_dynamic_mech_selection`` / ``auto_deposit_cap_per_cycle``
        fields co-govern the off-chain flow.
    :param offchain_deposit_target_calls: forward-call count the auto-deposit
        should size for; must be ``>= 1``.
    :raises ValueError: on any inconsistency between the fields.
    """
    if (
        use_offchain
        and not marketplace_config.offchain_url
        and not marketplace_config.use_dynamic_mech_selection
    ):
        raise ValueError(
            "use_offchain requires either offchain_url or "
            "use_dynamic_mech_selection (to discover the mech's URL)"
        )
    if use_offchain and marketplace_config.auto_deposit_cap_per_cycle is None:
        raise ValueError(
            "use_offchain requires auto_deposit_cap_per_cycle to be set "
            "(operator-required cap on a single 402-triggered deposit, "
            "in the payment asset's smallest denomination)"
        )
    if offchain_deposit_target_calls < 1:
        raise ValueError("offchain_deposit_target_calls must be >= 1")


# Mech Terms. The notice is the approved Valory sentence, with "this Mech"
# read as "a Mech operated by Valory": no single Mech is known at startup.
MECH_TERMS_VERSION = "v1.0"
MECH_TERMS_URL = "https://www.valory.xyz/terms/mechs"
IDENTIFICATION_ZONE = "mech.valory.xyz"


DEFAULT_MARKETPLACE_API_URL = "https://marketplace.olas.network/api/erc8004"


def terms_notice() -> str:
    """Build the Mech Terms notice logged once at startup.

    :return: the notice text.
    """
    return (
        "By submitting a request to a Mech operated by Valory, you agree to be "
        f"bound by Valory AG's Mech Terms ({MECH_TERMS_VERSION}), available at "
        f"{MECH_TERMS_URL}. A Mech is operated by Valory if its own name under "
        f"{IDENTIFICATION_ZONE} resolves: the Mech address without '0x', a "
        "hyphen, then the chain id."
    )


class MechParams(BaseParams):
    """The mech interact abci skill's parameters.

    This class manages all configuration parameters for the mech interaction
    system, including marketplace settings, compatibility detection, caching,
    and transaction parameters. It provides validation and utility methods
    for robust configuration management.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # pragma: no cover
        """Set up the mech-interaction parameters.

        Args:
            *args: Positional arguments passed to BaseParams
            **kwargs: Keyword arguments containing configuration values

        Raises:
            ValueError: If required parameters are missing or invalid
        """
        multisend_address = kwargs.get("multisend_address")
        enforce(multisend_address is not None, "Multisend address not specified!")
        self.multisend_address: str = cast(str, multisend_address)
        self.multisend_batch_size: int = self._ensure(
            "multisend_batch_size", kwargs, int
        )
        self.mech_contract_address: str = self._ensure(
            "mech_contract_address", kwargs, str
        )
        self._ipfs_address: str = self._ensure("ipfs_address", kwargs, str)
        self.mech_chain_id: str = kwargs.get("mech_chain_id", "gnosis")
        self.mech_wrapped_native_token_address: Optional[str] = kwargs.get(
            "mech_wrapped_native_token_address"
        )
        if not self.mech_wrapped_native_token_address:
            self.context.logger.info(
                "Please configure 'mech_wrapped_native_token_address', "
                "if you want to use wrapped native tokens for mech requests."
            )

        self.mech_interaction_sleep_time: int = self._ensure(
            "mech_interaction_sleep_time", kwargs, int
        )
        self.use_mech_marketplace: bool = self._ensure(
            "use_mech_marketplace", kwargs, bool
        )
        marketplace_kwargs = dict(kwargs["mech_marketplace_config"])
        legacy = sorted(_LEGACY_MARKETPLACE_KEYS & set(marketplace_kwargs))
        if legacy:
            raise ValueError(
                f"{legacy} moved out of `mech_marketplace_config` into "
                "top-level `mech_interact_abci` params; drop them from "
                "the `MECH_MARKETPLACE_CONFIG` value (env or yaml) and "
                "set `USE_OFFCHAIN` / `OFFCHAIN_DEPOSIT_TARGET_CALLS` "
                "at the top level instead"
            )
        self.mech_marketplace_config: MechMarketplaceConfig = MechMarketplaceConfig(
            **marketplace_kwargs
        )
        self.use_offchain: bool = self._ensure("use_offchain", kwargs, bool)
        self.offchain_deposit_target_calls: int = self._ensure(
            "offchain_deposit_target_calls", kwargs, int
        )
        agent_registry_address = kwargs.get("agent_registry_address")
        enforce(
            agent_registry_address is not None,
            "Agent registry address not specified!",
        )
        self.agent_registry_address: str = cast(str, agent_registry_address)
        self.use_acn_for_delivers: bool = self._ensure(
            "use_acn_for_delivers", kwargs, bool
        )
        self.valid_mechs: FrozenSet[str] = frozenset(
            str(addr).lower() for addr in self._ensure("valid_mechs", kwargs, List[str])
        )
        self.penalize_mech_time_window: int = self._ensure(
            "penalize_mech_time_window", kwargs, int
        )
        self.deliveries_lookback_days: int = self._ensure(
            "deliveries_lookback_days", kwargs, int
        )
        self.delivery_rate_caps: DeliveryRateCaps = parse_delivery_rate_caps(
            self._ensure("delivery_rate_caps", kwargs, Dict[str, int])
        )
        self.marketplace_api_url: str = kwargs.pop(
            "marketplace_api_url", DEFAULT_MARKETPLACE_API_URL
        )

        super().__init__(*args, **kwargs)

        self.context.logger.info(terms_notice())

        if (
            self.mech_marketplace_config.use_dynamic_mech_selection
            and self.mech_marketplace_config.priority_mech_address
        ):
            self.context.logger.info(
                "A priority mech has been set while dynamic mech selection is enabled. "
                "The priority mech will be ignored."
            )

        if self.use_mech_marketplace:
            self.context.logger.info(
                "Using mech marketplace for mech interactions. "
                "The `mech_contract_address` will be ignored. "
                "The `mech_marketplace_config.priority_mech_address` will be used for V1 "
                "or if `mech_marketplace_config.use_dynamic_mech_selection` is set to `False`, "
                "otherwise, the priority mech will be auto-selected for V2."
            )

        # Validate configuration after initialization
        self.validate_configuration()

    @property
    def ipfs_address(self) -> str:  # pragma: no cover
        """Get the IPFS address."""
        if self._ipfs_address.endswith("/"):
            return self._ipfs_address
        return f"{self._ipfs_address}/"

    @property
    def nvm_config(self) -> NVMConfig:  # pragma: no cover
        """Return the NVM configuration for the specified mech chain id."""
        return CHAIN_TO_NVM_CONFIG[ChainType(self.mech_chain_id)]

    @property
    def price_token(self) -> str:  # pragma: no cover
        """Return the price token for the specified mech chain id."""
        return CHAIN_TO_PRICE_TOKEN[ChainType(self.mech_chain_id)]

    @property
    def request_address(self) -> str:  # pragma: no cover
        """Get the contract address in which we should send the request."""
        if self.use_mech_marketplace:
            return self.mech_marketplace_config.mech_marketplace_address
        return self.mech_contract_address

    def validate_configuration(self) -> None:  # pragma: no cover
        """Validate the entire configuration for consistency."""
        try:
            # Validate marketplace configuration consistency
            if self.use_mech_marketplace:
                if not self.mech_marketplace_config.mech_marketplace_address:
                    raise ValueError(
                        "mech_marketplace_address is required when use_mech_marketplace is True"
                    )
                if (
                    not self.mech_marketplace_config.priority_mech_address
                    and not self.mech_marketplace_config.use_dynamic_mech_selection
                ):
                    raise ValueError(
                        "priority_mech_address is required "
                        "when use_mech_marketplace is True and use_dynamic_mech_selection is False"
                    )
                if (
                    self.mech_marketplace_config.use_dynamic_mech_selection
                    and not self.valid_mechs
                ):
                    self.context.logger.warning(
                        "valid_mechs is empty while marketplace v2 dynamic "
                        "selection is enabled. No mech requests will succeed "
                        "until the allowlist is configured."
                    )

            # Validate sleep time
            if self.mech_interaction_sleep_time <= 0:
                raise ValueError("mech_interaction_sleep_time must be positive")

            # Validate batch size
            if self.multisend_batch_size <= 0:
                raise ValueError("multisend_batch_size must be positive")

            # Validate hoisted off-chain params (pure function, testable
            # without a skill_context harness — see tests/test_models.py).
            validate_offchain_params(
                use_offchain=self.use_offchain,
                marketplace_config=self.mech_marketplace_config,
                offchain_deposit_target_calls=self.offchain_deposit_target_calls,
            )

        except Exception as e:
            raise ValueError(f"Configuration validation failed: {e}") from e


Params = MechParams


class SharedState(BaseSharedState):
    """Keep the current shared state of the skill."""

    abci_app_cls = MechInteractAbciApp

    def __init__(self, *args: Any, skill_context: SkillContext, **kwargs: Any) -> None:
        """Set up."""
        super().__init__(*args, skill_context=skill_context, **kwargs)
        # defined here so developers can penalize mechs (e.g., based on the response) to lower their ranking
        self._penalized_mechs: Dict[str, int] = {}
        self.last_called_mech: Optional[str] = None
        self.last_failure_reason: Optional[str] = None

    @property
    def params(self) -> MechParams:  # pragma: no cover
        """Return the params."""
        return cast(MechParams, self.context.params)

    @property
    def synced_timestamp(self) -> int:  # pragma: no cover
        """Return the synchronized timestamp across the agents."""
        return int(self.round_sequence.last_round_transition_timestamp.timestamp())

    @property
    def penalized_mechs(self) -> Dict[str, int]:
        """Get the penalized mechs sorted by the time of penalization (less to most recent)."""
        now = self.synced_timestamp

        return dict(
            sorted(
                (
                    (addr, ts)
                    for addr, ts in self._penalized_mechs.items()
                    if now - ts < self.params.penalize_mech_time_window
                ),
                key=lambda x: x[1],
            )
        )

    def penalize_mech(self, mech_address: str) -> None:
        """Penalize a mech."""
        self._penalized_mechs[mech_address] = self.synced_timestamp

    def penalize_last_called_mech(self) -> None:
        """Penalize the last called mech."""
        if self.last_called_mech:
            self.penalize_mech(self.last_called_mech)
        else:
            self.context.logger.warning("No called mech found to penalize!")


@dataclass
class MultisendBatch:
    """A structure representing a single transaction of a multisend.

    This dataclass encapsulates the parameters needed for a single transaction
    within a multisend batch, providing a clean interface for transaction
    construction and validation.

    Attributes:
        to: Target contract address for the transaction
        data: Transaction data as bytes
        value: Wei value to send with the transaction (default: 0)
        operation: Type of operation (CALL or DELEGATECALL)
    """

    to: str
    data: bytes
    value: int = 0
    operation: MultiSendOperation = MultiSendOperation.CALL

    def __post_init__(self) -> None:
        """Validate the multisend batch after initialization."""
        if not self.to or not isinstance(self.to, str):
            raise ValueError("Target address 'to' must be a non-empty string")
        if self.value < 0:
            raise ValueError("Value must be non-negative")
        if not isinstance(self.data, (bytes, bytearray)):
            raise ValueError("Data must be a bytes or bytearray instance")
