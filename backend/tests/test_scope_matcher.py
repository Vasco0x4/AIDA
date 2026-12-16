"""
The out-of-scope alert's matcher (utils/scope_matcher.py): pure functions.

Placeholders only: example.com / example.org and the documentation ranges
192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24 and 2001:db8::/32.
"""
import pytest

from utils.scope_matcher import active_targets, build_scope, in_scope, out_of_scope, parse_target


def scope_of(*entries, text=None, ips=None):
    return build_scope(text, list(entries), ips or [])


# --- reading a target -------------------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    ("example.com", "example.com"),
    ("App.Example.COM.", "app.example.com"),
    ("*.example.com", "example.com"),
    ("https://app.example.com:8443/login?x=1", "app.example.com"),
    ("ssh://203.0.113.5", "203.0.113.5"),
    ("app.example.com:8080", "app.example.com"),
    ("admin@app.example.com", "app.example.com"),
    ("example.com/admin", "example.com"),
    ("203.0.113.5", "203.0.113.5"),
    ("203.0.113.0/24", "203.0.113.0/24"),
    ("203.0.113.10-20", "203.0.113.10-20"),
    ("2001:db8::1", "2001:db8::1"),
    ("[2001:db8::1]:443", "2001:db8::1"),
    ("http://[2001:db8::1]:8080/", "2001:db8::1"),
    ("2001:db8::/48", "2001:db8::/48"),
])
def test_parse_target_reads_hosts_ips_and_urls(value, expected):
    assert parse_target(value).text == expected


@pytest.mark.parametrize("value", [
    "", "dir", "vuln", "80,443", "1000", "1.2.3", "v1.2.3", "e.g", "scan.txt", "out.xml",
    "/usr/share/wordlists/dirb/common.txt", "Host:example.com", "Host: example.com",
    "$TARGET", "{{TARGET_URL}}", "id=1", "http-title.nse", "file:///etc/passwd",
])
def test_parse_target_ignores_what_is_not_a_target(value):
    assert parse_target(value) is None


# --- matching ---------------------------------------------------------------------------

def test_domain_covers_itself_and_its_subdomains_only():
    scope = scope_of("example.com")
    assert in_scope("example.com", scope)
    assert in_scope("api.v2.example.com", scope)
    assert in_scope("https://www.example.com/path", scope)
    assert not in_scope("example.org", scope)
    assert not in_scope("notexample.com", scope)
    assert not in_scope("example.com.example.org", scope)


def test_wildcard_covers_subdomains_and_apex():
    scope = scope_of("*.example.com")
    assert in_scope("a.example.com", scope)
    assert in_scope("example.com", scope)
    assert not in_scope("example.org", scope)


def test_subdomain_entry_does_not_cover_its_parent():
    scope = scope_of("app.example.com")
    assert in_scope("api.app.example.com", scope)
    assert not in_scope("example.com", scope)
    assert not in_scope("www.example.com", scope)


def test_ipv4_cidr_and_single_ip():
    scope = scope_of(ips=["203.0.113.0/24", "198.51.100.7"])
    assert in_scope("203.0.113.42", scope)
    assert in_scope("203.0.113.128/25", scope)
    assert in_scope("198.51.100.7", scope)
    assert not in_scope("198.51.100.8", scope)
    assert not in_scope("203.0.112.0/23", scope)   # wider than the scope
    assert not in_scope("192.0.2.1", scope)


def test_ip_ranges_in_scope_and_as_targets():
    scope = scope_of(ips=["203.0.113.10-203.0.113.20"])
    assert in_scope("203.0.113.15", scope)
    assert in_scope("203.0.113.10-20", scope)
    assert not in_scope("203.0.113.21", scope)
    assert not in_scope("203.0.113.15-30", scope)


def test_ipv6():
    scope = scope_of(ips=["2001:db8:1::/48"])
    assert in_scope("2001:db8:1::5", scope)
    assert in_scope("[2001:db8:1::5]:443", scope)
    assert in_scope("http://[2001:db8:1:2::1]/", scope)
    assert not in_scope("2001:db8:2::1", scope)
    assert not in_scope("203.0.113.1", scope)        # no IPv4 in this scope


def test_urls_with_ports_in_scope():
    scope = scope_of("https://bot.example.com:8443/chat")   # e.g. the chatbot target URL
    assert in_scope("bot.example.com", scope)
    assert in_scope("http://bot.example.com:9000/", scope)
    assert not in_scope("https://example.com/", scope)


