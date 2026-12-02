"""The package reads as a product, not as an extract of the repository it came from.

* no file cites an internal ticket, requirement or section;
* no file names the invoicing network or the platform the package was written
  for, nor that platform's words for its customers and what they pay for;
* every company name, tax number, email and address in a fixture is a made-up
  one, listed in ``tests/made_up_values.py``;
* the connection id is ``connection_id``, and the old keyword still works, with
  a deprecation warning, in both pairings of an old and a new connector and host;
* the README's example connector passes the conformance gate, and every code
  block a reader would copy from the README runs in a test;
* the working repository is private, and its clean copy public (owner, 2026-12-02).

The words these checks look for are spelled here so that this file does not
match itself: a character class around one letter (``pe[p]pol``) matches the word
and not its own pattern.

What is scanned is what a release carries: every file git tracks or would track,
except the three places the clean copy never publishes (the working-rules file
at the root, its settings directory and ``tools/publish/``, the same three
``tests/test_package.py`` allows).
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import warnings
from pathlib import Path

import pytest

from tests import made_up_values

REPO_ROOT = Path(__file__).resolve().parents[1]

#: Never part of a release: the clean copy removes them from every commit.
_NOT_PUBLISHED = (
    re.compile(r"(^|/)CLA" + "UDE" + r"\.md$"),
    re.compile(r"(^|/)\.cla" + "ude/"),
    re.compile(r"^tools/publish/"),
)


def _released_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],  # noqa: S607
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return [
        line
        for line in out.stdout.splitlines()
        if line and (REPO_ROOT / line).is_file() and not any(rule.search(line) for rule in _NOT_PUBLISHED)
    ]


def _text(relative: str) -> str | None:
    try:
        return (REPO_ROOT / relative).read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None


def _hits(pattern: re.Pattern[str], allowed: dict[str, frozenset[str]] | None = None) -> list[str]:
    """``file:line: match`` for every match of *pattern* in a released file, less the allowed tokens."""
    found = []
    for relative in _released_files():
        text = _text(relative)
        if text is None:
            continue
        tokens = (allowed or {}).get(relative, frozenset())
        for number, line in enumerate(text.splitlines(), start=1):
            for token in sorted(tokens, key=len, reverse=True):
                line = line.replace(token, "")
            for match in pattern.finditer(line):
                found.append(f"{relative}:{number}: {match.group(0)!r}")
    return found


# ── internal ticket references ───────────────────────────

_TICKET = re.compile(
    r"#[0-9]+"  # a ticket number
    r"|\bIssue\s*#"  # "Issue" and a number
    r"|\bPRD\s*§|§\s*[0-9]"  # a requirements-document section, or any numbered section of a document not here
    r"|\b[A-Z]-[A-Z]{2,5}-[0-9]{2}[a-z]?\b"  # a requirement code: a letter, a group, two digits
    r"|\bNFR-[0-9]+|\bAC-[0-9]+\b"  # a non-functional requirement, an acceptance criterion
)

#: Keys in production-readiness evidence files that hosts and connectors have already
#: recorded. They have a requirement code's shape and are data, not references:
#: renaming one would turn every recorded result into ``unproven``.
_EVIDENCE_KEYS = frozenset("F-PROD-0" + n for n in ("1", "2", "3", "4", "3a", "3b", "3c"))
_EVIDENCE_KEY_FILES = ("erp_connector_sdk/conformance/fprod.py", "tests/test_conformance.py")


def test_no_internal_ticket_reference():
    """An outside reader cannot follow a ticket number, a requirements-document section or a requirement code."""
    allowed = {path: _EVIDENCE_KEYS for path in _EVIDENCE_KEY_FILES}
    found = _hits(_TICKET, allowed)
    assert not found, "internal references, each to be replaced by the reason it stood for:\n  " + "\n  ".join(found)

    # The scan can fail: each of these is a line it must catch (built in pieces, so this
    # file does not match itself), then lines it must not.
    must_catch = (
        "Issue" + " #" + "26",
        "PRD" + " §" + "8",
        "see #" + "2671",
        "F-MC-0" + "1",
        "Standard §" + "9",
        "NF" + "R-08",
    )
    for line in (*must_catch, "(AC" + "-4)"):
        assert _TICKET.search(line), line
    for line in ("## 0.4.0", "#: a comment", "x = 1  # noqa: S101", "colour: #fff"):
        assert not _TICKET.search(line), line


# ── the network's and the platform's vocabulary ──────────

_VOCABULARY = re.compile(
    r"pe[p]pol"  # the network, and the platform named after it
    r"|\bpi[n]t\b"  # the network's specification family
    r"|\bu[b]l\b"  # its document syntax
    r"|sche[m]atron"  # its validation rule language
    r"|(?<![a-z])a[s]ps?(?![a-z])"  # a service provider on the network
    r"|te[n]ant"  # the platform's word for a customer
    r"|(?<![a-z])pl[a]ns?(?![a-z])",  # what a customer subscribes to
    re.IGNORECASE,
)

#: Names that must stay for now, each for its reason, and only in the files named.
_KEPT_NAMES: dict[str, frozenset[str]] = {
    # The keyword's spelling before 0.4.0: refused since 0.8.0, still declarable until 0.9.0 (see the cases below).
    "erp_connector_sdk/_compat.py": frozenset({"tenant_connector_id"}),
    "erp_connector_sdk/adapter.py": frozenset({"tenant_connector_id", "accepts_tenant_connector_id"}),
    "erp_connector_sdk/toolkit/rate_limiter.py": frozenset({"tenant_connector_id"}),
    "erp_connector_sdk/toolkit/graphql.py": frozenset({"tenant_connector_id"}),
    "CHANGELOG.md": frozenset({"tenant_connector_id", "accepts_tenant_connector_id", "asp_reference_id"}),
    # The README's table of names on their way out, and the wire field that is not one of them.
    "README.md": frozenset({"tenant_connector_id", "accepts_tenant_connector_id"}),
    # A field of the wire protocol: on the wire and in installed agents, so never renamed.
    "erp_connector_sdk/agent_protocol.py": frozenset({"tenant_connector_id"}),
    # The ERP's own identifier for the company it holds (a Xero organisation, a Business
    # Central environment). The name is the word several ERPs use for it.
    "erp_connector_sdk/connection.py": frozenset({"erp_tenant_id"}),
    "tests/test_connection.py": frozenset({"erp_tenant_id"}),
    "tests/test_host_ports.py": frozenset({"erp_tenant_id"}),
    "tests/test_webhooks.py": frozenset({"erp_tenant_id"}),
    # Stored values: a host builds these payloads from what it has stored, so the field and
    # the two error-type values keep the names they were stored under.
    "erp_connector_sdk/types.py": frozenset(
        {"asp_reference_id", "ASP_REJECTION", "asp_rejection", "PLAN_LIMIT", "plan_limit"}
    ),
}
# This file names every kept name, and its one case is named, by the ticket that asked for
# it, after the network whose vocabulary it refuses.
_KEPT_NAMES["tests/test_release_hygiene.py"] = frozenset().union(
    *_KEPT_NAMES.values(), {"test_no_platform_or_peppol_vocabulary"}
)


def test_no_platform_or_peppol_vocabulary():
    """The SDK serves any host: it names no invoicing network, no platform and none of its customer vocabulary."""
    found = _hits(_VOCABULARY, _KEPT_NAMES)
    assert not found, "vocabulary of the platform the package came from:\n  " + "\n  ".join(found)

    # The scan can fail: each of these it must catch, then each of these it must not.
    for line in (
        "Pe" + "ppolBridge",
        "a PI" + "NT rule",
        "U" + "BL 2.1",
        "the AS" + "P",
        "per-ten" + "ant",
        "the pl" + "an",
    ):
        assert _VOCABULARY.search(line), line
    for line in ("an explanation", "the planner", "aspect", "printing", "aspiring", "content"):
        assert not _VOCABULARY.search(line), line


# ── fixtures hold made-up data only ──────────────────────

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")
_TAX_NUMBER_SHAPE = re.compile(r"^[A-Z]{0,3}[0-9][0-9 ]{6,}[0-9]$")
_LEGAL_FORM = re.compile(
    r"\b(?:LLC|L\.L\.C\.?|Ltd\.?|Limited|GmbH|BV|B\.V\.|NV|N\.V\.|FZE|FZCO|FZ-LLC|Inc\.?|PLC|Pvt|SARL|SpA|AG|"
    r"Corp\.?|Corporation|Company|Co\.|Trading|Traders|Technologies|Holdings)$"
)
_PARTY_CALL = re.compile(r"Vendor|Party|Customer|Supplier|Seller|Buyer|Company")
_PARTY_KEY = re.compile(r"^(?:seller|buyer|customer|supplier|vendor|party|company)$")
_TAX_KEY = re.compile(r"^(?:tax_?(?:id|no|number)|vat_?(?:id|no|number)|vat|trn|registration_no)$")
_ADDRESS_KEYWORDS = ("city", "postal_code")

#: What the scan reads: the tests and every example, and any data file anywhere.
_DATA_SUFFIXES = (".json", ".yaml", ".yml", ".xml", ".csv")


def _fixture_files() -> list[str]:
    own = {"tests/test_release_hygiene.py", "tests/made_up_values.py"}
    return [
        f
        for f in _released_files()
        if f not in own and (f.startswith("tests/") or f.endswith((".md", *_DATA_SUFFIXES)))
    ]


def _call_name(node: ast.Call) -> str:
    return getattr(node.func, "id", "") or getattr(node.func, "attr", "")


def _strings(node: ast.AST) -> list[str]:
    return [n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _values_in_python(source: str) -> dict[str, set[str]]:
    """Each kind of value the scan checks, as the Python source states it."""
    found: dict[str, set[str]] = {"company": set(), "tax": set(), "email": set(), "address": set()}
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value.strip()
            found["email"].update(_EMAIL.findall(value))
            if _TAX_NUMBER_SHAPE.match(value):
                found["tax"].add(value)
            if _LEGAL_FORM.search(value):
                found["company"].add(value)
        elif isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg is None:
                    continue
                if keyword.arg == "name" and _PARTY_CALL.search(_call_name(node)):
                    found["company"].update(_strings(keyword.value))
                if _TAX_KEY.search(keyword.arg) or (keyword.arg == "value" and "TaxRegistration" in _call_name(node)):
                    found["tax"].update(s.strip() for s in _strings(keyword.value))
                if keyword.arg in _ADDRESS_KEYWORDS or (keyword.arg == "lines" and _call_name(node) == "Address"):
                    found["address"].update(_strings(keyword.value))
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                    continue
                if _PARTY_KEY.match(key.value) and isinstance(value, ast.Dict):
                    for inner_key, inner_value in zip(value.keys, value.values, strict=True):
                        if isinstance(inner_key, ast.Constant) and inner_key.value == "name":
                            found["company"].update(_strings(inner_value))
                if _TAX_KEY.search(key.value):
                    found["tax"].update(s.strip() for s in _strings(value))
    for kind in found:
        found[kind] = {v for v in found[kind] if v.strip()}
    return found


def _values_in_text(text: str) -> dict[str, set[str]]:
    """The same kinds of value in a data file or a document, read from its quoted strings."""
    found: dict[str, set[str]] = {"company": set(), "tax": set(), "email": set(), "address": set()}
    found["email"].update(_EMAIL.findall(text))
    for key, value in re.findall(r'"([A-Za-z_]+)"\s*:\s*"([^"]*)"', text):
        value = value.strip()
        if _TAX_NUMBER_SHAPE.match(value) or (_TAX_KEY.search(key) and re.search(r"[0-9]", value)):
            found["tax"].add(value)
        if _LEGAL_FORM.search(value):
            found["company"].add(value)
        if key in _ADDRESS_KEYWORDS and value:
            found["address"].add(value)
    return found


#: Real addresses of our own that the README gives a reader on purpose. Not made up, so not
#: listed with the made-up values; each with what it is for.
OUR_ADDRESSES = {
    "developers@jinacode.systems": "where a developer asks for a key to the hosted service",
}


def test_fixtures_hold_only_made_up_data():
    """Every company name, tax number, email and address a fixture holds is one listed as made up, or ours."""
    listed = {
        "company": made_up_values.COMPANY_NAMES,
        "tax": {**made_up_values.TAX_NUMBERS, **made_up_values.OTHER_NUMBERS},
        "email": {**made_up_values.EMAILS, **OUR_ADDRESSES},
        "address": made_up_values.ADDRESSES,
    }
    unlisted: list[str] = []
    seen: set[str] = set()
    for relative in _fixture_files():
        text = _text(relative)
        if text is None:
            continue
        values = _values_in_python(text) if relative.endswith(".py") else _values_in_text(text)
        for kind, found in values.items():
            seen |= found
            unlisted.extend(f"{relative}: {kind} {value!r}" for value in sorted(found - set(listed[kind])))
    assert not unlisted, (
        "values that may be real; replace each with a made-up one of the same shape and list it in "
        "tests/made_up_values.py:\n  " + "\n  ".join(unlisted)
    )
    stale = sorted(set(made_up_values.ALL) - seen)
    assert not stale, f"listed as made up but used nowhere; take them off the list: {stale}"

    # The scan can fail: a real-looking value of each kind is caught.
    probe = _values_in_python(
        'Party(name="Real Trading LLC", tax_id="100000000000003")\n'
        'Address(lines=["7 Some Road"], city="Somewhere", postal_code="12345")\n'
        'contact = "someone@company.example.com"\n'
    )
    assert probe["company"] == {"Real Trading LLC"}
    assert probe["tax"] == {"100000000000003"}
    assert probe["address"] == {"7 Some Road", "Somewhere", "12345"}
    assert probe["email"] == {"someone@company.example.com"}


# ── the connection id keyword ────────────────────────────


def _adapter_class(name: str, authenticate):
    from tests.test_conformance import _Stub

    return type(name, (_Stub,), {"connector_type": name.lower(), "authenticate": authenticate})


def _new_style(self, credentials, connection_id=None):
    self.received = connection_id
    return connection_id


def _old_style(self, credentials, tenant_connector_id=None):
    self.received = tenant_connector_id
    return tenant_connector_id


def _no_id(self, credentials):
    self.received = "nothing"
    return "nothing"


class _Connection:
    pk = 41


def _here() -> int:
    """The line number of the line that calls this."""
    return sys._getframe(1).f_lineno


def _deprecations(caught) -> list[warnings.WarningMessage]:
    return [w for w in caught if issubclass(w.category, DeprecationWarning)]


def _assert_warned_at(caught, line: int, *words: str, count: int = 1) -> None:
    """*count* deprecation warnings, each pointing at *line* of this file and naming *words* and 0.9.0."""
    found = _deprecations(caught)
    assert len(found) == count, [str(w.message) for w in found]
    for w in found:
        assert (w.filename, w.lineno) == (__file__, line), (w.filename, w.lineno, str(w.message))
        assert "0.9.0" in str(w.message), str(w.message)
        for word in words:
            assert word in str(w.message), (word, str(w.message))


def test_the_old_keyword_is_refused_with_the_new_spelling_named():
    """0.8.0: a caller can no longer pass ``tenant_connector_id=``; the ``TypeError`` names ``connection_id``."""
    from erp_connector_sdk.toolkit.graphql import GraphQLClient
    from erp_connector_sdk.toolkit.rate_limiter import RateLimiter

    new = _adapter_class("NewStyle", _new_style)()
    with pytest.raises(TypeError, match=r"tenant_connector_id= stopped being accepted in 0\.8\.0; pass connection_id="):
        new.authenticate({}, tenant_connector_id="c-2")
    with pytest.raises(TypeError, match="connection_id="):
        new.authenticate({}, connection_id="a", tenant_connector_id="b")
    with pytest.raises(TypeError, match="connection_id="):
        RateLimiter("acme", tenant_connector_id="c-6")
    with pytest.raises(TypeError, match="connection_id="):
        GraphQLClient("https://erp.example.test/graphql", headers_provider=dict, tenant_connector_id="c-8")
    with pytest.raises(TypeError, match="connection_id="):
        new.record_detected_version(tenant_connector_id="c-9", detected="1.0")

    # The new spelling everywhere is silent.
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert new.authenticate({}, connection_id="c-1") == "c-1"
        assert RateLimiter("acme", connection_id="c-5").connection_id == "c-5"
        assert RateLimiter("acme", "c-7").connection_id == "c-7"
        client = GraphQLClient("https://erp.example.test/graphql", headers_provider=dict, connection_id="c-8")
        assert client._rate_limiter.connection_id == "c-8"
        assert new.record_detected_version(connection_id="c-9", detected="1.0") == "1.0"
        assert new.record_detected_version("c-9", "1.0") == "1.0"


def test_the_host_helper_is_silent_for_a_connector_written_for_0_4():
    """``authenticate_connection`` passes the id to a connector that declares ``connection_id``, and says nothing."""
    from erp_connector_sdk.adapter import accepts_connection_id, authenticate_connection

    new, legacy = _adapter_class("NewStyle", _new_style)(), _adapter_class("NoId", _no_id)()
    old = _adapter_class("OldStyle", _old_style)()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert authenticate_connection(new, {}, _Connection()) == "41"
        assert authenticate_connection(legacy, {}, _Connection()) == "nothing"
        # The signature test answers for both spellings, and says nothing either.
        assert accepts_connection_id(new) and accepts_connection_id(old) and not accepts_connection_id(legacy)
        assert accepts_connection_id(type(old)) and not accepts_connection_id(type(legacy))
    # A host asking the signature which keyword to pass still sees the connector's own.
    import inspect

    assert "tenant_connector_id" in inspect.signature(type(old).authenticate).parameters
    assert "connection_id" in inspect.signature(type(new).authenticate).parameters


def test_authenticate_with_tc_warns_at_the_caller():
    """0.8.0: the old name warns, names ``authenticate_connection`` and 0.9.0, and still works."""
    from erp_connector_sdk.adapter import authenticate_connection, authenticate_with_tc

    assert authenticate_with_tc is not authenticate_connection
    new = _adapter_class("NewStyle", _new_style)()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        line = _here() + 1
        assert authenticate_with_tc(new, {}, _Connection()) == "41"
    _assert_warned_at(caught, line, "authenticate_with_tc", "use authenticate_connection")

    # On a connector that declares the old keyword: both warnings, both at the caller's line.
    old = _adapter_class("OldStyle", _old_style)()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        line = _here() + 1
        assert authenticate_with_tc(old, {}, _Connection()) == "41"
    _assert_warned_at(caught, line, count=2)


def test_accepts_tenant_connector_id_warns_at_the_caller():
    """0.8.0: the old name warns, names ``accepts_connection_id`` and 0.9.0, and answers the same."""
    from erp_connector_sdk.adapter import accepts_connection_id, accepts_tenant_connector_id

    assert accepts_tenant_connector_id is not accepts_connection_id
    new, legacy = _adapter_class("NewStyle", _new_style)(), _adapter_class("NoId", _no_id)()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        line = _here() + 1
        assert accepts_tenant_connector_id(new)
    _assert_warned_at(caught, line, "accepts_tenant_connector_id", "use accepts_connection_id")
    with pytest.warns(DeprecationWarning):
        assert not accepts_tenant_connector_id(legacy)


def test_rate_limiter_s_old_attribute_warns_at_the_caller():
    """0.8.0: ``RateLimiter.tenant_connector_id`` warns, names ``connection_id`` and 0.9.0, and reads the same."""
    from erp_connector_sdk.toolkit.rate_limiter import RateLimiter

    limiter = RateLimiter("acme", connection_id="c-6")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        line = _here() + 1
        assert limiter.tenant_connector_id == "c-6"
    _assert_warned_at(caught, line, "RateLimiter.tenant_connector_id", "read RateLimiter.connection_id")


def test_a_connector_declaring_the_old_keyword_warns_at_the_caller():
    """0.8.0: a connector whose ``authenticate`` declares the old keyword is still handed the id,
    under either spelling and through the host's helper, and each call warns at the caller's line."""
    from erp_connector_sdk.adapter import authenticate_connection

    old = _adapter_class("OldStyle", _old_style)()
    words = ("OldStyle.authenticate declares the keyword tenant_connector_id=", "declare connection_id=")

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        line = _here() + 1
        assert old.authenticate({}, tenant_connector_id="c-3") == "c-3"
    _assert_warned_at(caught, line, *words)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        line = _here() + 1
        assert old.authenticate({}, connection_id="c-4") == "c-4"
    _assert_warned_at(caught, line, *words)

    # Through the host's helper: one warning, at the host's line, not the helper's.
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        line = _here() + 1
        assert authenticate_connection(old, {}, _Connection()) == "41"
    _assert_warned_at(caught, line, *words)

    # Passing both is refused: the two could disagree.
    with pytest.raises(TypeError, match="not both"):
        old.authenticate({}, connection_id="a", tenant_connector_id="b")


def test_each_deprecation_warns_once_per_call_site():
    """Python's default filter shows each warning once for the line that triggers it."""
    from erp_connector_sdk.adapter import accepts_tenant_connector_id, authenticate_connection
    from erp_connector_sdk.toolkit.rate_limiter import RateLimiter

    old, limiter = _adapter_class("OldStyle", _old_style)(), RateLimiter("acme", connection_id="c-1")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("default")
        for _ in range(3):
            authenticate_connection(old, {}, _Connection())
            old.authenticate({}, connection_id="c-2")
            accepts_tenant_connector_id(old)
            assert limiter.tenant_connector_id == "c-1"
    assert len(_deprecations(caught)) == 4, [str(w.message) for w in caught]


