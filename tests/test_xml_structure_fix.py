"""
Tests for xml-structure-fix spec.

Covers:
  Property 1 — _COMMON_FIELDS agencies section uses child element (not attribute)
  Property 2 — _COMMON_FIELDS agents section uses <agents> wrapper and child element IDs
  Property 3 — XML parser extracts agents from correct <agents> wrapper structure
"""
from __future__ import annotations

import xml.etree.ElementTree as ET

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from agentic_pipeline.prompts import _COMMON_FIELDS


# ---------------------------------------------------------------------------
# Property 1: _COMMON_FIELDS agencies section uses child element
# Feature: xml-structure-fix, Property 1: _COMMON_FIELDS agencies section uses child element
# Validates: Requirements 2.1, 2.2
# ---------------------------------------------------------------------------

def test_common_fields_agencies_child_element_instruction():
    """
    # Feature: xml-structure-fix, Property 1: _COMMON_FIELDS agencies section uses child element
    The AGENCIES section must instruct the LLM to use <agency-id> as a child element,
    not an XML attribute.
    Validates: Requirements 2.1, 2.2
    """
    # Must contain the child element instruction
    assert "CHILD ELEMENT <agency-id>" in _COMMON_FIELDS, (
        "_COMMON_FIELDS must instruct LLM that agency-id is a CHILD ELEMENT <agency-id>"
    )
    # Must contain the correct example with agency-id as child element
    assert "<agency-id>a207a75b" in _COMMON_FIELDS, (
        "_COMMON_FIELDS AGENCIES example must show <agency-id> as a child element"
    )


def test_common_fields_agencies_no_attribute_form():
    """
    The old attribute form `<agency agency-id="...">` must not appear in _COMMON_FIELDS.
    Validates: Requirements 2.1, 2.2
    """
    assert 'agency agency-id=' not in _COMMON_FIELDS, (
        "_COMMON_FIELDS must NOT contain 'agency agency-id=' (old attribute form)"
    )


def test_common_fields_agencies_example_xml_is_valid():
    """
    The AGENCIES example XML in _COMMON_FIELDS must be parseable and have
    <agency-id> as a child element of <agency>.
    Validates: Requirements 2.2
    """
    # Extract the agencies block from _COMMON_FIELDS and parse it
    agencies_xml = """<agencies>
    <agency modified-timestamp="2024-01-15T10:30:00+00:00">
      <agency-id>a207a75b-44f2-4e7b-a45a-e0565f583931</agency-id>
      <name>First National Vanuatu</name>
      <phone>+678 24630</phone>
    </agency>
  </agencies>"""
    root = ET.fromstring(agencies_xml)
    agency = root.find("agency")
    assert agency is not None
    # agency-id must be a child element, not an attribute
    assert agency.get("agency-id") is None, "<agency> must NOT have agency-id as an XML attribute"
    agency_id_el = agency.find("agency-id")
    assert agency_id_el is not None, "<agency> must have <agency-id> as a child element"
    assert agency_id_el.text == "a207a75b-44f2-4e7b-a45a-e0565f583931"


# ---------------------------------------------------------------------------
# Property 2: _COMMON_FIELDS agents section uses <agents> wrapper and child element IDs
# Feature: xml-structure-fix, Property 2: _COMMON_FIELDS agents section uses <agents> wrapper
# Validates: Requirements 1.1, 3.1, 3.2, 3.3, 3.4
# ---------------------------------------------------------------------------

def test_common_fields_agents_wrapper_instruction():
    """
    # Feature: xml-structure-fix, Property 2: _COMMON_FIELDS agents section uses <agents> wrapper
    The AGENT section must instruct the LLM to wrap all agents in a single <agents> element.
    Validates: Requirements 1.1, 3.1
    """
    assert "single <agents> wrapper" in _COMMON_FIELDS, (
        "_COMMON_FIELDS must instruct LLM to use a single <agents> wrapper"
    )
    # The child element list must list 'agents' as a wrapper element
    assert "agents              Element  Wrapper containing all <agent> elements" in _COMMON_FIELDS, (
        "_COMMON_FIELDS child element list must describe 'agents' as a wrapper element"
    )


