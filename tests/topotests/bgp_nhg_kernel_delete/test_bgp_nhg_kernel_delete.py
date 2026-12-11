#!/usr/bin/env python
# SPDX-License-Identifier: ISC

# Copyright (c) 2026 by
# Suresh Kumar <surkumar@redhat.com>

"""
test_bgp_nhg_kernel_delete.py: routes are not re-installed when the kernel
deletes the nexthop group that zebra routes still use (FRR PR #18722,
issue #23295).

    r1 (AS 100)                                      r2 (AS 200)
    r1-eth0 10.10.1.1/24  -------- sw1 --------  10.10.1.2/24  r2-eth0
    r1-eth1 10.10.2.1/24  -------- sw2 --------  10.10.2.2/24  r2-eth1

r2 announces 10.88.8.0/24 over both eBGP sessions, so r1 holds a 2-way eBGP
ECMP route: one kernel nexthop group with the two peer gateways.  r1 also
carries a static ECMP control route 10.99.0.0/24 with interface-only
nexthops, which forms its own distinct nexthop group and must stay healthy
throughout.

The scenario is the field trigger of issue #23295 (e.g. networkd recreating
a WireGuard link, or `ip nexthop flush`): the kernel deletes a nexthop group
that zebra routes still point at, which also flushes those routes.  zebra
only learns about the nexthop-group delete:

    Kernel deleted a nexthop group with ID (...) that we are still using
    for a route, sending it back down

On an unfixed tree zebra re-pushes the nexthop group but never re-drives
the dependent route entries (the nhe->re_head walk PR #18722 adds): the BGP
route stays out of the kernel FIB while zebra keeps reporting it installed
and bgpd keeps both peer nexthops valid.

The tests assert the fixed behaviour, so on an unfixed tree the failure of
test_routes_reinstalled_after_kernel_group_delete is the reproduction --
deterministic, no race: `ip nexthop del id <group>` removes the group and
every route referencing it at command time.
"""

import json
import os
import re
import sys

import pytest

CWD = os.path.dirname(os.path.realpath(__file__))
sys.path.append(os.path.join(CWD, "../"))

# pylint: disable=C0413
from lib import topotest
from lib.topogen import Topogen, TopoRouter, get_topogen
from lib.topolog import logger

pytestmark = [pytest.mark.bgpd]

# The eBGP ECMP route from r2 (the trigger's victim) and the static ECMP
# control route (interface-only nexthops, so its own nexthop group).
BGP_VICTIM = "10.88.8.0/24"
STATIC_CONTROL = "10.99.0.0/24"
EXPECTED_MEMBERS = 2


#####################################################
##
##   Network Topology Definition
##
#####################################################


def build_topo(tgen):
    r1 = tgen.add_router("r1")
    r2 = tgen.add_router("r2")

    for name in ("sw1", "sw2"):
        switch = tgen.add_switch(name)
        switch.add_link(r1)
        switch.add_link(r2)


def setup_module(mod):
    "Sets up the pytest environment"

    tgen = Topogen(build_topo, mod.__name__)
    tgen.start_topology()

    for name in ("r1", "r2"):
        tgen.gears[name].load_frr_config(
            os.path.join(CWD, name, "frr.conf"),
            [
                (TopoRouter.RD_ZEBRA, None),
                (TopoRouter.RD_MGMTD, None),
                (TopoRouter.RD_STATIC, None),
                (TopoRouter.RD_BGP, None),
            ],
        )

    tgen.start_router()


def teardown_module(_mod):
    "Teardown the pytest environment"
    get_topogen().stop_topology()


#####################################################
##
##   Helpers
##
#####################################################


def _kernel_group_members(router, nhid):
    "Member ids of a kernel nexthop group; returns ([ids], how many exist)"
    output = router.cmd("ip nexthop show id {}".format(nhid))
    match = re.search(r"\bgroup ([0-9/]+)", output)
    if match is None:
        return [], 0
    members = match.group(1).split("/")
    alive = sum(
        1
        for member in members
        if router.cmd("ip nexthop show id {}".format(member)).strip()
    )
    return members, alive


