# Mech Interact ABCI

Below, we describe the additional manual steps required to upgrade between different versions:

## Unreleased (built with `open-aea@2.2.10` and `open-autonomy@0.21.30`)

#### Breaking Changes
- Off-chain requests sign explicit nonces by default
  (`offchain_nonce_mode: explicit` in `MechMarketplaceConfig`). This needs
  every mech the service can reach to run mech v0.37 or later: an earlier mech
  rebuilds the sequential request id, answers HTTP 401 ("wire request_id does
  not match local derivation"), and the cycle fails over to the next mech
  with the same request, so every off-chain request to it fails. A v0.37 mech
  with explicit nonces off answers 503 instead, and the request is resent
  sequentially, signed at no more than the mech's on-chain rate. A service
  that may reach an earlier mech must set `offchain_nonce_mode: sequential`.
- `delivery_rate_cap` (under `mechs_subgraph`) is replaced by the
  `delivery_rate_caps` skill param: one cap per payment type, keyed by the
  lowercase `PaymentType` name (`native`, `token_olas`, `token_usdc`,
  `native_nvm`, `token_nvm_usdc`), in that asset's smallest unit. A mech
  whose payment asset has no cap, or whose payment type is unknown, is
  refused. The old key was a single wei-denominated number applied only to
  the subgraph's rate at discovery; the new caps are enforced at discovery,
  against the live `maxDeliveryRate` before an on-chain request, and on
  every off-chain attempt. Overlays must drop `delivery_rate_cap` and set
  `delivery_rate_caps` (defaults: `native: 10000000000000000`,
  `token_usdc: 10000`).
- `approved_mechs` (db key written by the consumer) is a JSON object of
  lowercase address to the per-request rate the owner accepted, in the
  payment asset's smallest unit, not a list of addresses. A list, or any
  other malformed value, reads as no approved mechs. An approved mech is
  bounded by the lower of that rate and its asset's cap, so a price raise
  pauses it until it is approved again. Approved mechs must never be added
  to `valid_mechs`: consumers derive the `valory` identity for tool records
  from `valid_mechs`, and merging a third party into it would pool its
  results into Valory's record.
- `use_offchain` and `offchain_deposit_target_calls` have moved out of
  `mech_marketplace_config` and are now top-level `mech_interact_abci`
  params (`USE_OFFCHAIN`, `OFFCHAIN_DEPOSIT_TARGET_CALLS`). Every overlay
  (`skill.yaml`, `aea-config.yaml`, `service.yaml`) and every deploy-time
  `MECH_MARKETPLACE_CONFIG` value (env vars, Propel envs) must drop the
  two nested keys and declare them at the top level; both are required
  (`_ensure`), so a composed skill that omits them fails at startup with
  `AEAEnforceError`. Stale nested keys inside `MECH_MARKETPLACE_CONFIG`
  are detected explicitly and raise a `ValueError` naming the replacement
  env vars rather than the bare frozen-dataclass `TypeError` you'd
  otherwise see.
- The `valid_tools` operator allowlist has been removed from
  `mech_interact_abci`. The skill no longer filters per-mech
  `relevant_tools` against an operator-curated set; each mech's
  `relevant_tools` now carries its full IPFS manifest tool list as-is.
  Tool-suitability decisions are the consumer's responsibility (e.g.
  `decision_maker_abci` in trader runs an `is_prediction_tool`
  classifier and may still keep its own `valid_tools` safety net).
  Any overlay that still sets `valid_tools` on `mech_interact_abci`
  will fail to load because the param is no longer declared. Move the
  override into the consumer skill that needs it (e.g.
  `decision_maker_abci`).
- The `last_failure_reason` value `no_overlap_with_valid_tools` is
  renamed to `no_usable_tools_in_mechs`, and
  `pinned_mechs_no_valid_tools` is renamed to
  `pinned_mechs_no_usable_tools`. Both reasons now cover the broader
  trigger: a mech ends up with empty `relevant_tools` when its
  manifest is empty, permanently failing, or retries-exhausted. The
  rename reflects this — consumers that switch on the old strings
  must update accordingly.
- The `irrelevant_tools` blocklist has been removed. Any overlay that
  still sets `irrelevant_tools` will be silently ignored. With this
  release's removal of `valid_tools` too, mech_interact_abci no longer
  filters tools at the transport layer at all — each mech's
  `relevant_tools` carries its full IPFS manifest tool list, and any
  tool-suitability filtering is the consumer's responsibility.
