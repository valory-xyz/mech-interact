# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2025-2026 Valory AG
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

"""Tests for the graph_tooling module."""

import json
import re
from pathlib import Path
from typing import Any, Dict, Generator, List, Tuple
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from aea.helpers.yaml_utils import yaml_load

from packages.valory.skills.mech_interact_abci.behaviours.mech_info import (
    MechInformationBehaviour,
)
from packages.valory.skills.mech_interact_abci.graph_tooling import requests
from packages.valory.skills.mech_interact_abci.graph_tooling.requests import (
    FetchStatus,
    to_content,
)
from packages.valory.skills.mech_interact_abci.models import MechsSubgraph
from packages.valory.skills.mech_interact_abci.payment_types import PaymentType

SKILL_CONFIG = Path(__file__).parent.parent / "skill.yaml"
DIALECTS = ("graph", "squid")
MECH_A = "0x" + "aa" * 20
MECH_B = "0x" + "bb" * 20
APPROVED = "0x" + "cc" * 20
NOW = 1798549764
LOOKBACK_DAYS = 30
WINDOW_START = 1795957764  # 30 days before `NOW`
RETRIES = 5
USDC = PaymentType.TOKEN_USDC

GRAPH_QUERY = """
        {
            meches(
                first: 1000,
                orderBy: id,
                orderDirection: asc,
                where: {
                    id_gt: "0",
                    service_: {totalDeliveries_gt: 0},
                    address_in: ["%s", "%s"]
                }
            ) {
                id
                address
                maxDeliveryRate
                paymentType
                karma
                receivedRequests
                selfDeliveredFromReceived
                service {
                    metadata {
                        metadata
                    }
                    deliveries(
                        first: 1,
                        orderBy: blockTimestamp,
                        orderDirection: desc,
                        where: {blockTimestamp_gt: 1795957764}
                    ) {
                        blockTimestamp
                    }
                }
            }
        }
    """ % (
    MECH_A,
    APPROVED,
)


def _mech(mech_id: str, address: str, **overrides: Any) -> Dict[str, Any]:
    """A mech entry, in the shape the live squid returns it."""
    mech: Dict[str, Any] = {
        "id": mech_id,
        "address": address,
        "maxDeliveryRate": "10000",
        "paymentType": USDC.value,
        "karma": "0",
        "receivedRequests": "3921",
        "selfDeliveredFromReceived": "3766",
        "service": {
            "metadata": [{"metadata": "0x88351d39"}],
            "deliveries": [{"blockTimestamp": "1798435934"}],
        },
    }
    mech.update(overrides)
    return mech


def _response(body: Any, status: int = 200) -> MagicMock:
    """An HTTP response with a JSON body."""
    return MagicMock(status_code=status, body=json.dumps(body).encode())


def _page(*mechs: Dict[str, Any]) -> MagicMock:
    """A successful answer listing the given mechs."""
    return _response({"data": {"meches": list(mechs)}})


def _skill_args() -> Dict[str, Any]:
    """The arguments `skill.yaml` declares for the subgraph model."""
    with SKILL_CONFIG.open(encoding="utf-8") as stream:
        return yaml_load(stream)["models"]["mechs_subgraph"]["args"]


def _subgraph(dialect: str) -> MechsSubgraph:
    """The skill's own subgraph model, set to a dialect."""
    args = {**_skill_args(), "query_dialect": dialect}
    return MechsSubgraph(name="mechs_subgraph", skill_context=MagicMock(), **args)


@pytest.fixture(name="synced_data", autouse=True)
def _synced_data() -> Generator[None, None, None]:
    """Fix the clock and give the behaviour one approved mech."""
    data = MagicMock(approved_mechs=[APPROVED], approved_mech_rates={})
    with (
        patch.object(
            MechInformationBehaviour,
            "synchronized_data",
            new_callable=PropertyMock,
            return_value=data,
        ),
        patch.object(requests.time, "time", return_value=float(NOW)),
    ):
        yield


def _fetch(
    dialect: str, *responses: MagicMock
) -> Tuple[MechInformationBehaviour, List[str], Any]:
    """Read the mech list once; returns the behaviour, the queries sent and the result."""
    behaviour = MechInformationBehaviour.__new__(MechInformationBehaviour)
    behaviour._context = MagicMock()
    behaviour._context.mechs_subgraph = _subgraph(dialect)
    behaviour._context.params = MagicMock(
        valid_mechs=frozenset({MECH_A}),
        deliveries_lookback_days=LOOKBACK_DAYS,
        delivery_rate_caps={USDC: 10000},
    )
    behaviour._fetch_status = FetchStatus.NONE
    queries: List[str] = []
    pending = iter(responses)

    def _get_http_response(**kwargs: Any) -> Generator[None, None, Any]:
        queries.append(json.loads(kwargs["content"])["query"])
        yield
        return next(pending)

    def _sleep(_seconds: float) -> Generator[None, None, None]:
        yield

    behaviour.get_http_response = _get_http_response  # type: ignore[method-assign,assignment]
    behaviour.sleep = _sleep  # type: ignore[method-assign,assignment]
    generator = behaviour.fetch_mechs_info()
    while True:
        try:
            next(generator)
        except StopIteration as stop:
            return behaviour, queries, stop.value


def _query(dialect: str) -> str:
    """The first mech-list query sent in a dialect."""
    _, queries, _ = _fetch(dialect, _page())
    return queries[0]


def _selection(query: str) -> List[str]:
    """The names and braces a query selects, without any argument."""
    while "(" in query:
        query = re.sub(r"\([^()]*\)", "", query)
    return query.split()