def _route_state(router, prefix):
    """
    Combined kernel/zebra view of one prefix (the single-shot logic):

      present   route in the kernel FIB
      nhid      kernel nexthop group id it uses (None when absent)
      members   group member ids ([] when the group is gone)
      alive     how many member ids still exist
      installed zebra "installed" flag
      fib       number of nexthops zebra believes are in the FIB
      path      zebra route json (for the failure dump)
      kernel    kernel `ip route show` output (for the failure dump)
    """
    kernel = router.cmd("ip route show {}".format(prefix))
    present = prefix in kernel
    match = re.search(r"nhid\s+(\d+)", kernel)
    nhid = match.group(1) if match else None
    if nhid is None:
        members, alive = [], 0
    else:
        members, alive = _kernel_group_members(router, nhid)
    try:
        path = json.loads(router.vtysh_cmd("show ip route {} json".format(prefix))).get(
            prefix, [{}]
        )[0]
    except (ValueError, IndexError, TypeError):
        path = {}
    fib = sum(1 for nh in path.get("nexthops", []) if nh.get("fib"))
    return {
        "present": present,
        "nhid": nhid,
        "members": members,
        "alive": alive,
        "installed": path.get("installed", False),
        "fib": fib,
        "path": path,
        "kernel": kernel,
    }


def _line(prefix, state):
    "One-line summary of a route state"
    return "{}: route={} nhid={} members={}/{} zebra={} fib={}".format(
        prefix,
        "yes" if state["present"] else "no",
        state["nhid"] if state["nhid"] is not None else "-",
        state["alive"],
        len(state["members"]),
        "inst" if state["installed"] else "-",
        state["fib"],
    )


def _healthy(state):
    return (
        state["present"]
        and state["nhid"] is not None
        and len(state["members"]) == EXPECTED_MEMBERS
        and state["alive"] == EXPECTED_MEMBERS
        and state["installed"]
        and state["fib"] == EXPECTED_MEMBERS
    )


def _wait_healthy(router, count):
    "Wait until both victim routes are healthy in kernel and zebra"

    def _check():
        return _healthy(_route_state(router, BGP_VICTIM)) and _healthy(
            _route_state(router, STATIC_CONTROL)
        )

    _, result = topotest.run_and_expect(_check, True, count=count, wait=1)
    return result


def _zebra_log_signature():
    "Best-effort pull of the NHG signature lines from the r1 zebra log"
    stem = os.path.splitext(os.path.basename(__file__))[0]
    logpath = os.path.join(
        "/tmp/topotests",
        "{}.{}".format(os.path.basename(CWD), stem),
        "r1",
        "zebra.log",
    )
    if not os.path.exists(logpath):
        return "(zebra log not found at {})".format(logpath)
    lines = []
    with open(logpath) as logfile:
        for line in logfile:
            if re.search(
                "Kernel deleted a nexthop group|sending it back down|"
                "Route install failed|Nexthop id does not exist",
                line,
            ):
                lines.append(line)
    if not lines:
        return "(no signature lines in zebra log)"
    return "".join(lines[-8:])


#####################################################
##
##   Tests
##
#####################################################


def test_baseline_ecmp():
    "BGP ECMP and static control routes are up with 2-member kernel NHGs"
    tgen = get_topogen()

    # Skip if previous fatal error condition is raised
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    router = tgen.gears["r1"]

    assert _wait_healthy(router, count=60), "baseline not healthy:\n{}\n{}".format(
        _line(BGP_VICTIM, _route_state(router, BGP_VICTIM)),
        _line(STATIC_CONTROL, _route_state(router, STATIC_CONTROL)),
    )
    logger.info(
        "baseline:\n{}\n{}".format(
            _line(BGP_VICTIM, _route_state(router, BGP_VICTIM)),
            _line(STATIC_CONTROL, _route_state(router, STATIC_CONTROL)),
        )
    )
    logger.info("show bgp nexthop:\n{}".format(router.vtysh_cmd("show bgp nexthop")))


