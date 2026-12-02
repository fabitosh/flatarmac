from dataclasses import fields

import numpy as np
import pandas as pd
import pytest

from flatarmac.costs import EXTENDED, MAIN, TRANSIT, CostModel
from flatarmac.pace import GAP_DOWN_M, GAP_UP_M, flat_equivalent_m
from flatarmac.planner import MAX_EXTENSION, Block, Planner, Request

# Start at node 0 at the bottom; two 1 km edges climb 50 m each to node 2. Edge 1 is stored
# downhill (u=2 -> v=1), so its climb is in descent_m when run from 1 to 2.
EDGES = pd.DataFrame(
    {
        "edge_id": [0, 1],
        "u": [0, 2],
        "v": [1, 1],
        "length_m": [1000.0, 1000.0],
        "ascent_m": [50.0, 0.0],
        "descent_m": [0.0, 50.0],
    }
)
UP_M = 1000.0 + GAP_UP_M * 50.0
DOWN_M = 1000.0 - GAP_DOWN_M * 50.0
# Per-edge penalties: (relaxed, extended, strict).
PENALTIES = (np.array([1.0, 1.0]), np.array([4.0, 4.0]), np.array([10.0, 10.0]))


@pytest.fixture
def planner():
    planner = Planner.__new__(Planner)  # only the network, no region on disk
    planner.model = CostModel()
    planner.edges = EDGES
    planner.nodes = pd.DataFrame(index=range(3))
    planner.edge_u = EDGES["u"].to_numpy()
    planner.flat_fwd = flat_equivalent_m(
        EDGES["length_m"], EDGES["ascent_m"], EDGES["descent_m"]
    ).to_numpy()
    planner.flat_bwd = flat_equivalent_m(
        EDGES["length_m"], EDGES["descent_m"], EDGES["ascent_m"]
    ).to_numpy()
    return planner


def _transit(planner, budget_m, inbound):
    graph, pair_edge = planner._graph(np.zeros(2), 300.0)
    tree = planner._tree(graph, pair_edge, 0, np.inf)
    return planner._transit(pair_edge, 0, tree, PENALTIES, budget_m, inbound)


def test_extended_weights_sit_between_warm_up_and_main_block():
    for f in fields(MAIN):
        assert getattr(TRANSIT, f.name) < getattr(EXTENDED, f.name) < getattr(MAIN, f.name)


def test_round_trip_cool_down_runs_the_climb_the_other_way(planner):
    wu = _transit(planner, 5000.0, inbound=False)
    cd = _transit(planner, 5000.0, inbound=True)
    assert wu.flat_m.tolist() == pytest.approx([0.0, UP_M, 2 * UP_M])
    assert cd.flat_m.tolist() == pytest.approx([0.0, DOWN_M, 2 * DOWN_M])
    assert wu.dist_m.tolist() == cd.dist_m.tolist() == [0.0, 1000.0, 2000.0]


def test_cool_down_is_extended_next_to_the_end_then_main_block(planner):
    # Cool-down down from node 2. Budget plus extension cover exactly edge 0, next to the end;
    # edge 1, next to the block, is main block.
    budget_m = DOWN_M / (1 + MAX_EXTENSION)
    cd = _transit(planner, budget_m, inbound=True)
    extended_share = MAX_EXTENSION / (1 + MAX_EXTENSION)
    assert cd.leg_s(2) == pytest.approx((1 - extended_share) * 1.0 + extended_share * 4.0 + 10.0)
    assert cd.extension_m(2, budget_m) == pytest.approx(MAX_EXTENSION * budget_m)
    assert cd.excess_m(2, budget_m) == pytest.approx(1000.0)
    assert cd.excess_m(1, budget_m) == pytest.approx(0.0)


def _suggestion(planner, warmup_m, cooldown_m):
    req = Request(
        start=(0.0, 0.0),
        main_m=4000.0,
        warmup_m=warmup_m,
        cooldown_m=cooldown_m,
        easy_pace_s_per_km=300.0,
    )
    wu = _transit(planner, warmup_m, inbound=False)
    cd = _transit(planner, cooldown_m, inbound=True)
    block = Block("out_and_back", 1000.0, 0.0, 0.0, np.array([2]), [(1, False)])
    return planner._evaluate(block, req, wu, cd)


def test_block_slightly_out_of_reach_extends_the_warm_up_and_keeps_every_lap(planner):
    # Climbing to the block takes 2 * UP_M flat-equivalent metres, a bit more than the warm-up.
    warmup_m = 2 * UP_M / (1 + MAX_EXTENSION / 2)
    s = _suggestion(planner, warmup_m, 2 * DOWN_M + 100.0)
    assert s.warmup_extension_m == pytest.approx(2 * UP_M - warmup_m)
    assert s.approach_m == 0.0
    assert s.laps == pytest.approx(4.0)
    assert s.cooldown_extension_m == 0.0
    assert s.easy_on_block_m == pytest.approx(100.0)  # downhill home: cool-down left over


def test_block_beyond_the_extension_runs_the_rest_as_main_block(planner):
    warmup_m = 2 * UP_M / (1 + 2 * MAX_EXTENSION)
    s = _suggestion(planner, warmup_m, 2 * DOWN_M)
    reach_m = (1 + MAX_EXTENSION) * warmup_m
    assert s.warmup_extension_m == pytest.approx(MAX_EXTENSION * warmup_m)
    assert s.approach_m == pytest.approx((2 * UP_M - reach_m) * 2000.0 / (2 * UP_M))
    assert s.laps == pytest.approx((4000.0 - s.approach_m) / 1000.0)
