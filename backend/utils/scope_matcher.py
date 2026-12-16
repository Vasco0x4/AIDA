"""
Scope matching for the out-of-scope alert: pure functions, no I/O.

AIDA only warns (it never blocks): when an ACTIVE tool of the agent (nmap,
sqlmap, ffuf...) targets a host outside the assessment's scope, the user gets a
notice and the agent a reminder. So these helpers lean lenient: when a target
cannot be read with confidence, it is ignored rather than reported.

    scope = build_scope(scope_text, target_domains, ip_scopes)
    for tool, target in active_targets("nmap -sV 198.51.100.7"):
        if not in_scope(target, scope): ...

A scope entry is a domain (it covers its subdomains), a wildcard (*.example.com,
read as example.com), an IP, a CIDR, an IP range (203.0.113.10-20 or
203.0.113.10-203.0.113.20) or a URL (its host). The free-text scope is searched
for such entries; anything else in it is ignored.
"""
from __future__ import annotations

import ipaddress
import re
import shlex
from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Tuple, Union
from urllib.parse import urlsplit

IPNetwork = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]

# Tools that send traffic at a target on their own. Passive ones (curl, wget,
# dig, whois, git, pip...) never raise the alert.
ACTIVE_TOOLS = frozenset({
    "nmap", "masscan", "rustscan", "naabu", "zmap",
    "sqlmap", "ffuf", "gobuster", "feroxbuster", "dirsearch", "dirb", "wfuzz",
    "nuclei", "nikto", "hydra", "wpscan",
})

# Run another command: skip them (and their own options) to find the tool.
_WRAPPERS = frozenset({
    "sudo", "env", "timeout", "nice", "nohup", "time", "stdbuf", "unbuffer",
    "proxychains", "proxychains4", "torsocks", "exec", "command", "xargs",
})
_SHELLS = frozenset({"sh", "bash", "zsh", "dash"})
_PYTHONS = re.compile(r"^python[0-9.]*$")

# Options whose value is never the target (proxy, DNS server, output, wordlist,
# ports, headers...): their value is skipped.
_VALUE_NOT_TARGET = frozenset({
    "-o", "-oN", "-oX", "-oG", "-oA", "-oS", "-oJ", "--output", "--output-file", "-of",
    "-iL", "-l", "-L", "-w", "-W", "-P", "-p", "-C", "--wordlist", "--list",
    "-x", "-proxy", "--proxy", "--proxy-url", "--proxies", "-replay-proxy", "--replay-proxy",
    "--dns-servers", "-dns-servers", "--resolvers", "-resolvers",
    "-H", "--header", "-header", "--user-agent", "--referer", "-b", "--cookie",
    "-S", "-D", "-e", "--script-args", "--exclude", "--excludefile", "-t", "--templates",
})
_REDIRECTS = frozenset({">", ">>", "<", ">&", "&>", ">|", "<<", "<<<", "2>", "&>>"})
_SEPARATORS = frozenset({"|", "||", "&&", ";", "&", "(", ")", "|&", ";;"})

# Last labels that are file extensions, not TLDs (scan.txt, out.xml...).
_FILE_EXTENSIONS = frozenset({
    "txt", "xml", "json", "csv", "html", "htm", "log", "gnmap", "nmap", "lst", "list",
    "out", "yaml", "yml", "py", "sh", "md", "conf", "cfg", "ini", "pcap", "db", "sqlite",
    "gz", "zip", "tar", "tgz", "nse", "js", "php", "asp", "aspx", "jsp", "bak", "old",
    "req", "har", "pem", "key", "crt", "pdf", "png", "jpg",
})
_LABEL = re.compile(r"^(?!-)[a-z0-9_-]{1,63}(?<!-)$")
_TLD = re.compile(r"^(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})$")
_URL = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)
_SHORT_RANGE = re.compile(r"^(\d{1,3}\.\d{1,3}\.\d{1,3}\.)(\d{1,3})-(\d{1,3})$")

_TEXT_SPLIT = re.compile(r"[\s,;|]+")


def _clean_word(word: str) -> str:
    """A word of free text without the punctuation around it ("example.com)." ...)."""
    word = word.strip("\"'`()<>{}[],;!?.*")
    return word if _URL.match(word) else word.rstrip(":")


@dataclass
class Scope:
    """What an assessment allows: domains (with their subdomains) and networks."""

    domains: set = field(default_factory=set)
    networks: List[IPNetwork] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not self.domains and not self.networks


