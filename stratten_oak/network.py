"""Pure deny-by-default URL/peer policy. There is deliberately no HTTP client.

Inputs such as DNS answers are fixture data. A future fetch service must enforce
this policy against the actual connected peer, each redirect and subresource.
Passing these unit checks is not evidence of host firewall enforcement.
"""
from dataclasses import dataclass
import ipaddress
import re
from urllib.parse import urlsplit


class NetworkDenied(ValueError):
    pass


@dataclass(frozen=True)
class Rule:
    host: str
    path: str
    method: str = "GET"
    category: str = "independent_public"
    content_types: tuple[str, ...] = ("text/plain", "application/json")
    max_bytes: int = 65536


class NetworkPolicy:
    def __init__(self, rules=(), *, blocked_domains=()):
        self.rules = tuple(rules)
        self.blocked = tuple(blocked_domains)

    def check(self, url, *, method="GET", addresses=(), peer=None,
              content_type="text/plain", content_bytes=0, mode="offline"):
        if mode != "fixture-policy-test":
            raise NetworkDenied("NETWORK_DISABLED")
        if not isinstance(url, str) or len(url) > 2048 or re.search(r"[\x00-\x20\\]", url):
            raise NetworkDenied("URL_INVALID")
        try:
            parsed = urlsplit(url)
            host = parsed.hostname or ""
            port = parsed.port
        except ValueError as error:
            raise NetworkDenied("URL_INVALID") from error
        if parsed.scheme != "https" or parsed.username is not None or parsed.password is not None or port not in (None, 443):
            raise NetworkDenied("URL_AUTHORITY_DENIED")
        if parsed.fragment or parsed.query or "%" in parsed.netloc or not host.isascii():
            raise NetworkDenied("URL_AMBIGUOUS")
        if not re.fullmatch(r"[a-z0-9]+(?:[a-z0-9.-]*[a-z0-9])?", host) or ".." in host:
            raise NetworkDenied("HOST_INVALID")
        if host == "localhost" or host.endswith((".localhost", ".local", ".edu")):
            raise NetworkDenied("PROHIBITED_HOST")
        if any(host == domain or host.endswith("." + domain) for domain in self.blocked):
            raise NetworkDenied("PROHIBITED_HOST")
        # No wildcards, ambiguous normalization, query strings, percent paths or traversal.
        if "%" in parsed.path or "//" in parsed.path or any(p in (".", "..") for p in parsed.path.split("/")):
            raise NetworkDenied("PATH_AMBIGUOUS")
        matches = [r for r in self.rules if r.host == host and r.path == (parsed.path or "/") and r.method == method]
        if len(matches) != 1 or matches[0].category != "independent_public":
            raise NetworkDenied("DOMAIN_PATH_UNCLASSIFIED")
        rule = matches[0]
        if not addresses or peer is None:
            raise NetworkDenied("PEER_NOT_VERIFIED")
        verified = set()
        for value in (*addresses, peer):
            try:
                address = ipaddress.ip_address(value)
            except ValueError as error:
                raise NetworkDenied("ADDRESS_INVALID") from error
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
                raise NetworkDenied("MAPPED_ADDRESS_DENIED")
            if not address.is_global or address.is_multicast:
                raise NetworkDenied("NONPUBLIC_PEER")
            verified.add(str(address))
        if str(ipaddress.ip_address(peer)) not in {str(ipaddress.ip_address(a)) for a in addresses}:
            raise NetworkDenied("PEER_MISMATCH")
        if type(content_bytes) is not int or not 0 <= content_bytes <= rule.max_bytes:
            raise NetworkDenied("RESPONSE_SIZE_DENIED")
        if content_type not in rule.content_types:
            raise NetworkDenied("CONTENT_TYPE_DENIED")
        return {"host": host, "path": rule.path, "method": method, "fixture_only": True}

    def redirect(self, old_url, new_url, **kwargs):
        first = self.check(old_url, **kwargs)
        second = self.check(new_url, **kwargs)
        if first["host"] != second["host"]:
            raise NetworkDenied("CROSS_ORIGIN_REDIRECT_DENIED")
        return second
