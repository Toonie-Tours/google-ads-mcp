# Toonie Tours additions to the Google Ads MCP server.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0

"""Campaign management tools: status, budgets, bid targets, negatives and RSAs.

Every tool follows the same two-step propose-and-confirm workflow as the
official mutate tools (labels, assets):

1. Call with ``validate_only=True`` (default). Google validates the change and
   the tool returns ``change_items`` (with the current values) and a
   ``checksum``. Nothing is changed.
2. Show the change to the user. Only after explicit approval, call again with
   the same parameters, ``validate_only=False`` and the ``checksum``.

Safety rules built in:
- Nothing is ever removed: statuses can only be ENABLED or PAUSED.
- New ads are created PAUSED unless ``status='ENABLED'`` is passed.
- Budget and bid-target changes larger than ``max_change_pct`` (default 30 %)
  are refused unless ``allow_large_change=True``.
- Negative keywords containing a protected brand term are refused.
"""

from enum import Enum
import os
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from ads_mcp import propose_and_confirm as pac
import ads_mcp.utils as utils

manage_mcp = FastMCP("manage")

_MICROS = 1_000_000

# Comma-separated list of brand terms that must never become negatives.
_PROTECTED_TERMS = [
    t.strip().lower()
    for t in os.environ.get(
        "GOOGLE_ADS_MCP_PROTECTED_TERMS", "toonie,toonietours"
    ).split(",")
    if t.strip()
]


class EntityType(str, Enum):
    """Entities whose status can be changed."""

    CAMPAIGN = "CAMPAIGN"
    AD_GROUP = "AD_GROUP"
    AD = "AD"
    KEYWORD = "KEYWORD"


class Status(str, Enum):
    """Allowed statuses (REMOVED is intentionally not supported)."""

    ENABLED = "ENABLED"
    PAUSED = "PAUSED"


class MatchType(str, Enum):
    """Keyword match types."""

    EXACT = "EXACT"
    PHRASE = "PHRASE"
    BROAD = "BROAD"


def _customer(customer_id: str | int) -> str:
    cleaned = utils.clean_customer_id(customer_id)
    if not cleaned:
        raise ToolError("Error: 'customer_id' must contain digits.")
    return cleaned


def _digits(value: str | int, name: str) -> str:
    cleaned = utils.clean_customer_id(value)
    if not cleaned:
        raise ToolError(f"Error: '{name}' must contain digits.")
    return cleaned


def _query(ga_client: Any, customer_id: str, gaql: str) -> list[Any]:
    service = utils.get_googleads_service_from_client(
        ga_client, "GoogleAdsService"
    )
    return list(service.search(customer_id=customer_id, query=gaql))


def _pct_change(old: float, new: float) -> float:
    if old == 0:
        return 100.0 if new else 0.0
    return abs(new - old) / old * 100.0


def _check_change_size(
    label: str,
    old: float,
    new: float,
    max_change_pct: float,
    allow_large_change: bool,
) -> None:
    change = _pct_change(old, new)
    if change > max_change_pct and not allow_large_change:
        raise ToolError(
            f"Error: {label} would change by {change:.0f}% "
            f"({old:g} -> {new:g}), more than the {max_change_pct:g}% limit. "
            "Split it into smaller steps or pass allow_large_change=True "
            "after the user explicitly approves a larger change."
        )


def _enum_name(value: Any) -> str:
    return getattr(value, "name", str(value))


# ---------------------------------------------------------------------------
# 1. Status: pause / enable
# ---------------------------------------------------------------------------