@dataclass(frozen=True)
class Target:
    """One target of a command: a host name, or a network (an IP is a /32 or /128)."""

    text: str                       # as shown to the user: example.com, 203.0.113.0/24
    domain: Optional[str] = None
    networks: Tuple[IPNetwork, ...] = ()


# --- reading one value --------------------------------------------------------------

def _domain(value: str) -> Optional[str]:
    value = value.strip().lower().rstrip(".")
    if value.startswith("*."):
        value = value[2:]
    labels = value.split(".")
    if len(labels) < 2 or len(value) > 253:
        return None
    if not all(_LABEL.match(label) for label in labels):
        return None
    if not _TLD.match(labels[-1]) or labels[-1] in _FILE_EXTENSIONS:
        return None
    return value


def _ip_range(value: str) -> Optional[Tuple[IPNetwork, ...]]:
    short = _SHORT_RANGE.match(value)
    if short:
        first, last = short.group(1) + short.group(2), short.group(1) + short.group(3)
    elif value.count("-") == 1:
        first, last = value.split("-")
    else:
        return None
    try:
        start, end = ipaddress.ip_address(first.strip()), ipaddress.ip_address(last.strip())
        if start.version != end.version or start > end:
            return None
        return tuple(ipaddress.summarize_address_range(start, end))
    except ValueError:
        return None


def _networks(value: str) -> Optional[Tuple[IPNetwork, ...]]:
    """An IP, a CIDR or an IP range, as networks; None when it is none of these."""
    value = value.strip()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    value = value.split("%", 1)[0]  # fe80::1%eth0
    try:
        return (ipaddress.ip_network(value, strict=False),)
    except ValueError:
        return _ip_range(value)


def parse_target(value: str) -> Optional[Target]:
    """Read a host, IP, CIDR, IP range or URL; None when it is not one.

    A URL (any scheme://) gives its host. host:port is accepted; anything else
    with a colon (Host:example.com, a header) is not a target.
    """
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or any(c.isspace() for c in value) or "$" in value or "{{" in value:
        return None
    if _URL.match(value):
        try:
            host = urlsplit(value).hostname
        except ValueError:
            return None
        if not host:
            return None
        value = host
    elif "/" in value:
        networks = _networks(value)            # a CIDR
        if networks:
            return Target(value, networks=networks)
        value = value.split("/", 1)[0]         # example.com/admin; a path gives nothing
        if not value:
            return None
    if "@" in value:                           # user@host
        value = value.rsplit("@", 1)[1]
    if value.startswith("["):                  # [2001:db8::1]:443
        end = value.find("]")
        if end == -1 or (value[end + 1:] and not re.fullmatch(r":\d{1,5}", value[end + 1:])):
            return None
        value = value[1:end]
    elif value.count(":") == 1:                # host:port
        host, port = value.split(":")
        if not port.isdigit():
            return None
        value = host
    networks = _networks(value)
    if networks:
        return Target(value, networks=networks)
    domain = _domain(value)
    return Target(domain, domain=domain) if domain else None


# --- the scope -----------------------------------------------------------------------

def _add_entry(scope: Scope, value: str) -> None:
    target = parse_target(value)
    if target is None:
        return
    if target.domain:
        scope.domains.add(target.domain)
    scope.networks.extend(target.networks)


def build_scope(scope_text: Optional[str] = None,
                target_domains: Optional[Iterable[str]] = None,
                ip_scopes: Optional[Iterable[str]] = None) -> Scope:
    """The assessment's scope from its fields.

    target_domains also holds the chatbot target URL (its first entry), and
    ip_scopes may hold IPs, CIDRs or ranges. In the free-text scope, every
    word that reads as a domain, IP, CIDR, range or URL is an entry.
    """
    scope = Scope()
    for values in (target_domains, ip_scopes):
        if isinstance(values, str):
            values = [values]
        for value in values or []:
            for word in _TEXT_SPLIT.split(value or ""):
                _add_entry(scope, _clean_word(word))
    for word in _TEXT_SPLIT.split(scope_text or ""):
        word = _clean_word(word)
        if "@" not in word or _URL.match(word):        # an email address is a contact, not scope
            _add_entry(scope, word)
    return scope


def _ignored(target: Target) -> bool:
    """Loopback, link-local or unspecified addresses: never an alert."""
    if target.domain:
        return target.domain == "localhost" or target.domain.endswith(".localhost")
    return all(net.is_loopback or net.is_link_local or net.is_unspecified
               for net in target.networks)