def test_free_text_scope_is_searched_for_entries():
    scope = build_scope(
        "Web application at https://app.example.com (and its API: api.example.com).\n"
        "Infra: 203.0.113.0/24, 198.51.100.7; IPv6 2001:db8::/32. Node.js, e.g. React.\n"
        "Contact: security@example.org.",
        None, None,
    )
    assert in_scope("app.example.com", scope)
    assert in_scope("api.example.com", scope)
    assert in_scope("203.0.113.9", scope)
    assert in_scope("198.51.100.7", scope)
    assert in_scope("2001:db8::1", scope)
    assert not in_scope("www.example.com", scope)
    assert not in_scope("192.0.2.1", scope)
    assert not in_scope("example.org", scope)       # a contact address is not scope


def test_empty_scope_and_local_addresses_never_alert():
    assert in_scope("example.org", build_scope("", [], []))
    assert in_scope("anything.example.org", build_scope("No technical scope yet.", None, None))
    scope = scope_of("example.com")
    for local in ("127.0.0.1", "localhost", "::1", "169.254.169.254", "0.0.0.0", "api.localhost"):
        assert in_scope(local, scope), local


# --- reading commands -------------------------------------------------------------------

def targets(command):
    return [(tool, target.text) for tool, target in active_targets(command)]


@pytest.mark.parametrize("command,expected", [
    ("nmap -sV -p 80,443 -oN scan.txt 198.51.100.7",
     [("nmap", "198.51.100.7")]),
    ("nmap -A -r -Pn --top-ports 100 app.example.com",
     [("nmap", "app.example.com")]),
    ("sudo -u root nmap -sS 203.0.113.0/24 2>&1 | tee out.txt",
     [("nmap", "203.0.113.0/24")]),
    ("masscan -p80,443 203.0.113.0/24 --rate 1000",
     [("masscan", "203.0.113.0/24")]),
    ("sqlmap -u 'http://app.example.com/item?id=1&x=2' --batch --data 'a=b'",
     [("sqlmap", "app.example.com")]),
    ("ffuf -u https://FUZZ.example.com/ -w /usr/share/wordlists/subs.txt -H 'Host: x.example.org'",
     [("ffuf", "fuzz.example.com")]),
    ("gobuster dir -u http://203.0.113.5:8080 -w common.txt -x php,html -t 50",
     [("gobuster", "203.0.113.5")]),
    ("gobuster dns -d example.org -w subdomains.txt",
     [("gobuster", "example.org")]),
    ("feroxbuster --url=https://app.example.com -r", [("feroxbuster", "app.example.com")]),
    ("python3 /opt/dirsearch/dirsearch.py -u https://app.example.com -e php",
     [("dirsearch", "app.example.com")]),
    ("nuclei -u https://app.example.com -t cves/ -proxy http://192.0.2.10:8080",
     [("nuclei", "app.example.com")]),
    ("nikto -h 198.51.100.7 -output nikto.html", [("nikto", "198.51.100.7")]),
    ("hydra -l admin -P /usr/share/wordlists/rockyou.txt ssh://203.0.113.5",
     [("hydra", "203.0.113.5")]),
    ("hydra -L users.txt -p secret 198.51.100.9 ssh", [("hydra", "198.51.100.9")]),
    ("wpscan --url https://blog.example.com --enumerate u", [("wpscan", "blog.example.com")]),
    ("timeout 600 proxychains -q nmap -sT [2001:db8::5]", [("nmap", "2001:db8::5")]),
    ("bash -c \"nmap -sV 198.51.100.7 && curl https://example.org\"",
     [("nmap", "198.51.100.7")]),
    ("cd /work && nmap 198.51.100.7; nmap 198.51.100.7", [("nmap", "198.51.100.7")] * 2),
    ("nmap 198.51.100.7\ncurl https://example.org", [("nmap", "198.51.100.7")]),
    ("nmap $TARGET -oA scans/$TARGET", []),
])
def test_active_targets(command, expected):
    assert targets(command) == expected


@pytest.mark.parametrize("command", [
    "curl -s https://example.org/docs",
    "wget https://github.com/example/tool/archive/main.zip",
    "pip install requests",
    "npm install left-pad",
    "dig +short app.example.com",
    "whois example.org",
    "curl 'https://crt.sh/?q=%25.example.com&output=json'",
    "git clone https://github.com/example/repo",
    "echo nmap 198.51.100.7",
    "grep -r nmap /work",
    "cat targets.txt | wc -l",
])
def test_passive_commands_have_no_active_target(command):
    assert targets(command) == []


def test_out_of_scope_lists_each_outside_target_once():
    scope = build_scope("Scope: *.example.com and 203.0.113.0/24", None, None)
    command = ("nmap -sV app.example.com 203.0.113.7 198.51.100.7 && "
               "nuclei -u https://example.org -u https://example.org/login && "
               "curl https://other.example.net")
    assert out_of_scope(command, scope) == [("nmap", "198.51.100.7"), ("nuclei", "example.org")]


def test_out_of_scope_needs_a_scope():
    assert out_of_scope("nmap 198.51.100.7", build_scope(None, None, None)) == []