def test_routes_reinstalled_after_kernel_group_delete():
    """
    The kernel deletes the BGP route's nexthop group (the issue #23295
    event).  A fixed tree re-drives the dependent routes; an unfixed tree
    strands the BGP route out of the kernel while zebra and bgpd keep
    reporting it installed, and the static control route (own group)
    stays healthy.
    """
    tgen = get_topogen()

    # Skip if previous fatal error condition is raised
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    router = tgen.gears["r1"]

    assert _wait_healthy(router, count=60), "baseline not healthy before the trigger"

    pre_victim = _route_state(router, BGP_VICTIM)
    pre_control = _route_state(router, STATIC_CONTROL)
    logger.info(
        "pre-trigger:\n{}\n{}".format(
            _line(BGP_VICTIM, pre_victim), _line(STATIC_CONTROL, pre_control)
        )
    )
    logger.info("pre-trigger kernel routes:\n{}".format(router.cmd("ip route show")))

    # The trigger: parse the route's group id and delete it in one shell
    # command so the id cannot go stale in between.
    del_output = router.cmd(
        'nhid=$(ip route show {} | grep -om1 "nhid [0-9]*" | cut -d" " -f2);'
        ' echo "deleting kernel nexthop id $nhid";'
        " ip nexthop del id $nhid 2>&1".format(BGP_VICTIM)
    )
    logger.info(del_output)
    del_errors = [
        line
        for line in del_output.splitlines()
        if "deleting kernel nexthop id" not in line
    ]
    assert del_errors == [], "ip nexthop del failed:\n{}\nroute:\n{}".format(
        del_output, pre_victim["kernel"]
    )

    if _wait_healthy(router, count=30):
        logger.info("routes recovered after the kernel NHG delete (fixed behaviour)")
        return

    # The reproduction: collect the full evidence set.
    post_victim = _route_state(router, BGP_VICTIM)
    post_control = _route_state(router, STATIC_CONTROL)
    msg = (
        "The BGP route was not re-installed after the kernel deleted its "
        "nexthop group (FRR PR #18722 / issue #23295)\n"
        "pre-trigger:  {}\n"
        "              {}\n"
        "post-trigger: {}\n"
        "              {}".format(
            _line(BGP_VICTIM, pre_victim),
            _line(STATIC_CONTROL, pre_control),
            _line(BGP_VICTIM, post_victim),
            _line(STATIC_CONTROL, post_control),
        )
    )
    msg += "\n--- kernel: ip route (full) ---\n{}".format(router.cmd("ip route show"))
    msg += "\n--- kernel: ip -6 route (full) ---\n{}".format(
        router.cmd("ip -6 route show")
    )
    msg += "\n--- kernel: ip nexthop show ---\n{}".format(router.cmd("ip nexthop show"))
    msg += "\n--- kernel: {} (victim) ---\n{}".format(BGP_VICTIM, post_victim["kernel"])
    msg += "\n--- kernel: {} (control) ---\n{}".format(
        STATIC_CONTROL, post_control["kernel"]
    )
    msg += "\n--- zebra: {} (victim) ---\n{}".format(
        BGP_VICTIM, json.dumps(post_victim["path"], indent=2)
    )
    msg += "\n--- zebra: {} (control) ---\n{}".format(
        STATIC_CONTROL, json.dumps(post_control["path"], indent=2)
    )
    msg += "\n--- zebra: show nexthop-group rib ---\n{}".format(
        router.vtysh_cmd("show nexthop-group rib")
    )
    msg += "\n--- bgpd: show bgp nexthop ---\n{}".format(
        router.vtysh_cmd("show bgp nexthop")
    )
    msg += "\n--- bgpd: show bgp summary ---\n{}".format(
        router.vtysh_cmd("show bgp summary")
    )
    msg += "\n--- bgpd: {} detail ---\n{}".format(
        BGP_VICTIM,
        router.vtysh_cmd("show bgp ipv4 unicast {}".format(BGP_VICTIM)),
    )
    msg += "\n--- relevant zebra log lines ---\n{}".format(_zebra_log_signature())
    assert False, msg
