# bgp_nhg_kernel_delete

Deterministic reproducer for the kernel nexthop-group (NHG) defect
discussed in FRR [PR #18722] and [issue #23295]: when the kernel deletes
the nexthop group that zebra routes still use (e.g. networkd recreating a
WireGuard link, `ip nexthop flush`, or an operator's
`ip nexthop del id <group>`), the kernel flushes every route referencing
the group and notifies zebra only about the nexthop-group delete.  zebra
re-pushes the group ("Kernel deleted a nexthop group ... that we are
still using for a route, sending it back down") but on an unfixed tree it
never re-drives the dependent route entries, so the routes stay out of
the kernel FIB while zebra reports them installed and bgpd keeps the peer
nexthops valid — until FRR is restarted.

## Topology

    r1 (AS 100)                                      r2 (AS 200)
    r1-eth0 10.10.1.1/24  -------- sw1 --------  10.10.1.2/24  r2-eth0
    r1-eth1 10.10.2.1/24  -------- sw2 --------  10.10.2.2/24  r2-eth1

- r2 announces `10.88.8.0/24` over both eBGP sessions → r1 holds a 2-way
  eBGP ECMP route: one kernel nexthop group of the two peer gateways
  (the trigger's victim).
- r1 carries a static ECMP control route `10.99.0.0/24` with interface-only
  nexthops, which forms its own distinct nexthop group and must stay
  healthy throughout.

## Tests

| Test | Expectation on unfixed tree | On fixed tree |
| --- | --- | --- |
| `test_baseline_ecmp` | pass | pass |
| `test_routes_reinstalled_after_kernel_group_delete` | **fail = the reproduction** (BGP route gone from the kernel while zebra/bgpd claim it installed; control route healthy) | pass within seconds of the trigger |

The failure dumps the full evidence set: pre/post state lines, kernel
`ip route` / `ip -6 route` / `ip nexthop show`, per-route kernel and zebra
json views, `show nexthop-group rib`, `show bgp nexthop`, `show bgp
summary`, the BGP route detail, and the signature lines from the zebra log.

The trigger is deterministic (no race): `ip nexthop del id <group>` removes
the group and every route referencing it at command time.  The racy
member-shrink variant (kernel group holding fewer members than zebra) is
NOT covered here; see the all_protocol_startup / bgp_ecmp_topo1 flap tests
for that.

## Run

```
sudo pytest -s -v tests/topotests/bgp_nhg_kernel_delete/test_bgp_nhg_kernel_delete.py
```

Logs land in
`/tmp/topotests/bgp_nhg_kernel_delete.test_bgp_nhg_kernel_delete/`.

[PR #18722]: https://github.com/FRRouting/frr/pull/18722
[issue #23295]: https://github.com/FRRouting/frr/issues/23295