- The `ignored_mechs` blocklist has been removed. Any overlay
  (`aea-config.yaml`, `service.yaml`) that still sets `ignored_mechs` will be
  silently ignored. Replace it with the new `valid_mechs` allowlist.
- The marketplace subgraph query now uses `address_in` over `valid_mechs`
  instead of `address_not_in` over `ignored_mechs`. Mechs that were
  previously allowed by omission are no longer eligible until they are
  added to `valid_mechs`.
- A statically configured `mech_marketplace_config.priority_mech_address`
  that is not present in `valid_mechs` is rejected at runtime: a warning is
  logged and the round skips the mech request. Add any priority mech you
  rely on to `valid_mechs`. The guard intentionally short-circuits when
  `valid_mechs` is empty so deployers who haven't migrated yet are not
  regressed; once `valid_mechs` is set, the priority must be inside it.
- Dynamic-V2 mech selection no longer falls back to a penalized mech.
  Previously, if every ranked candidate was under active penalty, the
  code returned the top-ranked (penalized) mech "to avoid getting
  blocked." Per the spec, the round now fails fast with
  `no_non_penalized_valid_mech` written to `last_failure_reason` and
  `get_priority_mech_address` returns `None`. Operators relying on the
  old behavior should adjust their penalty windows accordingly.

- A `selected_mechs` pin restricts selection only to pinned mechs that were
  discovered with a usable tool (`usable_selected_mechs`). When none is,
  the pin is ignored with a warning and selection carries on as if nothing
  were pinned, instead of failing discovery every period; the pin itself is
  kept and applies again once a pinned mech is usable. `last_failure_reason`
  is no longer set to `pinned_mechs_offline` or
  `pinned_mechs_no_usable_tools`. Consumers that filter by the pin should
  apply the same rule.

- Tool names read from a mech's manifest are lowercase identifiers matching
  `[a-z0-9][a-z0-9._-]{0,63}`, at most 50 per manifest; other entries are
  ignored, and a manifest with none is treated like an empty one.
- A mech whose off-chain response cannot be fetched (`not_found`,
  `poll_timeout`, `server_unavailable`) is penalized for
  `penalize_mech_time_window`, like other failing mechs.