# ── the README's example connector ───────────────────────

_README_BLOCK = re.compile(r"<!-- (file|run): ([^ ]+) -->\n```[a-z]*\n(.*?)```", re.DOTALL)


def _readme_blocks() -> tuple[dict[str, str], dict[str, str]]:
    files: dict[str, str] = {}
    runs: dict[str, str] = {}
    for kind, name, body in _README_BLOCK.findall((REPO_ROOT / "README.md").read_text(encoding="utf-8")):
        (files if kind == "file" else runs)[name] = body
    return files, runs


def test_readme_example_is_conformant(tmp_path):
    """The README's connector, written to disk as the README lays it out, passes every check of the gate."""
    files, runs = _readme_blocks()
    assert "plainbooks/adapter.py" in files and "plainbooks/CAPABILITIES.md" in files
    assert "gate" in runs, "the README shows how to run the gate"
    for name, body in files.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")

    # The README's own snippet, run as a reader would run it: from the directory holding the package.
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), str(REPO_ROOT)])}
    run = subprocess.run(  # noqa: S603 — our own interpreter, the README's own snippet
        [sys.executable, "-c", runs["gate"]], cwd=tmp_path, env=env, capture_output=True, text=True, check=False
    )
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-3000:]
    lines = run.stdout.splitlines()
    from erp_connector_sdk.conformance.gate import ALL_CHECK_IDS

    assert len(lines) == len(ALL_CHECK_IDS), lines
    assert all(line.startswith("pass ") for line in lines), lines

    # And the example does what it says: a final invoice is handed on, a draft is not.
    probe = r"""
import json, sys
from plainbooks.adapter import PlainbooksAdapter
raw = json.load(open("plainbooks/tests/fixtures/api_v1/normalise/final_invoice.json"))
adapter = PlainbooksAdapter()
invoice = adapter.normalise(raw)
draft = adapter.normalise({**raw, "status": "draft"})
print(json.dumps({
    "number": invoice.header["number"], "lines": len(invoice.lines), "customer": invoice.customer["name"],
    "final": adapter.is_dispatchable(invoice), "draft": adapter.is_dispatchable(draft),
}))
"""
    run = subprocess.run(  # noqa: S603 — our own interpreter, our own probe
        [sys.executable, "-c", probe], cwd=tmp_path, env=env, capture_output=True, text=True, check=False
    )
    assert run.returncode == 0, run.stderr[-3000:]
    assert json.loads(run.stdout.strip().splitlines()[-1]) == {
        "number": "PB-1001",
        "lines": 1,
        "customer": "Example Customer Ltd",
        "final": True,
        "draft": False,
    }


