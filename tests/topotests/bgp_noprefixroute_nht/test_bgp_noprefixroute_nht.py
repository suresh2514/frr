#!/usr/bin/env python
# SPDX-License-Identifier: ISC

# Copyright (c) 2026 by
# Suresh Kumar <surkumar@redhat.com>

"""
test_bgp_noprefixroute_nht.py: single-hop eBGP nexthop stuck unresolved when
the peer's subnet route is a kernel route for a noprefixroute address.

    r1 (AS 100)                                      r2 (AS 200)
    r1-eth0 192.1.12.1/24  --------------------  192.1.12.2/24  r2-eth0
            fd00:976a:14ef:efc6::2b/127          fd00:976a:14ef:efc6::2a/127
    r1-eth1 192.1.13.1/24  --------------------  192.1.13.2/24  r2-eth1
            fd00:976a:14ef:efc6::31/127          fd00:976a:14ef:efc6::30/127

r1 gets its addresses from NetworkManager, so they are not in its frr.conf;
the test adds them to the kernel itself, as NetworkManager does.  r2 has
them in its frr.conf.

This is the topology of the customer reproducer (unk-noprefixroute-repro.sh).
The condition under test is:

  1. the subnet route of the peer exists in the kernel with "proto kernel"
     (NetworkManager installs it, the kernel does not own a connected route
     for it), and
  2. r1's address in that subnet was added with "noprefixroute".

zebra keeps such a route as ZEBRA_ROUTE_KERNEL, and the single-hop eBGP
nexthop check only accepts CONNECT/STATIC/NHRP routes (zebra_rnh.c,
ZEBRA_NHT_CONNECTED).  bgpd therefore marks the peer nexthop invalid with
"Must be Connected", the default route learned over that peer is not
installed, while the session itself stays up because TCP works.

The tests assert the fixed behaviour: zebra reclassifies the kernel route as
connected when the noprefixroute address arrives, the nexthop resolves and
the default route is installed over both links.

On an unpatched tree test_route_before_address_dual_stack fails, and that
failure is the reproduction.  The route-first ordering is the deterministic
one on current
master, where zebra never revisits a kernel route that arrived before the
address (issue #23725, fixed by the zebra reclassification in PR #23791).
The address-first ordering is the one the customer script uses and it only
reproduces on releases that predate the address-first reclassification
(e.g. frr-10.4.3).

"""

import json
import os
import sys
import time
from functools import partial

import pytest

CWD = os.path.dirname(os.path.realpath(__file__))
sys.path.append(os.path.join(CWD, "../"))

# pylint: disable=C0413
from lib import topotest
from lib.topogen import Topogen, TopoRouter, get_topogen
from lib.topolog import logger

pytestmark = [pytest.mark.bgpd]

R1_LINK1 = "r1-eth0"
R1_LINK2 = "r1-eth1"

V4_PEER_LINK1 = "192.1.12.2"
V4_PEER_LINK2 = "192.1.13.2"
V6_PEER_LINK1 = "fd00:976a:14ef:efc6::2a"
V6_PEER_LINK2 = "fd00:976a:14ef:efc6::30"

V4_ADDR_LINK1 = "192.1.12.1/24"
V6_ADDR_LINK1 = "fd00:976a:14ef:efc6::2b/127"
V4_ADDR_LINK2 = "192.1.13.1/24"
V6_ADDR_LINK2 = "fd00:976a:14ef:efc6::31/127"

V4_PREFIX_LINK2 = "192.1.13.0/24"
V6_PREFIX_LINK2 = "fd00:976a:14ef:efc6::30/127"

METRIC = 100