@manage_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False)
)
def set_status(
    customer_id: str | int,
    entity_type: EntityType,
    entity_id: str,
    status: Status,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Pauses or enables one campaign, ad group, ad or keyword. Never removes.

    Propose & Confirm: first call with validate_only=True (default), show the
    returned change_items to the user, and only after explicit approval call
    again with the same parameters, validate_only=False and the checksum.

    Args:
        customer_id: Google Ads customer ID (e.g. '8119701898').
        entity_type: CAMPAIGN, AD_GROUP, AD or KEYWORD.
        entity_id: For CAMPAIGN and AD_GROUP, the numeric ID. For AD and
            KEYWORD, the composite '{ad_group_id}~{ad_id or criterion_id}'.
        status: ENABLED or PAUSED.
        login_customer_id: Optional manager account ID.
        validate_only: True = propose only (default). False = commit.
        checksum: Checksum from the validate_only=True call (required to commit).
    """
    cid = _customer(customer_id)
    etype = (
        entity_type.value
        if isinstance(entity_type, Enum)
        else str(entity_type).upper()
    )
    new_status = status.value if isinstance(status, Enum) else str(status).upper()
    if new_status not in Status.__members__:
        raise ToolError("Error: status must be ENABLED or PAUSED.")

    eid = entity_id.strip()
    if etype in ("AD", "KEYWORD"):
        parts = eid.split("~")
        if len(parts) != 2 or not all(p.isdigit() for p in parts):
            raise ToolError(
                "Error: for AD and KEYWORD, entity_id must be "
                "'{ad_group_id}~{ad_id}' or '{ad_group_id}~{criterion_id}'."
            )
    else:
        eid = _digits(eid, "entity_id")

    config = {
        "CAMPAIGN": (
            "CampaignService",
            "CampaignOperation",
            "MutateCampaignsRequest",
            "mutate_campaigns",
            f"customers/{cid}/campaigns/{eid}",
            f"SELECT campaign.name, campaign.status FROM campaign "
            f"WHERE campaign.id = {eid}",
            lambda r: (r.campaign.name, r.campaign.status),
        ),
        "AD_GROUP": (
            "AdGroupService",
            "AdGroupOperation",
            "MutateAdGroupsRequest",
            "mutate_ad_groups",
            f"customers/{cid}/adGroups/{eid}",
            f"SELECT ad_group.name, ad_group.status FROM ad_group "
            f"WHERE ad_group.id = {eid}",
            lambda r: (r.ad_group.name, r.ad_group.status),
        ),
        "AD": (
            "AdGroupAdService",
            "AdGroupAdOperation",
            "MutateAdGroupAdsRequest",
            "mutate_ad_group_ads",
            f"customers/{cid}/adGroupAds/{eid}",
            None,
            lambda r: (
                f"{r.campaign.name} / {r.ad_group.name} / ad {r.ad_group_ad.ad.id}",
                r.ad_group_ad.status,
            ),
        ),
        "KEYWORD": (
            "AdGroupCriterionService",
            "AdGroupCriterionOperation",
            "MutateAdGroupCriteriaRequest",
            "mutate_ad_group_criteria",
            f"customers/{cid}/adGroupCriteria/{eid}",
            None,
            lambda r: (
                f"{r.campaign.name} / {r.ad_group.name} / "
                f"{r.ad_group_criterion.keyword.text}",
                r.ad_group_criterion.status,
            ),
        ),
    }
    if etype not in config:
        raise ToolError("Error: entity_type must be CAMPAIGN, AD_GROUP, AD or KEYWORD.")
    service_name, op_type, req_type, method, resource_name, gaql, reader = config[
        etype
    ]
    if etype == "AD":
        gid, aid = eid.split("~")
        gaql = (
            "SELECT campaign.name, ad_group.name, ad_group_ad.ad.id, "
            "ad_group_ad.status FROM ad_group_ad "
            f"WHERE ad_group.id = {gid} AND ad_group_ad.ad.id = {aid}"
        )
    elif etype == "KEYWORD":
        gid, kid = eid.split("~")
        gaql = (
            "SELECT campaign.name, ad_group.name, ad_group_criterion.keyword.text, "
            "ad_group_criterion.status FROM ad_group_criterion "
            f"WHERE ad_group.id = {gid} AND ad_group_criterion.criterion_id = {kid}"
        )

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    rows = _query(ga_client, cid, gaql)
    if not rows:
        raise ToolError(f"Error: {etype} {eid} not found in customer {cid}.")
    name, current = reader(rows[0])
    current_name = _enum_name(current)

    service = utils.get_googleads_service_from_client(ga_client, service_name)
    op = ga_client.get_type(op_type)
    op.update.resource_name = resource_name
    status_enum = {
        "CAMPAIGN": ga_client.enums.CampaignStatusEnum,
        "AD_GROUP": ga_client.enums.AdGroupStatusEnum,
        "AD": ga_client.enums.AdGroupAdStatusEnum,
        "KEYWORD": ga_client.enums.AdGroupCriterionStatusEnum,
    }[etype]
    op.update.status = getattr(status_enum, new_status)
    op.update_mask.paths.append("status")

    request = ga_client.get_type(req_type)
    request.customer_id = cid
    request.operations.append(op)

    change_items = pac.build_change_items(
        operation="UPDATE",
        entity_readable=etype.replace("_", " ").title(),
        primary_key_readable=f"{name} ({eid})",
        fields={"Status": new_status},
        original_fields={"Status": current_name},
    )
    payload = {
        "tool": "set_status",
        "entity_type": etype,
        "entity_id": eid,
        "status": new_status,
    }

    def _validate() -> None:
        request.validate_only = True
        getattr(service, method)(request=request)

    def _commit() -> str:
        request.validate_only = False
        getattr(service, method)(request=request)
        return f"{etype} '{name}' ({eid}): {current_name} -> {new_status}."

    return pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix=f"Failed to set {etype} status",
    )


# ---------------------------------------------------------------------------
# 2. Daily budget
# ---------------------------------------------------------------------------


@manage_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False)
)
def set_campaign_budget(
    customer_id: str | int,
    campaign_id: str | int,
    daily_budget: float,
    max_change_pct: float = 30.0,
    allow_large_change: bool = False,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Changes a campaign's daily budget (in the account currency, e.g. CAD 15.00).

    Refuses if the budget is shared with other campaigns, and refuses changes
    above max_change_pct (default 30%) unless allow_large_change=True.

    Propose & Confirm: validate_only=True first, show change_items, then commit
    with validate_only=False and the checksum after explicit user approval.

    Args:
        customer_id: Google Ads customer ID.
        campaign_id: Numeric campaign ID.
        daily_budget: New daily budget in account currency (not micros).
        max_change_pct: Largest allowed change in percent without override.
        allow_large_change: Set True only after the user approves a bigger step.
        login_customer_id: Optional manager account ID.
        validate_only: True = propose only (default). False = commit.
        checksum: Checksum from the validate_only=True call.
    """
    cid = _customer(customer_id)
    camp = _digits(campaign_id, "campaign_id")
    if daily_budget <= 0:
        raise ToolError("Error: daily_budget must be greater than 0.")

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    rows = _query(
        ga_client,
        cid,
        "SELECT campaign.name, campaign_budget.resource_name, "
        "campaign_budget.amount_micros, campaign_budget.reference_count "
        f"FROM campaign WHERE campaign.id = {camp}",
    )
    if not rows:
        raise ToolError(f"Error: campaign {camp} not found.")
    r = rows[0]
    if r.campaign_budget.reference_count > 1:
        raise ToolError(
            f"Error: the budget of '{r.campaign.name}' is shared by "
            f"{r.campaign_budget.reference_count} campaigns. Change it in the "
            "Google Ads interface or detach it first."
        )
    old = r.campaign_budget.amount_micros / _MICROS
    new = round(float(daily_budget), 2)
    _check_change_size(
        f"Budget of '{r.campaign.name}'", old, new, max_change_pct, allow_large_change
    )

    service = utils.get_googleads_service_from_client(
        ga_client, "CampaignBudgetService"
    )
    op = ga_client.get_type("CampaignBudgetOperation")
    op.update.resource_name = r.campaign_budget.resource_name
    op.update.amount_micros = int(round(new * _MICROS))
    op.update_mask.paths.append("amount_micros")
    request = ga_client.get_type("MutateCampaignBudgetsRequest")
    request.customer_id = cid
    request.operations.append(op)

    change_items = pac.build_change_items(
        operation="UPDATE",
        entity_readable="Campaign budget (daily)",
        primary_key_readable=f"{r.campaign.name} ({camp})",
        fields={"Daily budget": f"{new:.2f}"},
        original_fields={"Daily budget": f"{old:.2f}"},
    )
    payload = {
        "tool": "set_campaign_budget",
        "campaign_id": camp,
        "daily_budget": f"{new:.2f}",
        "allow_large_change": bool(allow_large_change),
    }

    def _validate() -> None:
        request.validate_only = True
        service.mutate_campaign_budgets(request=request)

    def _commit() -> str:
        request.validate_only = False
        service.mutate_campaign_budgets(request=request)
        return f"Budget of '{r.campaign.name}': {old:.2f} -> {new:.2f} per day."

    return pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix="Failed to change budget",
    )