class TestToContent:
    """Tests for the to_content function."""

    def test_wraps_query_in_json(self) -> None:
        """Test converting a query string to JSON-encoded bytes."""
        result = to_content("{ mechs { id } }")
        parsed = json.loads(result)
        assert parsed == {"query": "{ mechs { id } }"}


def test_the_skill_declares_the_graph_dialect() -> None:
    """Services can only override a declared argument, and the default url is a Graph source."""
    assert _skill_args()["query_dialect"] == "graph"


class TestMechsQuery:
    """The mech-list query in each dialect."""

    def test_graph_mechs_query_is_unchanged(self) -> None:
        """The Graph's form is sent exactly as pinned here."""
        assert _query("graph") == GRAPH_QUERY

    def test_squid_mechs_query(self) -> None:
        """The squid's form carries the same mechs, page start, page size and window."""
        query = " ".join(_query("squid").split())
        assert (
            "meches( limit: 1000, orderBy: id_ASC, where: { "
            'id_gt: "0", totalDeliveriesTransactions_gt: 0, '
            f'address_in: ["{MECH_A}", "{APPROVED}"] }} )'
        ) in query
        assert (
            "deliveries( limit: 1, orderBy: blockTimestamp_DESC, "
            f"where: {{blockTimestamp_gt: {WINDOW_START}}} )"
        ) in query

    def test_mechs_queries_select_the_same_fields(self) -> None:
        """Both answers have one shape, so one parser reads them."""
        assert _selection(_query("graph")) == _selection(_query("squid"))

    def test_squid_mechs_query_lists_off_chain_only_mechs(self) -> None:
        """Only the mech's own counter filters, never the service's."""
        query = _query("squid")
        assert "totalDeliveriesTransactions_gt: 0" in query
        assert "totalDeliveries_gt" not in query

    @pytest.mark.parametrize(
        "dialect, has_delivered",
        [
            ("graph", "service_: {totalDeliveries_gt: 0}"),
            ("squid", "totalDeliveriesTransactions_gt: 0"),
        ],
    )
    def test_mechs_queries_leave_out_mechs_that_never_delivered(
        self, dialect: str, has_delivered: str
    ) -> None:
        """The source is asked only for mechs with a delivery."""
        assert has_delivered in _query(dialect)


class TestFetchMechsInfo:
    """Reading the mech list from the source."""

    def test_squid_mechs_query_pages_by_id(self) -> None:
        """Each page starts after the last id, and an empty page ends the read."""
        behaviour, queries, mechs = _fetch(
            "squid", _page(_mech("21", MECH_A), _mech("25", MECH_B)), _page()
        )
        assert [re.findall(r'id_gt: "(\d+)"', query) for query in queries] == [
            ["0"],
            ["25"],
        ]
        assert [mech.id for mech in mechs] == ["21", "25"]
        assert behaviour._fetch_status is FetchStatus.SUCCESS

    def test_squid_mechs_answer_is_parsed(self) -> None:
        """Price, tools link, counts and latest delivery reach the mech record."""
        _, _, (mech,) = _fetch("squid", _page(_mech("25", MECH_A)), _page())
        assert (mech.id, mech.address, mech.payment_type) == ("25", MECH_A, USDC.value)
        assert mech.max_delivery_rate == 10000
        assert (mech.received_requests, mech.self_delivered) == (3921, 3766)
        assert mech.service.metadata_str == "88351d39"
        assert mech.service.last_delivered == 1798435934

    def test_squid_mech_without_recent_delivery_is_kept(self) -> None:
        """No delivery in the window lowers a mech's rank and does not exclude it."""
        metadata = [{"metadata": "0x88351d39"}]
        idle = _mech("21", MECH_A, service={"metadata": metadata, "deliveries": []})
        just_delivered = [{"blockTimestamp": str(NOW)}]
        active = _mech(
            "25", MECH_B, service={"metadata": metadata, "deliveries": just_delivered}
        )
        _, _, mechs = _fetch("squid", _page(idle, active), _page())
        assert [mech.id for mech in mechs] == ["21", "25"]
        assert max(mechs).id == "25"

    @pytest.mark.parametrize("dialect", DIALECTS)
    def test_refused_query_counts_as_a_failed_read(self, dialect: str) -> None:
        """A 400 with `errors` is retried up to the limit, then the fetch fails."""
        refused = _response(
            {"errors": [{"message": 'Unknown argument "first"'}]}, status=400
        )
        self._assert_failed_read(dialect, refused)

    @pytest.mark.parametrize("dialect", DIALECTS)
    def test_unreachable_source_counts_as_a_failed_read(self, dialect: str) -> None:
        """A 5xx is the same failed read, and the source is read again once it answers."""
        self._assert_failed_read(dialect, _response({}, status=503))

    @staticmethod
    def _assert_failed_read(dialect: str, failure: MagicMock) -> None:
        """Fail one read more than the retries allow, then let the source answer."""
        behaviour, _, mechs = _fetch(dialect, failure)
        subgraph = behaviour.mechs_subgraph
        assert mechs is None
        assert subgraph.retries_info.retries_attempted == 1
        assert behaviour._fetch_status is FetchStatus.IN_PROGRESS

        answers = [failure] * RETRIES + [_page(_mech("25", MECH_A)), _page()]

        def _get_http_response(**_: Any) -> Generator[None, None, Any]:
            yield
            return answers.pop(0)

        behaviour.get_http_response = _get_http_response  # type: ignore[method-assign,assignment]
        for _ in range(RETRIES):
            list(behaviour.fetch_mechs_info())
        assert behaviour._fetch_status is FetchStatus.FAIL

        list(behaviour.fetch_mechs_info())
        assert behaviour._fetch_status is FetchStatus.SUCCESS
        assert subgraph.retries_info.retries_attempted == 0
