# bgp_noprefixroute_nht

Topotest for the customer condition behind
[issue #23725](https://github.com/FRRouting/frr/issues/23725) and the fix in
[PR #23791](https://github.com/FRRouting/frr/pull/23791): a single-hop eBGP
peer nexthop stays invalid (`resolved prefix UNK`, flags `0x8e`) when the
peer's subnet route is a kernel route for a `noprefixroute` address.

It is the topotest form of `unk-noprefixroute-repro.sh` (case 04493845 /
JIRA 242817, "routes not added back after link flap").

## Topology

```
r1 (AS 100)                                      r2 (AS 200)
r1-eth0 192.1.12.1/24  --------------------  192.1.12.2/24  r2-eth0
        fd00:976a:14ef:efc6::2b/127          fd00:976a:14ef:efc6::2a/127
r1-eth1 192.1.13.1/24  --------------------  192.1.13.2/24  r2-eth1
        fd00:976a:14ef:efc6::31/127          fd00:976a:14ef:efc6::30/127
```

r2 has its addresses in `frr.conf`. r1 does not: in the customer setup
NetworkManager configures them in the kernel, so the test adds them there.

## What is exercised

The test recreates the customer state on r1's second link:

1. the address is added with `noprefixroute`, so zebra does not install a
   connected route for it (`zebra/connected.c`),
2. the subnet route is installed as `proto kernel` with a metric, the way
   NetworkManager installs it.

zebra keeps that route as `ZEBRA_ROUTE_KERNEL`, and the single-hop eBGP
nexthop check only accepts `CONNECT`/`STATIC`/`NHRP` routes
(`zebra/zebra_rnh.c`, `ZEBRA_NHT_CONNECTED`). bgpd therefore reports the peer
as `invalid ... Must be Connected`, and the default route learned over that
peer is not installed, even though the session is Established because TCP
works over the kernel route.

Orderings covered:

| test | ordering | behaviour on current master |
| --- | --- | --- |
| `test_route_before_address_dual_stack` | kernel route, then address (both families, per-family verdicts) | broken (issue #23725) |
| `test_address_before_route_dual_stack` | address, then kernel route | works since d528c02; broken on frr-10.4.3 |

On an unpatched tree `test_route_before_address_dual_stack` fails with a
per-family verdict. With the
zebra reclassification from PR #23791 the kernel route is turned into a
connected route when the `noprefixroute` address arrives, the nexthop
resolves and the default route is installed over both links.

Failures print the same checklist the shell script asks a human to check:
the kernel address flags (`noprefixroute`), the kernel route proto
(`proto kernel`), `show ip nht`, `show bgp nexthop`, the zebra and bgpd views
of the default route, and `show bgp summary`.

## Running

From a built FRR tree, as root:

```bash
sudo pytest -s tests/topotests/bgp_noprefixroute_nht/test_bgp_noprefixroute_nht.py
```

or, for a single case:

```bash
sudo pytest -s tests/topotests/bgp_noprefixroute_nht/test_bgp_noprefixroute_nht.py \
    -k route_before_address_dual_stack
```

## What the log shows

Every reproducer case records the state twice, with a 5 second settle between
them, so the log shows the healthy ECMP state and the triggered state next to
each other:

1. `before the reproducer (<family>)` — kernel `ip route` and `ip -6 route`,
   the zebra default routes (both ECMP nexthops), and `show bgp nexthop`
2. 5 second pause
3. the noprefixroute address and the proto kernel route are installed, then
   `after the reproducer setup (<family>)` with the same commands, plus
   `reproducer active for <prefix>: ... zebra protocol(s) [...]`

`zebra protocol(s) ['kernel']` means the route stayed a kernel route and the
issue can trigger on this build. `['connected']` means the build already
reclassifies the route and this test cannot reproduce #23725 on it.

## Notes

- Linux only: `noprefixroute` and `proto kernel` routes are Linux features;
  there is no FreeBSD variant.
- The test uses the in-tree topotest lib as is; it does not depend on the
  `create_route_in_kernel()` helpers added by PR #23791.
- The session reconnects are forced with `clear bgp <peer>` because bgpd's
  default connect-retry timer is 30 s.