# ---------------------------------------------------------------------------
# 3. Bid target (target CPA or target ROAS)
# ---------------------------------------------------------------------------


@manage_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False)
)
def set_bid_target(
    customer_id: str | int,
    campaign_id: str | int,
    target_cpa: float | None = None,
    target_roas_pct: float | None = None,
    max_change_pct: float = 30.0,
    allow_large_change: bool = False,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Changes the target CPA or target ROAS of a campaign's own Smart Bidding.

    Use target_cpa (account currency, e.g. 14.00) for campaigns on Maximize
    conversions / Target CPA, and target_roas_pct (e.g. 460 for 460%) for
    campaigns on Maximize conversion value / Target ROAS. Portfolio bid
    strategies are not supported.

    Propose & Confirm: validate_only=True first, show change_items, then commit
    with validate_only=False and the checksum after explicit user approval.

    Args:
        customer_id: Google Ads customer ID.
        campaign_id: Numeric campaign ID.
        target_cpa: New target cost per conversion, in account currency.
        target_roas_pct: New target ROAS in percent (460 = 4.6x).
        max_change_pct: Largest allowed change in percent without override.
        allow_large_change: Set True only after the user approves a bigger step.
        login_customer_id: Optional manager account ID.
        validate_only: True = propose only (default). False = commit.
        checksum: Checksum from the validate_only=True call.
    """
    cid = _customer(customer_id)
    camp = _digits(campaign_id, "campaign_id")
    if (target_cpa is None) == (target_roas_pct is None):
        raise ToolError("Error: pass exactly one of target_cpa or target_roas_pct.")

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    rows = _query(
        ga_client,
        cid,
        "SELECT campaign.name, campaign.bidding_strategy_type, "
        "campaign.bidding_strategy, "
        "campaign.maximize_conversions.target_cpa_micros, "
        "campaign.target_cpa.target_cpa_micros, "
        "campaign.maximize_conversion_value.target_roas, "
        "campaign.target_roas.target_roas "
        f"FROM campaign WHERE campaign.id = {camp}",
    )
    if not rows:
        raise ToolError(f"Error: campaign {camp} not found.")
    c = rows[0].campaign
    if c.bidding_strategy:
        raise ToolError(
            f"Error: '{c.name}' uses a portfolio bid strategy; change it in Google Ads."
        )
    strategy = _enum_name(c.bidding_strategy_type)

    op = ga_client.get_type("CampaignOperation")
    op.update.resource_name = f"customers/{cid}/campaigns/{camp}"

    if target_cpa is not None:
        new = round(float(target_cpa), 2)
        if new <= 0:
            raise ToolError("Error: target_cpa must be greater than 0.")
        if strategy == "MAXIMIZE_CONVERSIONS":
            old = c.maximize_conversions.target_cpa_micros / _MICROS
            op.update.maximize_conversions.target_cpa_micros = int(round(new * _MICROS))
            op.update_mask.paths.append("maximize_conversions.target_cpa_micros")
        elif strategy == "TARGET_CPA":
            old = c.target_cpa.target_cpa_micros / _MICROS
            op.update.target_cpa.target_cpa_micros = int(round(new * _MICROS))
            op.update_mask.paths.append("target_cpa.target_cpa_micros")
        else:
            raise ToolError(
                f"Error: '{c.name}' uses {strategy}; target_cpa only applies to "
                "MAXIMIZE_CONVERSIONS or TARGET_CPA."
            )
        label, old_txt, new_txt = "Target CPA", f"{old:.2f}", f"{new:.2f}"
        if old:
            _check_change_size(
                f"Target CPA of '{c.name}'", old, new, max_change_pct, allow_large_change
            )
    else:
        new = round(float(target_roas_pct), 1)
        if new <= 0:
            raise ToolError("Error: target_roas_pct must be greater than 0.")
        if strategy == "MAXIMIZE_CONVERSION_VALUE":
            old = c.maximize_conversion_value.target_roas * 100
            op.update.maximize_conversion_value.target_roas = new / 100
            op.update_mask.paths.append("maximize_conversion_value.target_roas")
        elif strategy == "TARGET_ROAS":
            old = c.target_roas.target_roas * 100
            op.update.target_roas.target_roas = new / 100
            op.update_mask.paths.append("target_roas.target_roas")
        else:
            raise ToolError(
                f"Error: '{c.name}' uses {strategy}; target_roas_pct only applies "
                "to MAXIMIZE_CONVERSION_VALUE or TARGET_ROAS."
            )
        label, old_txt, new_txt = "Target ROAS", f"{old:.0f}%", f"{new:.0f}%"
        if old:
            _check_change_size(
                f"Target ROAS of '{c.name}'", old, new, max_change_pct, allow_large_change
            )

    service = utils.get_googleads_service_from_client(ga_client, "CampaignService")
    request = ga_client.get_type("MutateCampaignsRequest")
    request.customer_id = cid
    request.operations.append(op)

    change_items = pac.build_change_items(
        operation="UPDATE",
        entity_readable=f"Campaign bid target ({strategy})",
        primary_key_readable=f"{c.name} ({camp})",
        fields={label: new_txt},
        original_fields={label: old_txt if old else "not set"},
    )
    payload = {
        "tool": "set_bid_target",
        "campaign_id": camp,
        "target_cpa": target_cpa,
        "target_roas_pct": target_roas_pct,
        "allow_large_change": bool(allow_large_change),
    }

    def _validate() -> None:
        request.validate_only = True
        service.mutate_campaigns(request=request)

    def _commit() -> str:
        request.validate_only = False
        service.mutate_campaigns(request=request)
        return f"{label} of '{c.name}': {old_txt} -> {new_txt}."

    return pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix="Failed to change bid target",
    )


# ---------------------------------------------------------------------------
# 4. Negative keywords (campaign level)
# ---------------------------------------------------------------------------


@manage_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False)
)
def add_negative_keywords(
    customer_id: str | int,
    campaign_id: str | int,
    keywords: list[str],
    match_type: MatchType = MatchType.PHRASE,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Adds campaign-level negative keywords (max 50 per call).

    Refuses any keyword containing a protected brand term (by default
    'toonie'). Before proposing, check that the term is not something we sell
    and not a 'near me' search on rentals, bike or scooter campaigns.

    Propose & Confirm: validate_only=True first, show change_items, then commit
    with validate_only=False and the checksum after explicit user approval.

    Args:
        customer_id: Google Ads customer ID.
        campaign_id: Numeric campaign ID.
        keywords: Keyword texts to exclude.
        match_type: EXACT, PHRASE (default) or BROAD.
        login_customer_id: Optional manager account ID.
        validate_only: True = propose only (default). False = commit.
        checksum: Checksum from the validate_only=True call.
    """
    cid = _customer(customer_id)
    camp = _digits(campaign_id, "campaign_id")
    cleaned = sorted({k.strip().lower() for k in keywords if k and k.strip()})
    if not cleaned:
        raise ToolError("Error: keywords must contain at least one term.")
    if len(cleaned) > 50:
        raise ToolError("Error: max 50 keywords per call.")
    blocked = [k for k in cleaned if any(t in k.replace(" ", "") for t in _PROTECTED_TERMS)]
    if blocked:
        raise ToolError(
            f"Error: protected brand terms cannot be negatives: {', '.join(blocked)}"
        )
    mt = match_type.value if isinstance(match_type, Enum) else str(match_type).upper()

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    rows = _query(ga_client, cid, f"SELECT campaign.name FROM campaign WHERE campaign.id = {camp}")
    if not rows:
        raise ToolError(f"Error: campaign {camp} not found.")
    camp_name = rows[0].campaign.name

    service = utils.get_googleads_service_from_client(
        ga_client, "CampaignCriterionService"
    )
    request = ga_client.get_type("MutateCampaignCriteriaRequest")
    request.customer_id = cid
    for kw in cleaned:
        op = ga_client.get_type("CampaignCriterionOperation")
        crit = op.create
        crit.campaign = f"customers/{cid}/campaigns/{camp}"
        crit.negative = True
        crit.keyword.text = kw
        crit.keyword.match_type = getattr(ga_client.enums.KeywordMatchTypeEnum, mt)
        request.operations.append(op)

    change_items = [
        pac.ChangeItem(
            operation="CREATE",
            entity_readable=f"Negative keyword ({mt})",
            primary_key_readable=f"{camp_name} ({camp})",
            field_readable="Keyword",
            value_readable=kw,
        )
        for kw in cleaned
    ]
    payload = {
        "tool": "add_negative_keywords",
        "campaign_id": camp,
        "keywords": cleaned,
        "match_type": mt,
    }

    def _validate() -> None:
        request.validate_only = True
        service.mutate_campaign_criteria(request=request)

    def _commit() -> str:
        request.validate_only = False
        service.mutate_campaign_criteria(request=request)
        return f"Added {len(cleaned)} negative keyword(s) ({mt}) to '{camp_name}'."

    return pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix="Failed to add negative keywords",
    )