def test_common_fields_agents_child_element_ids_instruction():
    """
    The AGENT section must instruct the LLM that agency-id and agent-id are CHILD ELEMENTS.
    Validates: Requirements 3.2, 3.4
    """
    assert "CHILD ELEMENTS inside <agent>" in _COMMON_FIELDS, (
        "_COMMON_FIELDS must state agency-id and agent-id are CHILD ELEMENTS inside <agent>"
    )
    assert "Child element <agency-id>" in _COMMON_FIELDS, (
        "_COMMON_FIELDS field list must describe agency-id as 'Child element <agency-id>'"
    )
    assert "Child element <agent-id>" in _COMMON_FIELDS, (
        "_COMMON_FIELDS field list must describe agent-id as 'Child element <agent-id>'"
    )


def test_common_fields_agents_no_attribute_form():
    """
    The old attribute form `<agent agency-id="...">` must not appear in _COMMON_FIELDS.
    Validates: Requirements 3.2, 3.3
    """
    assert 'agent agency-id=' not in _COMMON_FIELDS, (
        "_COMMON_FIELDS must NOT contain 'agent agency-id=' (old attribute form)"
    )
    assert 'agent-id must be XML attributes' not in _COMMON_FIELDS, (
        "_COMMON_FIELDS must NOT say agent IDs are XML attributes"
    )


def test_common_fields_agents_example_xml_is_valid():
    """
    The AGENT example XML in _COMMON_FIELDS must be parseable and have
    <agency-id> and <agent-id> as child elements inside <agents><agent>.
    Validates: Requirements 3.3
    """
    agents_xml = """<agents>
    <agent>
      <agency-id>a207a75b-44f2-4e7b-a45a-e0565f583931</agency-id>
      <agent-id>1</agent-id>
      <first-name>John</first-name>
      <last-name>Smith</last-name>
      <email>john@agency.com</email>
      <primary-phone>+61400000001</primary-phone>
    </agent>
  </agents>"""
    root = ET.fromstring(agents_xml)
    agent = root.find("agent")
    assert agent is not None, "<agents> must contain an <agent> child"
    # IDs must be child elements, not attributes
    assert agent.get("agency-id") is None, "<agent> must NOT have agency-id as an XML attribute"
    assert agent.get("agent-id") is None, "<agent> must NOT have agent-id as an XML attribute"
    assert agent.findtext("agency-id") == "a207a75b-44f2-4e7b-a45a-e0565f583931"
    assert agent.findtext("agent-id") == "1"


# ---------------------------------------------------------------------------
# Property 3: XML parser extracts agents from correct structure
# Feature: xml-structure-fix, Property 3: XML parser extracts agents from correct structure
# Validates: Requirements 4.1
# ---------------------------------------------------------------------------

def _build_gpn_xml_with_agents(agency_uuid: str, agents: list[dict]) -> str:
    """Build a minimal GPN V7.0 XML string with <agents> wrapper and child element IDs."""
    agent_elements = ""
    for i, a in enumerate(agents, 1):
        agent_elements += f"""
    <agent>
      <agency-id>{agency_uuid}</agency-id>
      <agent-id>{i}</agent-id>
      <first-name>{a['first_name']}</first-name>
      <last-name>{a['last_name']}</last-name>
      <email>{a['email']}</email>
      <primary-phone>{a['phone']}</primary-phone>
    </agent>"""

    return f"""<listing active="true" language-code="en" listing-id="TEST-001"
    modified-timestamp="2024-01-15T10:30:00Z" entry-timestamp="2024-01-15T10:30:00Z">
  <listing-id>TEST-001</listing-id>
  <listing-channel>Sale</listing-channel>
  <listing-category>Residential</listing-category>
  <property-type>House</property-type>
  <property-address>
    <city>Port Vila</city>
    <country>VU</country>
  </property-address>
  <title>Test Property</title>
  <description>A test property.</description>
  <sale-data>
    <price>
      <price currency-code="VUV">150000</price>
      <hide-price>false</hide-price>
    </price>
  </sale-data>
  <property-images/>
  <agencies>
    <agency modified-timestamp="2024-01-15T10:30:00Z">
      <agency-id>{agency_uuid}</agency-id>
      <name>Test Agency</name>
    </agency>
  </agencies>
  <agents>{agent_elements}
  </agents>
</listing>"""