# ── the working repository is private; the clean copy is public ──

#: The clean copy this repository is published to. Nothing may be public until the owner decides.
_CLEAN_COPY_OWNER = "JINA-CODE-SYSTEMS"


def _repository() -> str | None:
    url = subprocess.run(
        ["git", "remote", "get-url", "origin"],  # noqa: S607
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    match = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$", url)
    return match.group(1) if match else None


def _visibility(repository: str) -> str | None:
    """``private`` / ``public`` / ``internal``, ``absent`` for a repository that does not exist, ``None`` unknown."""
    asked = subprocess.run(
        ["gh", "api", f"repos/{repository}", "--jq", ".visibility"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if asked.returncode == 0:
        return asked.stdout.strip() or None
    if "Not Found" in asked.stderr or "HTTP 404" in asked.stderr:
        return "absent"
    return None


def test_the_working_repository_is_private_and_the_clean_copy_is_public():
    """The working repository stays private. Its clean copy is public: the owner's decision of 2026-12-02.

    Until then both were private, and this test held the clean copy to that. The clean copy is what the
    publish script writes, with only the owner's no-reply identity in its history.
    """
    if shutil.which("gh") is None:
        pytest.skip("not run: the GitHub command line is not installed, so GitHub cannot be asked")
    repository = _repository()
    if repository is None:
        pytest.skip("not run: this clone has no GitHub origin to ask about")
    if repository.split("/", 1)[0] == _CLEAN_COPY_OWNER:
        pytest.skip("not run: this is the clean copy itself, which has no working repository to ask about")
    clean_copy = f"{_CLEAN_COPY_OWNER}/{repository.split('/', 1)[1]}"
    answers = {name: _visibility(name) for name in (repository, clean_copy)}
    if answers[repository] is None:
        pytest.skip(f"not run: GitHub could not be asked about {repository} (no network, or not signed in)")
    assert answers[repository] == "private", f"{repository} is {answers[repository]}"
    assert answers[clean_copy] in ("public", None), f"{clean_copy} is {answers[clean_copy]}"


def test_a_connection_s_id_is_read_only_when_the_adapter_takes_it():
    """0.4.1 — ``authenticate_connection`` reads ``connection.pk`` only for an adapter that takes the id.

    Before 0.4.0 that was true; 0.4.0 read the id first, so a host passing a connection with no id to
    an adapter that needs none (a legacy ``authenticate(self, credentials)``, a test double) failed
    authentication. Each spelling is still given the id when it is taken.
    """
    from types import SimpleNamespace

    from erp_connector_sdk.adapter import authenticate_connection, authenticate_with_tc

    seen: list[tuple[str, object]] = []

    class TakesNoId:
        def authenticate(self, credentials):
            seen.append(("none", credentials))
            return "ok"

    class TakesNewId:
        def authenticate(self, credentials, connection_id=None):
            seen.append(("new", connection_id))
            return "ok"

    class TakesOldId:
        def authenticate(self, credentials, tenant_connector_id=None):
            seen.append(("old", tenant_connector_id))
            return "ok"

    no_id = SimpleNamespace()  # a connection with no pk at all
    assert authenticate_connection(TakesNoId(), {"k": 1}, no_id) == "ok"
    with pytest.warns(DeprecationWarning, match="authenticate_connection"):
        assert authenticate_with_tc(TakesNoId(), {"k": 2}, no_id) == "ok"
    with_id = SimpleNamespace(pk=42)
    assert authenticate_connection(TakesNewId(), {}, with_id) == "ok"
    # Not a subclass of the base class, so the host's helper is what warns.
    with pytest.warns(DeprecationWarning, match="TakesOldId.authenticate declares"):
        assert authenticate_connection(TakesOldId(), {}, with_id) == "ok"
    assert seen == [("none", {"k": 1}), ("none", {"k": 2}), ("new", "42"), ("old", "42")]


def _readme_tree(tmp_path: Path) -> dict[str, str]:
    """Write every README file block where the README lays it out; answer the run blocks."""
    files, runs = _readme_blocks()
    for name, body in files.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    return runs


def _run_readme(tmp_path: Path, source: str) -> list[str]:
    """Run *source* as a reader would, from the directory holding the README's files; answer its output lines."""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), str(REPO_ROOT)])}
    run = subprocess.run(  # noqa: S603 — our own interpreter, the README's own snippet
        [sys.executable, "-c", source], cwd=tmp_path, env=env, capture_output=True, text=True, check=False, timeout=120
    )
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-3000:]
    return run.stdout.splitlines()