- The sequential-nonce slot registry is removed: `nonce_allocator` and the
  `mech_slot_registry` shared-state key are gone, and so is
  `offchain_nonce_retry_max`. Explicit nonces (the default) never touch
  the Safe's counter. The sequential opt-in signs at the counter; a mech
  that still holds an unsettled request from the Safe refuses it, and the
  cycle ends with `nonce_taken` until that request settles. A consumer
  that imports `MECH_SLOT_REGISTRY` (trader's `trader_abci/models.py`)
  must drop that import in the same bump (valory-xyz/trader#1085).

#### New features
- An off-chain poll envelope with `status: "failed"` ends polling. The
  mech settles a failed run on chain at the envelope's `delivery_rate`:
  the full signed cap when `fault` is `client`; when it is `mech` the
  amount depends on the mech's settings and can also be the full cap.
  The response gets no `result`, the mech's `error`, and the new
  `MechInteractionResponse.fault` and `charged_delivery_rate` fields.
  A `mech` fault penalizes the mech for `penalize_mech_time_window`, since it
  reports its own failure and is still paid; a `client` fault does not. A
  consumer reads the empty result as a tool failure, as it does for any
  errored response. Before this, such a run was polled until timeout and the
  mech penalized.
  `rejected` is unchanged: a refusal at acceptance, never charged.
- Both request paths refuse, before reading the chain, signing or
  sending, a request whose prompt is not a string, whose tool is empty,
  or whose `extra_attributes` set `prompt`, `tool`, `nonce`, `schema_version`
  or `request_context`. The round reports `last_failure_reason`
  `invalid_request` (`offchain_last_failure_reason` off-chain). The
  off-chain failover also passes over a ranked mech whose manifest tool
  list does not hold the request's tool; when that passes over every
  ranked mech, nothing is sent and the cycle reports
  `offchain_no_mech_serves_tool`. An empty-string prompt is sent, since a
  tool may read its inputs from `extra_attributes`. These checks read only
  data already in memory and add no network call. The manifest's tool list is
  the only per-tool data the skill holds, so the parameters and models a
  tool accepts are not checked.
- An off-chain HTTP 400 whose `reason` is "signed cap below the mech's
  minimum charge" is a refusal (nothing charged, no deposit). The minimum
  the body names as `minimum_cap` is logged and kept on the attempt, the
  mech is penalized as for a rate above the bound, and failover moves on;
  with no mech left the cycle reports `offchain_below_minimum_cap`.
- The 402 top-up reads this request's shortfall as `required` less the
  lower of the chain's balance and the 402's `currentBalance` (which the
  mech reports net of the Safe's in-flight reservations). The forward
  top-up still reads the chain's balance. A negative `currentBalance`
  (reservations above the balance) is read as is, so the shortfall is
  `required` plus its size. The shortfall is checked against
  `auto_deposit_cap_per_cycle` and the deposit stays within it. A 402 is
  refused as a bad response only when both figures cover `required`.
- New `mech_interact_abci.mech_reader` module for reading one mech from a
  handler, where the behaviour helpers are not available: `read_mech` (the
  subgraph record, then the marketplace agent card) and `read_live_rate`
  (the contract's `maxDeliveryRate`). See the module for `MechFacts`.
- New optional `marketplace_api_url` skill param (default
  `https://marketplace.olas.network/api/erc8004`), the root `read_mech`
  builds agent card URLs from.
- New optional `query_dialect` argument of the `mechs_subgraph` model: the
  syntax of the source at `url`, for both the mech list and `read_mech`.
  `graph` (the default) is The Graph's, sent as before; `squid` is that of a
  Subsquid squid. Any other value fails at startup. Override `url` and
  `query_dialect` together: a source refuses every query written in the other
  syntax, and the agent then behaves as when its source is down.
- Discovery leaves out a mech the subgraph lists without `maxDeliveryRate`
  instead of failing the whole batch.
- New `SynchronizedData.approved_mech_rates` / `approved_mechs`: the
  consumer-approved mechs and their accepted rates. Approved mechs are
  discovered and eligible like allowlisted ones (`valid_mechs` plus
  approved, one sorted query), without joining `valid_mechs`.
- New `last_failure_reason` value `delivery_rate_above_cap`, set by both
  request paths when the selected mech's live rate is above its bound; the
  mech is also penalized for `penalize_mech_time_window`, and the off-chain
  failover now skips penalized mechs like the on-chain selection does.
- The on-chain request passes the bound as the requester's
  `maxDeliveryRate`, so the marketplace refuses a rate raised between the
  read and the mined request.
- Off-chain 402 handling: a challenge requiring more than the signed rate
  is a bad response, and the auto-deposit is sized from the Safe's balance
  read from the canonical BalanceTracker (`mapRequesterBalances`), not from
  the balance the mech reports. A 402 the tracker balance already covers
  is a bad response too.
- New `valid_mechs: List[str]` skill param: a flat allowlist of mech
  addresses (case-insensitive, lowercased on load). Empty default. With
  marketplace v2 dynamic selection enabled and `valid_mechs` empty, the
  skill logs a startup warning and short-circuits the subgraph fetch.
- New `SynchronizedData.selected_mechs` property: a list of lowercase mech
  addresses that further restricts `relevant_mechs_info` AND `mech_tools`
  when non-empty (so a consumer can't pick a tool no pinned mech serves).
  Trader writes this from its ChatUI pin via the existing consensus
  mechanism.
- New `SharedState.last_failure_reason` diagnostic string set on each
  failure path: `subgraph_unavailable`, `allowlist_not_configured`,
  `valid_mech_list_empty`, `no_usable_tools_in_mechs` (no mech in
  this round has usable tools — manifest empty or unreachable),
  `pinned_mechs_offline` (written by `MechInformationBehaviour` when
  a non-empty `selected_mechs` has no overlap with this round's
  `mech_info`), `pinned_mechs_no_usable_tools` (written when pinned
  mechs are visible but have empty `relevant_tools` for any reason),
  `no_overlap_with_selected_mechs` (written by `MechRequestBehaviour`
  when a non-empty `selected_mechs` pin yields no candidate for the
  chosen tool), `no_overlap_with_selected_tool` (written when no pin
  is set but no allowed mech serves the chosen tool),
  `static_priority_not_in_valid_mechs` (written when the static
  priority is rejected by the allowlist), and
  `no_non_penalized_valid_mech` (written when every ranked candidate
  is under active penalty). Consumed by the trader-side ChatUI
  handler to surface why a round produced no candidate.

## `v0.22.2` to `v0.22.3` (built with `open-aea@1.65.0` and `open-autonomy@0.19.11`)

#### Breaking Changes
- No backwards incompatible changes.

#### New features
- New configurations have been introduced,  
  and users may optionally override them in their composed skills, agents and services:
  - `ignored_mechs`: A list of mech addresses to ignore.
  - `penalize_mech_time_window`: The time window in seconds to penalize a mech for.
- The shared state has some new properties that may be optionally used:
  - `penalized_mechs`: Returns all the penalized mechs, 
    taking into consideration the `penalize_mech_time_window` and the time of penalization.
  - `penalize_mech`: Penalizes a given mech.
  - `penalize_last_called_mech`: Penalizes the last called mech.

## `v0.22.1` to `v0.22.2` (built with `open-aea@1.65.0` and `open-autonomy@0.19.11`)
- No backwards incompatible changes.

## `v0.22.0` to `v0.22.1` (built with `open-aea@1.65.0` and `open-autonomy@0.19.11`)
- No backwards incompatible changes.

## `v0.21.3` to `v0.22.0` (built with `open-aea@1.65.0` and `open-autonomy@0.19.11`)

#### New features
- This skill now performs a check to see which mech version is used (legacy, legacy marketplace, new marketplace).
  - The property `is_marketplace_v2` in the synced data holds the result:
    - None: legacy
    - True: new marketplace
    - False: legacy marketplace
- The priority mech is now dynamically picked (Discoverability feature).
  - There is a feature flag to enable/disable this, in `mech_marketplace_config`, called `use_dynamic_mech_selection`.
  - The mech's information and their tools are now gathered in this skill, to support the discoverability.
    This is only performed if the new mech marketplace is detected.
  - New properties introduced to support this feature:
    - `mechs_info`: All the mechs' information.
    - `relevant_mechs_info`: The mechs' information that are relevant to the user, 
      i.e., include tools which are not in the `irrelevant_tools` set.
      (Note: `irrelevant_tools` was removed in the Unreleased section above;
      `valid_tools` was also removed in the same Unreleased section.
      From that version on, `relevant_tools` carries the full IPFS manifest
      tool list as-is; tool-suitability filtering is the consumer's
      responsibility.)
    - `mech_tools`: The set of all the mechs' tools.
    - `priority_mech`: The dynamically picked priority mech.
    - `priority_mech_address`: The address of the dynamically picked priority mech.
- The valory/agent_mech/0.1.0 contract component now includes the new method `get_max_fee_factor`, 
  which reads the `MAX_FEE_FACTOR` constant from the contract.

#### Breaking Changes
- Due to the new feature that performs the mech versioning check, the following breaking changes have been introduced:
  - The initial round has been changed from `MechRequestRound` to `MechVersionDetectionRound`. 
    However, the `MechRequestRound` has remained in the `initial_states`, 
    which have been expanded to also include the new `MechVersionDetectionRound`.
  - New final states have been introduced:
    - `FinishedMarketplaceLegacyDetectedRound`: Triggered if the detected mech version was the legacy marketplace
    - `FinishedMechLegacyDetectedRound`: Triggered if the detected mech version was the legacy mech
    - `FinishedMechInformationRound`: Triggered if the mech information gathering was successfully performed.
    - `FailedMechInformationRound`: Triggered if the mech information gathering failed.
- The `irrelevant_tools` are now defined in this skill. This is a list of tools which should never be picked.
  (Note: `irrelevant_tools` was removed in the Unreleased section above; see Breaking Changes there.)
- New models have been introduced in `skill.yaml` and `models.py` and should be defined in the composed skills too:
  - `MechToolsSpecs`
  - `MechsSubgraph`
- The `from_dict` method has been removed from the `MechMarketplaceConfig` dataclass, as it is not necessary.

## `v0.21.2` to `v0.21.3` (built with `open-aea@1.65.0` and `open-autonomy@0.19.11`)
- No backwards incompatible changes.

## `v0.21.1` to `v0.21.2` (built with `open-aea@1.65.0` and `open-autonomy@0.19.11`)
- No backwards incompatible changes.

## `v0.21.0` to `v0.21.1` (built with `open-aea@1.65.0` and `open-autonomy@0.19.11`)
- No backwards incompatible changes.

## `v0.20.0` to `v0.21.0` (built with `open-aea@1.65.0` and `open-autonomy@0.19.9`)
- No backwards incompatible changes.

## `v0.19.10` to `v0.20.0` (built with `open-aea@1.65.0` and `open-autonomy@0.19.9`)

#### Breaking Changes
- The new `FinishedMechPurchaseSubscriptionRound` final state of the mech-interact indicates that an NVM subscription 
  should be bought before sending the request, and that the corresponding tx has been prepared. 
  The new final state should be mapped in the composition of your skill, with the transaction settlement skill, 
  and then the request round should be called again, after successfully sending the tx.
- New contracts were introduced. 
  If you are using the mech interact abci, you will need to add them as third party packages:
  ```json
  {
    "skill/valory/mech_interact_abci/0.1.0": "bafybeifpoee4q26fd3vmayiqrbw5inczuzwy7zrvez3k245y4pmhweyq2i",
    "contract/valory/ierc1155/0.1.0": "bafybeig5lnuicphvwnu55fgmwegpma44l6jldakyfyjciscl274unb5iqy",
    "contract/valory/nvm_balance_tracker_token/0.1.0": "bafybeifvyi4wtyjcsgjwus5kde3oa2bqdn5rza5jdnhw5czbl7bfqnprsq",
    "contract/valory/nvm_balance_tracker_native/0.1.0": "bafybeihbzlkfcqxvbfmnbxx4db7wto3ngjfn43gt6seo7d5i5looa6z2ju",
    "contract/valory/escrow_payment_condition/0.1.0": "bafybeiaz4vctejchz2rapd3glrcfstlmltjlv2dt63s3pwyymcwkch572e",
    "contract/valory/did_registry/0.1.0": "bafybeibs6edqrck4vqjbfeflh2yvx54r5lcdxp2fxinin6u4lrphpr4yhy",
    "contract/valory/nft_sales/0.1.0": "bafybeidychvnkjjw3ucrcicogxahfwn4j73dliyw7divyyrlsxnowav3wy",
    "contract/valory/lock_payment_condition/0.1.0": "bafybeigai3izamf7abolq347krjoafrogbdoz2sis4zfco7u6ougjskjzy",
    "contract/valory/agreement_store_manager/0.1.0": "bafybeib4arfjefyephkdoovgtqsafgzdxpvtcqjdjlhvcq5m3wtkdqdfem",
    "contract/valory/transfer_nft_condition/0.1.0": "bafybeibvcrlgfuy5wt2xolzqsywbzfaquwfdvqn44ppcdka2ymk3e5kxm4",
    "contract/valory/subscription_provider/0.1.0": "bafybeic4udkvbsajuwscnqsm7tf6monwqyos4qvgbako6lch3zhtfxrc7q"
  }
  ```

  and as dependencies to your agent:
  ```yaml
  contracts:
  - valory/ierc1155:0.1.0:bafybeig5lnuicphvwnu55fgmwegpma44l6jldakyfyjciscl274unb5iqy
  - valory/nvm_balance_tracker_token:0.1.0:bafybeifvyi4wtyjcsgjwus5kde3oa2bqdn5rza5jdnhw5czbl7bfqnprsq
  - valory/nvm_balance_tracker_native:0.1.0:bafybeihbzlkfcqxvbfmnbxx4db7wto3ngjfn43gt6seo7d5i5looa6z2ju
  - valory/escrow_payment_condition:0.1.0:bafybeiaz4vctejchz2rapd3glrcfstlmltjlv2dt63s3pwyymcwkch572e
  - valory/did_registry:0.1.0:bafybeibs6edqrck4vqjbfeflh2yvx54r5lcdxp2fxinin6u4lrphpr4yhy
  - valory/nft_sales:0.1.0:bafybeidychvnkjjw3ucrcicogxahfwn4j73dliyw7divyyrlsxnowav3wy
  - valory/lock_payment_condition:0.1.0:bafybeigai3izamf7abolq347krjoafrogbdoz2sis4zfco7u6ougjskjzy
  - valory/agreement_store_manager:0.1.0:bafybeib4arfjefyephkdoovgtqsafgzdxpvtcqjdjlhvcq5m3wtkdqdfem
  - valory/transfer_nft_condition:0.1.0:bafybeibvcrlgfuy5wt2xolzqsywbzfaquwfdvqn44ppcdka2ymk3e5kxm4
  - valory/subscription_provider:0.1.0:bafybeic4udkvbsajuwscnqsm7tf6monwqyos4qvgbako6lch3zhtfxrc7q
  skills:
  - valory/mech_interact_abci:0.1.0:bafybeifpoee4q26fd3vmayiqrbw5inczuzwy7zrvez3k245y4pmhweyq2i
  ```

#### Misc
- The `mech_chain_id` attribute of the `MechParams` class in `packages.valory.skills.mech_interact_abci.models` 
  has been converted to a non-optional `str`.
- The `mech_request_price` configuration and attribute of the `MechParams` class 
  in `packages.valory.skills.mech_interact_abci.models` was removed as it was not being used in any way by the skill. 
