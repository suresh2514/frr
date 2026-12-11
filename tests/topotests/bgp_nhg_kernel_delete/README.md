# bgp_nhg_kernel_delete

Deterministic reproducer for the kernel nexthop-group (NHG) defect
discussed in FRR [PR #18722] and [issue #23295]: when the kernel deletes
the nexthop groups that zebra routes still use (e.g. networkd recreating
a WireGuard link, `ip nexthop flush`, or an operator's
`ip nexthop del id <group>`), the kernel flushes every route referencing
the groups and notifies zebra only about the nexthop-group deletes.
zebra re-pushes the groups ("Kernel deleted a nexthop group ... that we
are still using for a route, sending it back down") but on an unfixed
tree it never re-drives the dependent route entries, so the routes stay
out of the kernel FIB while zebra reports them installed and bgpd keeps
the peer nexthops valid — until FRR is restarted.

## Topology

    r1 (AS 100)                                      r2 (AS 200)
    r1-eth0 10.10.1.1/24     -------- sw1 ------   10.10.1.2/24  r2-eth0
            fd00:1::1/64                           fd00:1::2/64
    r1-eth1 10.10.2.1/24     -------- sw2 ------   10.10.2.2/24  r2-eth1
            fd00:2::1/64                           fd00:2::2/64

- r2 announces `10.88.8.0/24` and `fd00:88::/64` over its eBGP sessions →
  r1 holds one 2-way eBGP ECMP route per family: one kernel nexthop group
  of the two peer gateways per family (the trigger's victims).
- r1 carries static ECMP control routes `10.99.0.0/24` and `fd00:99::/64`
  with interface-only nexthops, each forming its own distinct nexthop
  group that must stay healthy throughout.

## Tests

| Test | Expectation on unfixed tree | On fixed tree |
| --- | --- | --- |
| `test_baseline_ecmp` | pass | pass |
| `test_routes_reinstalled_after_kernel_group_delete` | **fail = the reproduction**: both victims gone from the kernel while zebra/bgpd claim them installed; both controls healthy. The failure message carries a per-family verdict. | pass within seconds of the trigger |

The trigger deletes both victims' kernel nexthop groups in one command
(the issue #23295 event, both families at once). The failure dumps the full
evidence set: pre/post state lines, per-family verdicts, kernel
`ip route` / `ip -6 route` / `ip nexthop show`, per-route kernel and zebra
json views, `show nexthop-group rib`, `show bgp nexthop`, `show bgp
summary`, both BGP route details, and the signature lines from the zebra
log.

The trigger is deterministic (no race): `ip nexthop del id <group>` removes
each group and every route referencing it at command time.  The racy
member-shrink variant (kernel group holding fewer members than zebra) is
NOT covered here; see the all_protocol_startup / bgp_ecmp_topo1 flap tests
for that.

## Confirming the reproduced state live

With `--pause-at-end` (or an nsenter into r1's namespace), the reproduced
state is three commands:

```bash
vtysh -c 'show ip route 10.88.8.0/24'          # zebra HAS the route: B>* … (36), Installed, 2 fib nexthops
vtysh -c 'show bgp ipv4 unicast 10.88.8.0/24'  # bgpd HAS it: 2 paths, valid, external, multipath, best
ip route show 10.88.8.0/24                     # kernel does NOT (empty)
```

`show bgp nexthop` completes the picture: the victims' gateways are listed
and `valid` (that command shows bgpd's gateway cache, never routes).
Everything *around* the routes was repaired — `ip nexthop show` lists the
groups re-created with `proto zebra`, and all NHT registrations were
re-validated to bgpd at trigger time.  The single missing action is the
FIB re-write of the routes themselves.  Precise bug statement:

> zebra/bgpd have the routes (installed, `fib` nexthops, valid nexthop
> cache) and the kernel lost them when their nexthop group was deleted,
> but the routes are never re-written to the kernel: the kernel-side
> flush is invisible to the RIB (no nexthop→route back-walk), so the
> entries sit forever marked installed while the FIB has nothing.

## Run

```
sudo pytest -s -v tests/topotests/bgp_nhg_kernel_delete/test_bgp_nhg_kernel_delete.py
```

Logs land in
`/tmp/topotests/bgp_nhg_kernel_delete.test_bgp_nhg_kernel_delete/`.

[PR #18722]: https://github.com/FRRouting/frr/pull/18722
[issue #23295]: https://github.com/FRRouting/frr/issues/23295