def test_readme_host_walkthrough_runs(tmp_path):
    """The README's host walkthrough, run as written: discover, register, authenticate, poll, filter, commit.

    Plainbooks' API is answered by the README's own stand-in, imported first as the README says.
    """
    runs = _readme_tree(tmp_path)
    assert "host" in runs, "the README shows a host polling a connector"
    walkthrough = runs["host"]
    for step in (
        'entry_points(group="erp_connectors")',
        "registry.register(",
        "authenticate_connection(",
        "fetch_invoices_since(",
        "is_dispatchable(",
        "is_cancelled(",
        "commit_sync_position()",
    ):
        assert step in walkthrough, step
    # Plainbooks has no cancel state, so its cancelled invoice is simply not final.
    assert _run_readme(tmp_path, "import plainbooks_offline\n" + walkthrough) == [
        "hand on PB-1001",
        "not final yet inv-1002",
        "not final yet inv-1003",
    ]


def test_readme_entry_point_names_the_manifest(tmp_path):
    """The README's ``pyproject.toml`` publishes the README's manifest under the group the host walkthrough reads."""
    import tomllib

    _readme_tree(tmp_path)
    project = tomllib.loads((tmp_path / "pyproject.toml").read_text(encoding="utf-8"))
    (target,) = project["project"]["entry-points"]["erp_connectors"].values()
    module, attribute = target.split(":")
    probe = f"import {module} as m; x = m.{attribute}; print(type(x).__name__, x.code)"
    assert _run_readme(tmp_path, probe) == ["ConnectorManifest plainbooks"]