LINK1_PEERS = (V4_PEER_LINK1, V6_PEER_LINK1)
ALL_PEERS = (V4_PEER_LINK1, V4_PEER_LINK2, V6_PEER_LINK1, V6_PEER_LINK2)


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

    # The customer's r1 has no addresses in its FRR configuration: they are
    # configured by NetworkManager in the kernel.  Add them before bgpd starts
    # so that the update-source statements in frr.conf are usable at startup.
    # Router.startRouter() flushes kernel addresses unless skip_remove_ips is
    # set, so mark r1 as managing its own addresses.
    r1 = tgen.gears["r1"]
    r1.net.skip_remove_ips = True
    for cmd in (
        "ip addr add {} dev {}".format(V4_ADDR_LINK1, R1_LINK1),
        "ip addr add {} dev {}".format(V4_ADDR_LINK2, R1_LINK2),
        "ip -6 addr add {} dev {} nodad".format(V6_ADDR_LINK1, R1_LINK1),
        "ip -6 addr add {} dev {} nodad".format(V6_ADDR_LINK2, R1_LINK2),
    ):
        r1.cmd_raises(cmd)

    for name in ("r1", "r2"):
        tgen.gears[name].load_frr_config(
            os.path.join(CWD, name, "frr.conf"),
            [
                (TopoRouter.RD_ZEBRA, None),
                (TopoRouter.RD_MGMTD, None),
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


def _family(peer):
    "Return the address family key used by 'show bgp nexthop json'"
    return "ipv6" if ":" in peer else "ipv4"


def _ip(peer):
    "Return the ip(8) command for the family of peer"
    return "ip -6" if ":" in peer else "ip"


def _peer_iface(peer):
    "Return the r1 interface the peer is reachable over"
    return R1_LINK1 if peer in LINK1_PEERS else R1_LINK2


def _link2_address(family):
    return V6_ADDR_LINK2 if family == "ipv6" else V4_ADDR_LINK2


def _link2_prefix(family):
    return V6_PREFIX_LINK2 if family == "ipv6" else V4_PREFIX_LINK2


def _link2_peer(family):
    return V6_PEER_LINK2 if family == "ipv6" else V4_PEER_LINK2


def _default_route(family):
    return "::/0" if family == "ipv6" else "0.0.0.0/0"


def _show_route(prefix):
    "Return the zebra 'show route' command for prefix, family aware."
    if ":" in prefix:
        return "show ipv6 route {}".format(prefix)
    return "show ip route {}".format(prefix)


def _show_bgp(prefix):
    "Return the bgpd 'show bgp' command for prefix, family aware."
    if ":" in prefix:
        return "show bgp ipv6 unicast {}".format(prefix)
    return "show bgp ipv4 unicast {}".format(prefix)


def _wait_until(check, message, diagnostics=None):
    """Run check() until it returns None; fail with diagnostics otherwise."""
    _, result = topotest.run_and_expect(check, None, count=30, wait=1)
    if result is None:
        return
    assert False, "{}\nlast error: {}\n{}".format(
        message, result, diagnostics() if diagnostics else ""
    )


def _diag(router, peer):
    "Everything the reproducer asks a human to check, for failure messages."
    family = _family(peer)
    ip = _ip(peer)
    iface = _peer_iface(peer)
    default = _default_route(family)
    route_cmd = _show_route(default)
    bgp_cmd = _show_bgp(default)
    nht = "show ipv6 nht" if family == "ipv6" else "show ip nht"
    return (
        "\n--- kernel addresses on {iface} ---\n{addrs}"
        "\n--- kernel routes on {iface} ---\n{routes}"
        "\n--- zebra '{nht} {peer}' ---\n{zebra_nht}"
        "\n--- bgpd 'show bgp nexthop {peer} json' ---\n{bgp_nht}"
        "\n--- zebra '{route_cmd}' ---\n{zebra_route}"
        "\n--- bgpd '{bgp_cmd}' ---\n{bgp_route}"
        "\n--- bgpd 'show bgp summary' ---\n{summary}\n"
    ).format(
        iface=iface,
        addrs=router.cmd("{} addr show dev {}".format(ip, iface)).strip(),
        routes=router.cmd("{} route show dev {}".format(ip, iface)).strip(),
        nht=nht,
        peer=peer,
        zebra_nht=router.vtysh_cmd("{} {}".format(nht, peer)).strip(),
        bgp_nht=router.vtysh_cmd("show bgp nexthop {} json".format(peer)).strip(),
        route_cmd=route_cmd,
        zebra_route=router.vtysh_cmd(route_cmd).strip(),
        bgp_cmd=bgp_cmd,
        bgp_route=router.vtysh_cmd(bgp_cmd).strip(),
        summary=router.vtysh_cmd("show bgp summary").strip(),
    )


def _nexthop_state(router, peer):
    "Return bgpd's nexthop cache entry for peer, empty when it has none"
    try:
        output = json.loads(router.vtysh_cmd("show bgp nexthop {} json".format(peer)))
    except (json.JSONDecodeError, TypeError):
        return {}
    return output.get(_family(peer), {}).get(peer, {})


def _check_session(router, peer):
    try:
        output = json.loads(router.vtysh_cmd("show bgp neighbor {} json".format(peer)))
    except (json.JSONDecodeError, TypeError) as err:
        return "failed to parse the state of peer {}: {}".format(peer, err)
    if output.get(peer, {}).get("bgpState") != "Established":
        return "session with {} is not Established".format(peer)
    return None


def _check_nexthop(router, peer):
    state = _nexthop_state(router, peer)
    if state.get("valid") is not True:
        return "nexthop {} is not valid: {}".format(peer, state)
    return None


def _check_zebra_address(router, ifname, address):
    try:
        output = json.loads(router.vtysh_cmd("show interface {} json".format(ifname)))
    except (json.JSONDecodeError, TypeError) as err:
        return "failed to parse interface {}: {}".format(ifname, err)
    addresses = [
        entry.get("address") for entry in output.get(ifname, {}).get("ipAddresses", [])
    ]
    if address not in addresses:
        return "zebra does not have {} on {}: {}".format(address, ifname, addresses)
    return None


def _check_prefix_absent(router, prefix):
    try:
        output = json.loads(router.vtysh_cmd(_show_route(prefix) + " json"))
    except (json.JSONDecodeError, TypeError) as err:
        return "failed to parse the routes for {}: {}".format(prefix, err)
    if output:
        return "zebra still has {}: {}".format(prefix, output)
    return None


def _installed_nexthops(router, prefix):
    "Return the gateway addresses of the installed nexthops of prefix."
    try:
        output = json.loads(router.vtysh_cmd(_show_route(prefix) + " json"))
    except (json.JSONDecodeError, TypeError):
        return []
    gateways = []
    for entry in output.get(prefix, []):
        if not entry.get("installed"):
            continue
        for nexthop in entry.get("nexthops", []):
            if nexthop.get("ip"):
                gateways.append(nexthop["ip"])
    return gateways


def _check_installed_over(router, prefix, peer):
    "The installed route for prefix must have a path over peer."
    installed = _installed_nexthops(router, prefix)
    if peer not in installed:
        return "{} is not installed over {}; installed nexthops: {}".format(
            prefix, peer, installed
        )
    return None


def _zebra_protocols(router, prefix):
    "Return the protocols zebra has for prefix, e.g. ['kernel']."
    try:
        output = json.loads(router.vtysh_cmd(_show_route(prefix) + " json"))
    except (json.JSONDecodeError, TypeError):
        return []
    return [entry.get("protocol") for entry in output.get(prefix, [])]


def _check_zebra_has_prefix(router, prefix):
    protocols = _zebra_protocols(router, prefix)
    if not protocols:
        return "zebra has no route for {}".format(prefix)
    return None


def _log_state(router, title):
    """Write the routing state to the topotest log, so the run record shows
    the healthy ECMP state and the post-trigger state side by side."""
    logger.info("%s: kernel IPv4 routes\n%s", title, router.cmd("ip route"))
    logger.info("%s: kernel IPv6 routes\n%s", title, router.cmd("ip -6 route"))
    logger.info(
        "%s: zebra default routes\n%s\n%s",
        title,
        router.vtysh_cmd("show ip route 0.0.0.0/0"),
        router.vtysh_cmd("show ipv6 route ::/0"),
    )
    logger.info("%s: show bgp nexthop\n%s", title, router.vtysh_cmd("show bgp nexthop"))


def _family_is_clean(router, family):
    "True when link2 has a normal, non noprefixroute address for family."
    ip = "ip -6" if family == "ipv6" else "ip"
    address = _link2_address(family)
    output = router.cmd("{} -o addr show dev {}".format(ip, R1_LINK2))
    matching = [line for line in output.splitlines() if address in line]
    return bool(matching) and "noprefixroute" not in matching[0]


def _restore_link2(router):
    "Put link2 back into the clean state where the address owns its route."
    changed = False
    for family in ("ipv4", "ipv6"):
        if _family_is_clean(router, family):
            continue
        ip = "ip -6" if family == "ipv6" else "ip"
        address = _link2_address(family)
        prefix = _link2_prefix(family)
        nodad = " nodad" if family == "ipv6" else ""
        for cmd in (
            "{} route del {} dev {} 2>/dev/null || true".format(ip, prefix, R1_LINK2),
            "{} route del {} dev {} proto kernel metric {} 2>/dev/null || true".format(
                ip, prefix, R1_LINK2, METRIC
            ),
            "{} addr del {} dev {} 2>/dev/null || true".format(ip, address, R1_LINK2),
            "{} addr add {} dev {}{}".format(ip, address, R1_LINK2, nodad),
        ):
            router.cmd(cmd)
        changed = True
    if changed:
        router.vtysh_cmd("clear bgp *")


def _wait_for_ecmp(router):
    "Both default routes must be installed over both links before we break one."
    for prefix, peers in (
        ("0.0.0.0/0", (V4_PEER_LINK1, V4_PEER_LINK2)),
        ("::/0", (V6_PEER_LINK1, V6_PEER_LINK2)),
    ):
        for peer in peers:
            _wait_until(
                partial(_check_installed_over, router, prefix, peer),
                "{} is not installed over {} before the reproducer".format(
                    prefix, peer
                ),
                partial(_diag, router, peer),
            )


def _assert_kernel_condition(router, family):
    "Check the two preconditions the customer script asks a human to verify."
    ip = "ip -6" if family == "ipv6" else "ip"
    address = _link2_address(family)
    prefix = _link2_prefix(family)

    addresses = router.cmd("{} -o addr show dev {}".format(ip, R1_LINK2))
    matching = [line for line in addresses.splitlines() if address in line]
    assert matching, "{} is not on {}:\n{}".format(address, R1_LINK2, addresses)
    assert "noprefixroute" in matching[0], (
        "{} is not configured with noprefixroute, the reproducer would be "
        "meaningless:\n{}".format(address, matching[0])
    )

    routes = router.cmd("{} route show {} dev {}".format(ip, prefix, R1_LINK2))
    assert "proto kernel" in routes, (
        "{} is not a proto kernel route on {}, the reproducer would be "
        "meaningless:\n{}".format(prefix, R1_LINK2, routes)
    )


def _break_link2(router, family, route_first):
    """Reproduce the customer condition on r1's second link.

    The address is replaced by a noprefixroute one and the subnet route is
    installed as a kernel (proto kernel) route, the way NetworkManager does.
    With route_first the kernel route is installed before the address, which
    is the ordering that is still broken on current master.
    """
    ip = "ip -6" if family == "ipv6" else "ip"
    address = _link2_address(family)
    prefix = _link2_prefix(family)
    nodad = " nodad" if family == "ipv6" else ""

    # Remove whatever a previous test or NetworkManager left behind.  Deleting
    # the last address makes zebra flush kernel routes on the interface, so
    # wait until zebra has forgotten the prefix before installing our own.
    for cmd in (
        "{} route del {} dev {} 2>/dev/null || true".format(ip, prefix, R1_LINK2),
        "{} route del {} dev {} proto kernel metric {} 2>/dev/null || true".format(
            ip, prefix, R1_LINK2, METRIC
        ),
        "{} addr del {} dev {} 2>/dev/null || true".format(ip, address, R1_LINK2),
    ):
        router.cmd(cmd)
    _wait_until(
        partial(_check_prefix_absent, router, prefix),
        "zebra did not remove {} after the address was deleted".format(prefix),
        partial(_diag, router, _link2_peer(family)),
    )

    if route_first:
        router.cmd_raises(
            "{} route add {} dev {} proto kernel metric {}".format(
                ip, prefix, R1_LINK2, METRIC
            )
        )
        router.cmd_raises(
            "{} addr add {} dev {}{} noprefixroute".format(ip, address, R1_LINK2, nodad)
        )
    else:
        router.cmd_raises(
            "{} addr add {} dev {}{} noprefixroute".format(ip, address, R1_LINK2, nodad)
        )
        router.cmd_raises(
            "{} route add {} dev {} proto kernel metric {}".format(
                ip, prefix, R1_LINK2, METRIC
            )
        )


def _run_case(router, family, route_first):
    """Set up the reproducer and assert that the peer nexthop resolves."""
    peer = _link2_peer(family)
    default = _default_route(family)
    diag = partial(_diag, router, peer)

    # Start from the clean topology, put the healthy ECMP state in the log,
    # let it settle, and only then trip the noprefixroute condition.
    _restore_link2(router)
    _wait_for_ecmp(router)
    _log_state(router, "before the reproducer ({})".format(family))
    time.sleep(5)

    _break_link2(router, family, route_first)
    _assert_kernel_condition(router, family)

    prefix = _link2_prefix(family)
    _wait_until(
        partial(_check_zebra_has_prefix, router, prefix),
        "zebra did not install the kernel route for {}".format(prefix),
        diag,
    )
    # bgpd can only reconnect once zebra knows the address again.
    _wait_until(
        partial(_check_zebra_address, router, R1_LINK2, _link2_address(family)),
        "zebra did not learn {} on {}".format(_link2_address(family), R1_LINK2),
        diag,
    )

    _log_state(router, "after the reproducer setup ({})".format(family))
    logger.info(
        "reproducer active for %s: kernel address has noprefixroute and the "
        "subnet route is proto kernel; zebra protocol(s) %s "
        "(kernel => the issue can trigger, connected => this build already "
        "reclassifies the route)",
        prefix,
        _zebra_protocols(router, prefix),
    )

    # Force a fresh nexthop registration on the peer, as the script does with
    # 'clear bgp *'.  The session comes back over the kernel route, so TCP
    # works even when the nexthop does not resolve.
    router.vtysh_cmd("clear bgp {}".format(peer))
    _wait_until(
        partial(_check_session, router, peer),
        "session with {} did not come back".format(peer),
        diag,
    )
    _wait_until(
        partial(_check_nexthop, router, peer),
        "nexthop {} is unresolved although the kernel has {} on {}".format(
            peer, _link2_prefix(family), R1_LINK2
        ),
        diag,
    )

    _wait_until(
        partial(_check_installed_over, router, default, peer),
        "default route {} has no path over {}: the nexthop resolved but the "
        "route was not installed".format(default, peer),
        diag,
    )


#####################################################
##
##   Tests starting
##
#####################################################


def test_baseline_sessions_and_nexthops():
    "Both links come up and every single-hop peer nexthop resolves"

    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    router = tgen.gears["r1"]

    # The addresses on r1 are added to the kernel before the daemons start.
    # Make sure the framework did not flush them (Router.skip_remove_ips).
    for ifname, address, peer in (
        (R1_LINK1, V4_ADDR_LINK1, V4_PEER_LINK1),
        (R1_LINK1, V6_ADDR_LINK1, V6_PEER_LINK1),
        (R1_LINK2, V4_ADDR_LINK2, V4_PEER_LINK2),
        (R1_LINK2, V6_ADDR_LINK2, V6_PEER_LINK2),
    ):
        _wait_until(
            partial(_check_zebra_address, router, ifname, address),
            "zebra did not learn {} on {}".format(address, ifname),
            partial(_diag, router, peer),
        )

    for peer in ALL_PEERS:
        _wait_until(
            partial(_check_session, router, peer),
            "session with {} did not reach Established".format(peer),
            partial(_diag, router, peer),
        )
        _wait_until(
            partial(_check_nexthop, router, peer),
            "nexthop {} did not resolve on the clean topology".format(peer),
            partial(_diag, router, peer),
        )

    for default, peers in (
        ("0.0.0.0/0", (V4_PEER_LINK1, V4_PEER_LINK2)),
        ("::/0", (V6_PEER_LINK1, V6_PEER_LINK2)),
    ):
        for peer in peers:
            _wait_until(
                partial(_check_installed_over, router, default, peer),
                "default route {} is not installed over {} on the clean "
                "topology".format(default, peer),
                partial(_diag, router, peer),
            )

    _log_state(router, "clean topology")


def test_route_before_address_dual_stack():
    """Kernel routes that came before their noprefixroute addresses resolve.

    Deterministic reproducer on current master, both address families in
    one test with per-family verdicts like the customer script
    (unk-noprefixroute-repro.sh): zebra never revisits a kernel route that
    arrived before the noprefixroute address, so the route stays KERNEL and
    the single-hop eBGP connected check rejects it.
    """

    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    router = tgen.gears["r1"]

    failures = []
    for family in ("ipv4", "ipv6"):
        try:
            _run_case(router, family, route_first=True)
        except AssertionError as err:
            failures.append(
                "=== route-before-address ({}): REPRODUCED ===\n{}".format(family, err)
            )
    assert failures == [], (
        "route-before-address: the single-hop eBGP nexthop check rejected "
        "the kernel route (issue #23725, fixed by the zebra reclassification "
        "in PR #23791); per-family verdicts:\n\n" + "\n\n".join(failures)
    )


def test_address_before_route_dual_stack():
    """The ordering used by the customer script: address, then kernel route.

    On current master zebra reclassifies this route as connected when it is
    added, so this case only reproduces on releases that predate that
    behaviour (e.g. frr-10.4.3).  It stays as coverage for those builds.
    """

    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    router = tgen.gears["r1"]
    _run_case(router, "ipv4", route_first=False)
    _run_case(router, "ipv6", route_first=False)


if __name__ == "__main__":
    args = ["-s"] + sys.argv[1:]
    sys.exit(pytest.main(args))