def in_scope(target: Union[Target, str], scope: Scope) -> bool:
    """Whether a target is covered by the scope.

    A domain is covered by itself or a parent domain of the scope; an IP, CIDR
    or range by scope networks that hold all of it. An empty scope covers
    everything (nothing to compare with), as do loopback and link-local.
    """
    if isinstance(target, str):
        parsed = parse_target(target)
        if parsed is None:
            return True
        target = parsed
    if scope.is_empty() or _ignored(target):
        return True
    if target.domain:
        parts = target.domain.split(".")
        return any(".".join(parts[i:]) in scope.domains for i in range(len(parts) - 1))
    return all(
        any(net.version == allowed.version and net.subnet_of(allowed) for allowed in scope.networks)
        for net in target.networks
    )


# --- reading a command ---------------------------------------------------------------

def _tokens(command: str) -> List[str]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:  # unbalanced quotes
        return command.split()


def _segments(tokens: List[str]) -> List[List[str]]:
    segments, current, skip_next = [], [], False
    for token in tokens:
        if skip_next:
            skip_next = False
            continue
        if token in _SEPARATORS:
            if current:
                segments.append(current)
            current = []
        elif token in _REDIRECTS or (token.endswith((">", "<")) and set(token) <= set("<>&|0123456789")):
            skip_next = True
        else:
            current.append(token)
    if current:
        segments.append(current)
    return segments


def _basename(token: str) -> str:
    return token.rsplit("/", 1)[-1].lower()


def _tool_and_args(words: List[str]) -> Tuple[Optional[str], List[str], Optional[str]]:
    """(tool, its arguments, a shell -c script) of one simple command."""
    wrapped = False
    for i, word in enumerate(words):
        name = _basename(word)
        if "=" in word and not word.startswith("-") and word.split("=", 1)[0].isidentifier():
            continue                                     # VAR=value
        if name in _WRAPPERS:
            wrapped = True
            continue
        if name in _SHELLS:
            rest = words[i + 1:]
            if "-c" in rest and rest.index("-c") + 1 < len(rest):
                return None, [], rest[rest.index("-c") + 1]
            return None, [], None
        if _PYTHONS.match(name) and i + 1 < len(words):
            i, name = i + 1, _basename(words[i + 1])     # python3 sqlmap.py ...
        tool = name[:-3] if name.endswith(".py") else name
        if tool in ACTIVE_TOOLS:
            return tool, words[i + 1:], None
        if not wrapped:
            return None, [], None
        # a wrapper's own option or value: sudo -u root, timeout 60
    return None, [], None


def _arg_targets(args: List[str]) -> List[Target]:
    targets, skip_next = [], False
    for arg in args:
        if skip_next:
            skip_next = False
            if not arg.startswith("-"):
                continue
        if arg.startswith("-"):
            option, _, value = arg.partition("=")
            if option in _VALUE_NOT_TARGET:
                skip_next = not value
                continue
            if not value:
                continue
            arg = value                                  # --url=https://..., -u=...
        target = parse_target(arg)
        if target is not None:
            targets.append(target)
    return targets


def active_targets(command: str, _depth: int = 0) -> List[Tuple[str, Target]]:
    """(tool, target) for each active tool of a shell command and each of its targets.

    Pipelines, && / ; lists, wrappers (sudo, timeout, proxychains...) and
    `bash -c '...'` are followed. Variables ($IP) and placeholders are not
    resolved: such targets are skipped.
    """
    found: List[Tuple[str, Target]] = []
    if not isinstance(command, str) or not command.strip() or _depth > 3:
        return found
    lines = command.replace("\\\n", " ").splitlines()
    for words in (segment for line in lines for segment in _segments(_tokens(line))):
        tool, args, script = _tool_and_args(words)
        if script is not None:
            found.extend(active_targets(script, _depth + 1))
        elif tool:
            seen = set()
            for target in _arg_targets(args):
                if target.text not in seen:
                    seen.add(target.text)
                    found.append((tool, target))
    return found


def out_of_scope(command: str, scope: Scope) -> List[Tuple[str, str]]:
    """(tool, target text) for each target of the command's active tools outside the scope."""
    if scope.is_empty():
        return []
    result, seen = [], set()
    for tool, target in active_targets(command):
        if target.text not in seen and not in_scope(target, scope):
            seen.add(target.text)
            result.append((tool, target.text))
    return result