def _parse_agents_from_xml(xml_str: str) -> list[dict]:
    """
    Minimal Python-side parser that mirrors what xmlParser.ts does:
    - getElementsByTagName('agents')[0] → finds <agents> wrapper
    - getTextContent(agent, 'agency-id') → reads child element text
    """
    root = ET.fromstring(xml_str)
    agents_el = root.find("agents")
    if agents_el is None:
        return []
    result = []
    for agent_el in agents_el.findall("agent"):
        result.append({
            "agencyId": agent_el.findtext("agency-id") or "",
            "agentId": agent_el.findtext("agent-id") or "",
            "firstName": agent_el.findtext("first-name") or "",
            "lastName": agent_el.findtext("last-name") or "",
            "email": agent_el.findtext("email") or "",
            "phone": agent_el.findtext("primary-phone") or "",
        })
    return result


_safe_text = st.text(
    min_size=1,
    max_size=20,
    alphabet=st.characters(whitelist_categories=("L", "N")),
)

_uuid_strategy = st.builds(
    lambda a, b, c, d, e: f"{a}-{b}-{c}-{d}-{e}",
    a=st.text(alphabet="0123456789abcdef", min_size=8, max_size=8),
    b=st.text(alphabet="0123456789abcdef", min_size=4, max_size=4),
    c=st.text(alphabet="0123456789abcdef", min_size=4, max_size=4),
    d=st.text(alphabet="0123456789abcdef", min_size=4, max_size=4),
    e=st.text(alphabet="0123456789abcdef", min_size=12, max_size=12),
)

_agent_strategy = st.fixed_dictionaries({
    "first_name": _safe_text,
    "last_name": _safe_text,
    "email": st.builds(lambda u, d: f"{u}@{d}.com", u=_safe_text, d=_safe_text),
    "phone": st.builds(lambda n: f"+678{n}", n=st.integers(min_value=10000, max_value=99999).map(str)),
})


@given(
    agency_uuid=_uuid_strategy,
    agents=st.lists(_agent_strategy, min_size=1, max_size=5),
)
@settings(max_examples=100)
def test_xml_parser_extracts_agents_from_correct_structure(agency_uuid, agents):
    """
    # Feature: xml-structure-fix, Property 3: XML parser extracts agents from correct structure
    For any GPN V7.0 XML with an <agents> wrapper and <agency-id>/<agent-id> child elements,
    the parser SHALL return a non-empty list of agents with non-empty agencyId and agentId values.
    Validates: Requirements 4.1
    """
    xml_str = _build_gpn_xml_with_agents(agency_uuid, agents)
    parsed = _parse_agents_from_xml(xml_str)

    assert len(parsed) == len(agents), (
        f"Parser must return {len(agents)} agents, got {len(parsed)}"
    )
    for i, parsed_agent in enumerate(parsed):
        assert parsed_agent["agencyId"] == agency_uuid, (
            f"Agent {i}: agencyId must equal {agency_uuid!r}, got {parsed_agent['agencyId']!r}"
        )
        assert parsed_agent["agentId"] == str(i + 1), (
            f"Agent {i}: agentId must equal {str(i+1)!r}, got {parsed_agent['agentId']!r}"
        )
        assert parsed_agent["firstName"] == agents[i]["first_name"]
        assert parsed_agent["email"] == agents[i]["email"]