def test_readme_books_example_runs(tmp_path):
    """Typing stored records and reading control facts, as the README shows, with no session and no ERP."""
    runs = _readme_tree(tmp_path)
    assert _run_readme(tmp_path, runs["books"]) == [
        "typed: customer cus-1 Example Customer Ltd",
        "not typed: cus-2 it is archived in Plainbooks",
        "refused: it is archived in Plainbooks",
        "customers' balances sit on 1200",
        "built in: ['Receivables', 'Opening balance difference']",
        "opening difference goes to 3999",
    ]
    # And the whole-books connector passes every check of the gate, the books checks included.
    gate = runs["gate"].replace(
        "registry.register(MANIFEST)",
        'from dataclasses import replace\nregistry.register(replace(MANIFEST, adapter="plainbooks.books.PlainbooksBooksAdapter"))',
    )
    assert gate != runs["gate"]
    lines = _run_readme(tmp_path, gate)
    from erp_connector_sdk.conformance.gate import ALL_CHECK_IDS

    assert len(lines) == len(ALL_CHECK_IDS) and all(line.startswith("pass ") for line in lines), lines


def test_readme_remote_example_runs(tmp_path):
    """Both halves of the wire, as the README shows them: HttpsCommander to a CommandAnswerer, in one process."""
    runs = _readme_tree(tmp_path)
    for name in (
        "HttpsCommander(",
        "CommandAnswerer(",
        "register_remote_connectors(",
        "typed_records(",
        "control_facts()",
    ):
        assert name in runs["remote"], name
    assert _run_readme(tmp_path, runs["remote"]) == [
        "health: healthy",
        "inv-1001 hand on",
        "inv-1002 not final yet",
        "inv-1003 not final yet",
        "typed: cus-1 Example Customer Ltd",
        "not typed: cus-2 it is archived in Plainbooks",
        "customers' balances sit on 1200",
    ]