# ---------------------------------------------------------------------------
# 5. Responsive search ads: create and edit
# ---------------------------------------------------------------------------


def _check_rsa_text(headlines: list[str], descriptions: list[str]) -> None:
    if not 3 <= len(headlines) <= 15:
        raise ToolError("Error: a responsive search ad needs 3 to 15 headlines.")
    if not 2 <= len(descriptions) <= 4:
        raise ToolError("Error: a responsive search ad needs 2 to 4 descriptions.")
    long_h = [h for h in headlines if len(h) > 30]
    long_d = [d for d in descriptions if len(d) > 90]
    if long_h or long_d:
        raise ToolError(
            "Error: text too long. Headlines max 30 characters: "
            f"{long_h or 'ok'}. Descriptions max 90: {long_d or 'ok'}."
        )
    if len({h.lower() for h in headlines}) != len(headlines):
        raise ToolError("Error: headlines must be unique.")


def _fill_rsa(ga_client: Any, ad: Any, headlines: list[str], descriptions: list[str], path1: str | None, path2: str | None) -> None:
    for text in headlines:
        asset = ga_client.get_type("AdTextAsset")
        asset.text = text
        ad.responsive_search_ad.headlines.append(asset)
    for text in descriptions:
        asset = ga_client.get_type("AdTextAsset")
        asset.text = text
        ad.responsive_search_ad.descriptions.append(asset)
    if path1:
        ad.responsive_search_ad.path1 = path1[:15]
    if path2:
        ad.responsive_search_ad.path2 = path2[:15]


