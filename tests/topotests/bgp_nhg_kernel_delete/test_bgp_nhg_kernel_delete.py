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
            fd00:1::1/64                      fd00:1::2/64
    r1-eth1 10.10.2.1/24  -------- sw2 --------  10.10.2.2/24  r2-eth1
            fd00:2::1/64                      fd00:2::2/64

r2 announces 10.88.8.0/24 and fd00:88::/64 over its eBGP sessions, so r1
holds one 2-way eBGP ECMP route per address family, each backed by one
kernel nexthop group of the two peer gateways.  r1 also carries static
ECMP control routes 10.99.0.0/24 and fd00:99::/64 with interface-only
nexthops, each forming its own distinct nexthop group that must stay
healthy throughout.

The scenario is the field trigger of issue #23295 (e.g. networkd recreating
a WireGuard link, or `ip nexthop flush`): the kernel deletes a nexthop group
that zebra routes still point at, which also flushes those routes.  zebra
only learns about the nexthop-group delete:

    Kernel deleted a nexthop group with ID (...) that we are still using
    for a route, sending it back down

On an unfixed tree zebra re-pushes the nexthop groups but never re-drives
the dependent route entries (the nhe->re_head walk PR #18722 adds): the eBGP
ECMP routes stay out of the kernel FIB while zebra keeps reporting them
installed and bgpd keeps the peer nexthops valid.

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

# One victim and one control per address family: the victims are eBGP ECMP
# routes from r2 (the trigger's targets), the controls are static ECMP
# routes with interface-only nexthops (own distinct nexthop groups) that
# must stay healthy.
BGP_VICTIMS = ("10.88.8.0/24", "fd00:88::/64")
STATIC_CONTROLS = ("10.99.0.0/24", "fd00:99::/64")
ALL_ROUTES = BGP_VICTIMS + STATIC_CONTROLS
EXPECTED_MEMBERS = 2


def _is_ipv6(prefix):
    "True for an IPv6 prefix"
    return ":" in prefix


def _ip_cmd(prefix):
    "Family-aware ip(8) command"
    return "ip -6" if _is_ipv6(prefix) else "ip"


def _zebra_route_cmd(prefix):
    "Family-aware zebra route json command"
    if _is_ipv6(prefix):
        return "show ipv6 route {} json".format(prefix)
    return "show ip route {} json".format(prefix)


def _bgp_detail_cmd(prefix):
    "Family-aware bgpd route detail command"
    if _is_ipv6(prefix):
        return "show bgp ipv6 unicast {}".format(prefix)
    return "show bgp ipv4 unicast {}".format(prefix)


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
    kernel = router.cmd("{} route show {}".format(_ip_cmd(prefix), prefix))
    present = prefix in kernel
    match = re.search(r"nhid\s+(\d+)", kernel)
    nhid = match.group(1) if match else None
    if nhid is None:
        members, alive = [], 0
    else:
        members, alive = _kernel_group_members(router, nhid)
    try:
        path = json.loads(router.vtysh_cmd(_zebra_route_cmd(prefix))).get(prefix, [{}])[
            0
        ]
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
        return all(_healthy(_route_state(router, prefix)) for prefix in ALL_ROUTES)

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

    assert _wait_healthy(router, count=60), "baseline not healthy:\n{}".format(
        "\n".join(_line(prefix, _route_state(router, prefix)) for prefix in ALL_ROUTES)
    )
    logger.info(
        "baseline:\n{}".format(
            "\n".join(
                _line(prefix, _route_state(router, prefix)) for prefix in ALL_ROUTES
            )
        )
    )
    logger.info("show bgp nexthop:\n{}".format(router.vtysh_cmd("show bgp nexthop")))


def test_routes_reinstalled_after_kernel_group_delete():
    """
    The kernel deletes both victim routes' nexthop groups (the issue #23295
    event, both address families in one trigger).  A fixed tree re-drives
    the dependent routes; an unfixed tree strands the eBGP ECMP routes out
    of the kernel while zebra and bgpd keep reporting them installed, and
    the static control routes (own groups) stay healthy.
    """
    tgen = get_topogen()

    # Skip if previous fatal error condition is raised
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    router = tgen.gears["r1"]

    assert _wait_healthy(router, count=60), "baseline not healthy before the trigger"

    pre_states = {}
    for prefix in ALL_ROUTES:
        pre_states[prefix] = _route_state(router, prefix)
    logger.info(
        "pre-trigger:\n{}".format(
            "\n".join("  " + _line(prefix, pre_states[prefix]) for prefix in ALL_ROUTES)
        )
    )
    logger.info("pre-trigger kernel routes:\n{}".format(router.cmd("ip route show")))
    logger.info(
        "pre-trigger kernel ipv6 routes:\n{}".format(router.cmd("ip -6 route show"))
    )

    # The trigger: parse both victims' group ids and delete them in one
    # shell command (one kernel-side event, both address families), so the
    # ids cannot go stale in between.
    del_output = router.cmd(
        'nh4=$(ip route show {v4} | grep -om1 "nhid [0-9]*" | cut -d" " -f2);'
        ' nh6=$(ip -6 route show {v6} | grep -om1 "nhid [0-9]*" | cut -d" " -f2);'
        ' echo "deleting kernel v4 nexthop id $nh4, v6 nexthop id $nh6";'
        ' ip nexthop del id "$nh4" 2>&1; ip nexthop del id "$nh6" 2>&1'.format(
            v4=BGP_VICTIMS[0], v6=BGP_VICTIMS[1]
        )
    )
    logger.info(del_output)
    del_errors = [
        line
        for line in del_output.splitlines()
        if "deleting kernel v4 nexthop id" not in line
    ]
    assert del_errors == [], "ip nexthop del failed:\n{}\nroutes:\n{}\n{}".format(
        del_output,
        pre_states[BGP_VICTIMS[0]]["kernel"],
        pre_states[BGP_VICTIMS[1]]["kernel"],
    )

    if _wait_healthy(router, count=30):
        logger.info("routes recovered after the kernel NHG delete (fixed behaviour)")
        return

    # The reproduction: per-family verdicts plus the full evidence set.
    post_states = {}
    for prefix in ALL_ROUTES:
        post_states[prefix] = _route_state(router, prefix)

    verdicts = []
    for victim, control in zip(BGP_VICTIMS, STATIC_CONTROLS):
        verdicts.append(
            "=== {}: victim {} / control {} ===\n  {}\n  {}".format(
                "ipv6" if _is_ipv6(victim) else "ipv4",
                victim,
                control,
                _line(victim, post_states[victim]),
                _line(control, post_states[control]),
            )
        )
    msg = (
        "The eBGP ECMP routes were not re-installed after the kernel deleted "
        "their nexthop groups (FRR PR #18722 / issue #23295)\n"
        "pre-trigger:\n  {}\n  {}\n  {}\n  {}\n"
        "per-family verdicts:\n{}\n".format(
            _line(ALL_ROUTES[0], pre_states[ALL_ROUTES[0]]),
            _line(ALL_ROUTES[1], pre_states[ALL_ROUTES[1]]),
            _line(ALL_ROUTES[2], pre_states[ALL_ROUTES[2]]),
            _line(ALL_ROUTES[3], pre_states[ALL_ROUTES[3]]),
            "\n".join(verdicts),
        )
    )
    msg += "\n--- kernel: ip route (full) ---\n{}".format(router.cmd("ip route show"))
    msg += "\n--- kernel: ip -6 route (full) ---\n{}".format(
        router.cmd("ip -6 route show")
    )
    msg += "\n--- kernel: ip nexthop show ---\n{}".format(router.cmd("ip nexthop show"))
    for victim in BGP_VICTIMS:
        family = "ipv6" if _is_ipv6(victim) else "ipv4"
        msg += "\n--- kernel: {} ({} victim) ---\n{}".format(
            victim, family, post_states[victim]["kernel"]
        )
    for control in STATIC_CONTROLS:
        family = "ipv6" if _is_ipv6(control) else "ipv4"
        msg += "\n--- kernel: {} ({} control) ---\n{}".format(
            control, family, post_states[control]["kernel"]
        )
    for prefix in ALL_ROUTES:
        msg += "\n--- zebra: {} ---\n{}".format(
            prefix, json.dumps(post_states[prefix]["path"], indent=2)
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
    for victim in BGP_VICTIMS:
        msg += "\n--- bgpd: {} detail ---\n{}".format(
            victim, router.vtysh_cmd(_bgp_detail_cmd(victim))
        )
    msg += "\n--- relevant zebra log lines ---\n{}".format(_zebra_log_signature())
    assert False, msg
