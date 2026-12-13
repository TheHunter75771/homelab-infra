"""Filters for role family_map (docs/CONTRACTS.md §18)."""
import ipaddress
import json


def family_map_friends_lines(phones, friends, device):
    """Lines for `ocat --load=friends`: '<user>-<device> ["<user>/<device>", ...]', sorted by user.

    Every phone's list includes its own tuple (the app needs itself back). A friend that is
    not a declared phone, or a friends entry for an undeclared user, is an error (preflight shows the message).
    """
    users = [p["user"] for p in phones]
    known = set(users)
    for owner, names in (friends or {}).items():
        if owner not in known:
            raise ValueError("family_map_friends names %r, which is not in family_map_phones" % owner)
        for name in names:
            if name not in known:
                raise ValueError("family_map_friends[%r] names %r, which is not in family_map_phones" % (owner, name))
    lines = []
    for user in sorted(users):
        seen = sorted(set([user] + list((friends or {}).get(user, []))))
        value = json.dumps(["%s/%s" % (u, device) for u in seen], separators=(",", ":"))
        lines.append("%s-%s %s" % (user, device, value))
    return lines


def family_map_net_problems(subnet, gateway, hosts, container_range, pools, avoid):
    """Problems with the pinned network, [] when it fits role docker's plan (docs/CONTRACTS.md §18.2)."""
    out = []
    try:
        net = ipaddress.ip_network(subnet, strict=True)
    except ValueError as exc:
        return ["family_map_subnet %r is not a network: %s" % (subnet, exc)]
    if net.version != 4 or not 24 <= net.prefixlen <= 29:
        out.append("family_map_subnet must be an IPv4 /24 to /29")
    if container_range and not net.subnet_of(ipaddress.ip_network(container_range, strict=False)):
        out.append("%s is not inside docker_address_pools_container %s" % (net, container_range))
    for pool in pools or []:
        base = pool["base"] if isinstance(pool, dict) else pool
        if net.overlaps(ipaddress.ip_network(base, strict=False)):
            out.append("%s overlaps the Docker address pool %s" % (net, base))
    for other in avoid or []:
        if net.overlaps(ipaddress.ip_network(other, strict=False)):
            out.append("%s overlaps %s" % (net, other))
    addrs = [gateway] + list(hosts)
    usable = set(net.hosts())
    for a in addrs:
        try:
            ip = ipaddress.ip_address(a)
        except ValueError:
            out.append("%r is not an IPv4 address" % (a,))
            continue
        if ip not in usable:
            out.append("%s is not a usable host in %s" % (ip, net))
    if len(set(addrs)) != len(addrs):
        out.append("the gateway and the container addresses must all differ")
    return out


def family_map_network_overlaps(subnet, lines, own_name):
    """Names of existing Docker networks (from 'name subnet subnet ...' lines) whose subnets overlap `subnet`."""
    net = ipaddress.ip_network(subnet, strict=False)
    hits = []
    for line in lines:
        parts = line.split()
        if not parts or parts[0] == own_name:
            continue
        for sub in parts[1:]:
            try:
                if net.overlaps(ipaddress.ip_network(sub, strict=False)):
                    hits.append("%s (%s)" % (parts[0], sub))
            except ValueError:
                continue
    return hits


class FilterModule:
    def filters(self):
        return {
            "family_map_friends_lines": family_map_friends_lines,
            "family_map_net_problems": family_map_net_problems,
            "family_map_network_overlaps": family_map_network_overlaps,
        }