@manage_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False)
)
def create_responsive_search_ad(
    customer_id: str | int,
    ad_group_id: str | int,
    headlines: list[str],
    descriptions: list[str],
    final_url: str,
    path1: str | None = None,
    path2: str | None = None,
    status: Status = Status.PAUSED,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Creates a responsive search ad in an ad group (PAUSED by default).

    Before writing the text, read the tour page on toonietours.ca: prices,
    durations, meeting points and review claims must match it. Never say
    'free' on paid tours.

    Propose & Confirm: validate_only=True first, show change_items, then commit
    with validate_only=False and the checksum after explicit user approval.

    Args:
        customer_id: Google Ads customer ID.
        ad_group_id: Numeric ad group ID.
        headlines: 3 to 15 headlines, max 30 characters each, unique.
        descriptions: 2 to 4 descriptions, max 90 characters each.
        final_url: Landing page (the tour page on toonietours.ca).
        path1: Optional display path 1 (max 15 characters).
        path2: Optional display path 2 (max 15 characters).
        status: PAUSED (default) or ENABLED.
        login_customer_id: Optional manager account ID.
        validate_only: True = propose only (default). False = commit.
        checksum: Checksum from the validate_only=True call.
    """
    cid = _customer(customer_id)
    gid = _digits(ad_group_id, "ad_group_id")
    headlines = [h.strip() for h in headlines if h and h.strip()]
    descriptions = [d.strip() for d in descriptions if d and d.strip()]
    _check_rsa_text(headlines, descriptions)
    if not final_url.startswith("https://"):
        raise ToolError("Error: final_url must start with https://")
    st = status.value if isinstance(status, Enum) else str(status).upper()

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    rows = _query(
        ga_client,
        cid,
        f"SELECT campaign.name, ad_group.name FROM ad_group WHERE ad_group.id = {gid}",
    )
    if not rows:
        raise ToolError(f"Error: ad group {gid} not found.")
    where = f"{rows[0].campaign.name} / {rows[0].ad_group.name} ({gid})"

    service = utils.get_googleads_service_from_client(ga_client, "AdGroupAdService")
    op = ga_client.get_type("AdGroupAdOperation")
    aga = op.create
    aga.ad_group = f"customers/{cid}/adGroups/{gid}"
    aga.status = getattr(ga_client.enums.AdGroupAdStatusEnum, st)
    aga.ad.final_urls.append(final_url)
    _fill_rsa(ga_client, aga.ad, headlines, descriptions, path1, path2)
    request = ga_client.get_type("MutateAdGroupAdsRequest")
    request.customer_id = cid
    request.operations.append(op)

    change_items = pac.build_change_items(
        operation="CREATE",
        entity_readable="Responsive search ad",
        primary_key_readable=where,
        fields={
            "Status": st,
            "Final URL": final_url,
            "Path": "/".join(p for p in (path1, path2) if p) or None,
            "Headlines": headlines,
            "Descriptions": descriptions,
        },
    )
    payload = {
        "tool": "create_responsive_search_ad",
        "ad_group_id": gid,
        "headlines": headlines,
        "descriptions": descriptions,
        "final_url": final_url,
        "path1": path1,
        "path2": path2,
        "status": st,
    }

    def _validate() -> None:
        request.validate_only = True
        service.mutate_ad_group_ads(request=request)

    def _commit() -> str:
        request.validate_only = False
        resp = service.mutate_ad_group_ads(request=request)
        return (
            f"Created responsive search ad ({st}) in {where}: "
            f"{resp.results[0].resource_name}"
        )

    return pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix="Failed to create responsive search ad",
    )


@manage_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False)
)
def update_responsive_search_ad(
    customer_id: str | int,
    ad_id: str | int,
    headlines: list[str] | None = None,
    descriptions: list[str] | None = None,
    final_url: str | None = None,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Edits the text or final URL of an existing responsive search ad.

    The lists given REPLACE the current headlines / descriptions completely
    (pass all of them, changed and unchanged). Pinned positions are dropped.
    Editing an ad sends it back to Google review and resets its stats history
    for the changed assets.

    Propose & Confirm: validate_only=True first, show change_items (old and
    new), then commit with validate_only=False and the checksum after
    explicit user approval.

    Args:
        customer_id: Google Ads customer ID.
        ad_id: Numeric ad ID (ad_group_ad.ad.id).
        headlines: Full new list of 3-15 headlines (max 30 chars), optional.
        descriptions: Full new list of 2-4 descriptions (max 90 chars), optional.
        final_url: New landing page, optional.
        login_customer_id: Optional manager account ID.
        validate_only: True = propose only (default). False = commit.
        checksum: Checksum from the validate_only=True call.
    """
    cid = _customer(customer_id)
    aid = _digits(ad_id, "ad_id")
    if headlines is None and descriptions is None and final_url is None:
        raise ToolError("Error: pass headlines, descriptions and/or final_url.")

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    rows = _query(
        ga_client,
        cid,
        "SELECT campaign.name, ad_group.name, ad_group_ad.ad.type, "
        "ad_group_ad.ad.final_urls, "
        "ad_group_ad.ad.responsive_search_ad.headlines, "
        "ad_group_ad.ad.responsive_search_ad.descriptions "
        f"FROM ad_group_ad WHERE ad_group_ad.ad.id = {aid}",
    )
    if not rows:
        raise ToolError(f"Error: ad {aid} not found.")
    r = rows[0]
    if _enum_name(r.ad_group_ad.ad.type_) != "RESPONSIVE_SEARCH_AD":
        raise ToolError("Error: only responsive search ads can be edited with this tool.")
    rsa = r.ad_group_ad.ad.responsive_search_ad
    old_h = [a.text for a in rsa.headlines]
    old_d = [a.text for a in rsa.descriptions]
    old_url = list(r.ad_group_ad.ad.final_urls)

    new_h = [h.strip() for h in headlines if h and h.strip()] if headlines is not None else old_h
    new_d = [d.strip() for d in descriptions if d and d.strip()] if descriptions is not None else old_d
    _check_rsa_text(new_h, new_d)
    if final_url is not None and not final_url.startswith("https://"):
        raise ToolError("Error: final_url must start with https://")

    service = utils.get_googleads_service_from_client(ga_client, "AdService")
    op = ga_client.get_type("AdOperation")
    ad = op.update
    ad.resource_name = f"customers/{cid}/ads/{aid}"
    if headlines is not None or descriptions is not None:
        _fill_rsa(ga_client, ad, new_h, new_d, None, None)
        if headlines is not None:
            op.update_mask.paths.append("responsive_search_ad.headlines")
        if descriptions is not None:
            op.update_mask.paths.append("responsive_search_ad.descriptions")
    if final_url is not None:
        ad.final_urls.append(final_url)
        op.update_mask.paths.append("final_urls")
    request = ga_client.get_type("MutateAdsRequest")
    request.customer_id = cid
    request.operations.append(op)

    fields: dict[str, Any] = {}
    originals: dict[str, Any] = {}
    if headlines is not None:
        fields["Headlines"], originals["Headlines"] = new_h, old_h
    if descriptions is not None:
        fields["Descriptions"], originals["Descriptions"] = new_d, old_d
    if final_url is not None:
        fields["Final URL"], originals["Final URL"] = final_url, ", ".join(old_url)
    change_items = pac.build_change_items(
        operation="UPDATE",
        entity_readable="Responsive search ad",
        primary_key_readable=f"{r.campaign.name} / {r.ad_group.name} / ad {aid}",
        fields=fields,
        original_fields=originals,
    )
    payload = {
        "tool": "update_responsive_search_ad",
        "ad_id": aid,
        "headlines": new_h if headlines is not None else None,
        "descriptions": new_d if descriptions is not None else None,
        "final_url": final_url,
    }

    def _validate() -> None:
        request.validate_only = True
        service.mutate_ads(request=request)

    def _commit() -> str:
        request.validate_only = False
        service.mutate_ads(request=request)
        return f"Updated responsive search ad {aid} ({', '.join(fields)})."

    return pac.propose_and_confirm(
        customer_id=cid,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix="Failed to update responsive search ad",
    )