def test_readme_outbound_example_runs(tmp_path):
    """The README's outbound checks answer what it says they answer, in both modes."""
    runs = _readme_tree(tmp_path)
    assert _run_readme(tmp_path, runs["outbound"]) == [
        "refused: plainbooks: the server address refused: resolves to a private address",
        "allowed on the customer's machine",
        "169.254.169.254 is a cloud metadata address",
        "refused: plainbooks: the address connected to refused: is a loopback address",
    ]


def test_readme_ports_example_runs(tmp_path):
    """Installing a port, as the README shows it, and what a connector then reads."""
    runs = _readme_tree(tmp_path)
    assert _run_readme(tmp_path, runs["ports"]) == [
        "page size: 50",
        "timeout: 30",
        "metric: token_refreshed {'connection': 'connection-1'}",
    ]


#: The ports only one kind of host needs. The README's table and each one's docstring say so.
_PLATFORM_SPECIFIC_PORTS = (
    "install_agent_advertiser",
    "install_self_delivery_judge",
    "install_declaration_reader",
    "install_tax_rate_source",
)


def test_readme_lists_every_port():
    """Every port a host can install has a row in the README, and the optional ones are marked in both places."""
    from erp_connector_sdk import host
    from erp_connector_sdk.toolkit import rate_limiter

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    rows = dict(re.findall(r"^\| `(install_[a-z_]+)` \| (.+?) \|", readme, re.MULTILINE))
    ports = {name for name in host.__all__ if name.startswith("install_")}
    assert ports == set(rows), (
        f"missing from the README: {sorted(ports - set(rows))}; not ports: {sorted(set(rows) - ports)}"
    )
    for name in ("install_store_provider", "install_rpm_resolver"):
        assert name in rate_limiter.__all__ and f"`{name}`" in readme, name
    for name, use in rows.items():
        marked = use.startswith("*optional, platform-specific*")
        assert marked == (name in _PLATFORM_SPECIFIC_PORTS), name
        documented = "Optional and platform-specific" in (getattr(host, name).__doc__ or "")
        assert documented == (name in _PLATFORM_SPECIFIC_PORTS), name


def test_every_readme_code_block_runs():
    """Code a reader would copy is a file the tests write or a snippet they run; only shell lines are left out."""
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    fences = re.findall(r"(<!-- (?:file|run): [^ ]+ -->\n)?```([a-z]*)\n", readme)
    opening = fences[::2]  # every other fence closes a block
    untested = [language for marker, language in opening if not marker and language not in ("", "sh")]
    assert not untested, f"README code blocks no test runs: {untested}"
    assert sum(1 for marker, _ in opening if marker) >= 15
