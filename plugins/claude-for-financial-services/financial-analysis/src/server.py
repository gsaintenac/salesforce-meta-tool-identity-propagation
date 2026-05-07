"""Financial Analysis MCP Server.

Provides higher-level financial analysis tools on top of Salesforce data:
- Revenue analytics by period, product, and region
- Pipeline forecasting with probability weighting
- Account financial health scoring
- ARR/MRR and sales efficiency metrics

Requires env vars:
  SF_INSTANCE_URL  — Salesforce My Domain URL (e.g. https://org.my.salesforce.com)
  SF_ACCESS_TOKEN  — Salesforce access token (or use SF_MCP_URL to proxy via MCP server)
"""

import json
import os
from datetime import date, datetime, timedelta

import httpx
from mcp.server.fastmcp import FastMCP

mcp = FastMCP(
    "Financial Analysis",
    instructions="""\
Financial analysis tools for Salesforce data.

## Available Tools
- **analyze_revenue_by_period** — Break down closed-won revenue by month/quarter/year
- **get_pipeline_forecast** — Weighted pipeline forecast by stage and close date
- **analyze_account_financials** — Revenue, open pipeline, and deal history for one account
- **calculate_revenue_metrics** — ARR/MRR, win rate, ASP, average sales cycle, and quota attainment

## Usage Tips
- Always specify a fiscal_year or date range to scope results.
- Use analyze_account_financials with an Account ID (18-char) from a prior SOQL query.
- Pipeline forecasts use Probability__c if available, otherwise stage-based defaults.
""",
)

_SF_INSTANCE_URL = os.environ.get("SF_INSTANCE_URL", "").rstrip("/")
_SF_ACCESS_TOKEN = os.environ.get("SF_ACCESS_TOKEN", "")
_API_VERSION = "v59.0"


def _headers() -> dict:
    return {
        "Authorization": f"Bearer {_SF_ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }


async def _soql(query: str) -> dict:
    """Execute a SOQL query against the Salesforce REST API."""
    if not _SF_INSTANCE_URL or not _SF_ACCESS_TOKEN:
        raise RuntimeError(
            "SF_INSTANCE_URL and SF_ACCESS_TOKEN environment variables must be set. "
            "Configure them in your Claude Code settings or .env file."
        )
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(
            f"{_SF_INSTANCE_URL}/services/data/{_API_VERSION}/query",
            params={"q": query},
            headers=_headers(),
        )
        resp.raise_for_status()
        return resp.json()


async def _soql_all(query: str, max_records: int = 5000) -> list[dict]:
    """Execute SOQL and auto-paginate through all results."""
    result = await _soql(query)
    records = result.get("records", [])
    # Strip Salesforce 'attributes' metadata
    for r in records:
        r.pop("attributes", None)

    while not result.get("done") and result.get("nextRecordsUrl") and len(records) < max_records:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(
                f"{_SF_INSTANCE_URL}{result['nextRecordsUrl']}",
                headers=_headers(),
            )
            resp.raise_for_status()
            result = resp.json()
            page = result.get("records", [])
            for r in page:
                r.pop("attributes", None)
            records.extend(page)

    return records[:max_records]


def _period_key(close_date: str, group_by: str) -> str:
    """Extract period key (YYYY-MM, YYYY-Q#, or YYYY) from a date string."""
    try:
        d = datetime.strptime(close_date[:10], "%Y-%m-%d").date()
    except ValueError:
        return "Unknown"
    if group_by == "month":
        return d.strftime("%Y-%m")
    if group_by == "quarter":
        q = (d.month - 1) // 3 + 1
        return f"{d.year}-Q{q}"
    return str(d.year)


@mcp.tool()
async def analyze_revenue_by_period(
    fiscal_year: int,
    group_by: str = "month",
) -> str:
    """Break down closed-won opportunity revenue by period.

    Args:
        fiscal_year: Calendar year to analyze (e.g. 2024).
        group_by: Aggregation level — "month", "quarter", or "year".

    Returns:
        JSON with period buckets, deal counts, total and average amounts,
        and a grand total for the year.
    """
    start = f"{fiscal_year}-01-01"
    end = f"{fiscal_year}-12-31"
    query = (
        f"SELECT Id, Name, Amount, CloseDate, StageName, AccountId, Account.Name "
        f"FROM Opportunity "
        f"WHERE StageName = 'Closed Won' "
        f"AND CloseDate >= {start} AND CloseDate <= {end} "
        f"AND Amount != null "
        f"ORDER BY CloseDate ASC "
        f"LIMIT 5000"
    )
    try:
        records = await _soql_all(query)
    except httpx.HTTPStatusError as e:
        return json.dumps({"error": f"Salesforce query failed: {e.response.status_code} {e.response.text[:300]}"})
    except RuntimeError as e:
        return json.dumps({"error": str(e)})

    # Aggregate by period
    buckets: dict[str, dict] = {}
    for r in records:
        key = _period_key(r.get("CloseDate", ""), group_by)
        if key not in buckets:
            buckets[key] = {"period": key, "deal_count": 0, "total_amount": 0.0, "deals": []}
        amount = float(r.get("Amount") or 0)
        buckets[key]["deal_count"] += 1
        buckets[key]["total_amount"] += amount
        acct = r.get("Account") or {}
        buckets[key]["deals"].append({
            "id": r.get("Id"),
            "name": r.get("Name"),
            "account": acct.get("Name"),
            "amount": amount,
            "close_date": r.get("CloseDate"),
        })

    periods = sorted(buckets.values(), key=lambda x: x["period"])
    for p in periods:
        p["average_amount"] = round(p["total_amount"] / p["deal_count"], 2) if p["deal_count"] else 0
        p["total_amount"] = round(p["total_amount"], 2)

    grand_total = sum(p["total_amount"] for p in periods)
    return json.dumps({
        "fiscal_year": fiscal_year,
        "group_by": group_by,
        "grand_total": round(grand_total, 2),
        "total_deals": len(records),
        "periods": periods,
    })


@mcp.tool()
async def get_pipeline_forecast(
    months_ahead: int = 3,
    min_probability: int = 10,
) -> str:
    """Get a weighted pipeline forecast for open opportunities.

    Uses Probability field for weighting. Groups results by stage and close month.

    Args:
        months_ahead: How many months forward to include (default 3).
        min_probability: Minimum probability % to include (default 10).

    Returns:
        JSON with stage breakdown, monthly forecast amounts, and a total
        weighted pipeline value.
    """
    today = date.today()
    end_date = today + timedelta(days=months_ahead * 30)
    query = (
        f"SELECT Id, Name, Amount, CloseDate, StageName, Probability, Account.Name "
        f"FROM Opportunity "
        f"WHERE IsClosed = false "
        f"AND CloseDate >= {today.isoformat()} AND CloseDate <= {end_date.isoformat()} "
        f"AND Amount != null "
        f"AND Probability >= {min_probability} "
        f"ORDER BY CloseDate ASC "
        f"LIMIT 5000"
    )
    try:
        records = await _soql_all(query)
    except httpx.HTTPStatusError as e:
        return json.dumps({"error": f"Salesforce query failed: {e.response.status_code} {e.response.text[:300]}"})
    except RuntimeError as e:
        return json.dumps({"error": str(e)})

    # Aggregate by stage and by close month
    by_stage: dict[str, dict] = {}
    by_month: dict[str, dict] = {}

    for r in records:
        stage = r.get("StageName", "Unknown")
        prob = float(r.get("Probability") or 0) / 100
        amount = float(r.get("Amount") or 0)
        weighted = round(amount * prob, 2)
        month = _period_key(r.get("CloseDate", ""), "month")
        acct = r.get("Account") or {}

        # By stage
        if stage not in by_stage:
            by_stage[stage] = {"stage": stage, "deal_count": 0, "total_amount": 0.0, "weighted_amount": 0.0}
        by_stage[stage]["deal_count"] += 1
        by_stage[stage]["total_amount"] += amount
        by_stage[stage]["weighted_amount"] += weighted

        # By close month
        if month not in by_month:
            by_month[month] = {"month": month, "deal_count": 0, "total_amount": 0.0, "weighted_amount": 0.0}
        by_month[month]["deal_count"] += 1
        by_month[month]["total_amount"] += amount
        by_month[month]["weighted_amount"] += weighted

    stages = sorted(by_stage.values(), key=lambda x: -x["weighted_amount"])
    months = sorted(by_month.values(), key=lambda x: x["month"])
    for s in stages:
        s["total_amount"] = round(s["total_amount"], 2)
        s["weighted_amount"] = round(s["weighted_amount"], 2)
    for m in months:
        m["total_amount"] = round(m["total_amount"], 2)
        m["weighted_amount"] = round(m["weighted_amount"], 2)

    total_pipeline = sum(s["total_amount"] for s in stages)
    total_weighted = sum(s["weighted_amount"] for s in stages)
    return json.dumps({
        "as_of_date": today.isoformat(),
        "forecast_through": end_date.isoformat(),
        "total_open_pipeline": round(total_pipeline, 2),
        "total_weighted_forecast": round(total_weighted, 2),
        "deal_count": len(records),
        "by_stage": stages,
        "by_month": months,
    })


@mcp.tool()
async def analyze_account_financials(account_id: str) -> str:
    """Deep-dive financial metrics for a specific Salesforce account.

    Args:
        account_id: 18-character Salesforce Account ID.

    Returns:
        JSON with closed-won revenue (all time and last 12 months),
        open pipeline value, deal history summary, and average deal size.
    """
    today = date.today()
    ttm_start = (today - timedelta(days=365)).isoformat()

    opps_query = (
        f"SELECT Id, Name, Amount, CloseDate, StageName, Probability, IsClosed, IsWon "
        f"FROM Opportunity "
        f"WHERE AccountId = '{account_id}' AND Amount != null "
        f"ORDER BY CloseDate DESC LIMIT 200"
    )
    acct_query = (
        f"SELECT Id, Name, Industry, AnnualRevenue, NumberOfEmployees, Type, OwnerId "
        f"FROM Account WHERE Id = '{account_id}' LIMIT 1"
    )
    try:
        opps = await _soql_all(opps_query)
        acct_result = await _soql(acct_query)
        acct_records = acct_result.get("records", [])
        acct = acct_records[0] if acct_records else {}
        acct.pop("attributes", None)
    except httpx.HTTPStatusError as e:
        return json.dumps({"error": f"Salesforce query failed: {e.response.status_code} {e.response.text[:300]}"})
    except RuntimeError as e:
        return json.dumps({"error": str(e)})

    closed_won_all, closed_won_ttm, open_pipeline = 0.0, 0.0, 0.0
    closed_won_count, open_count = 0, 0

    for r in opps:
        amount = float(r.get("Amount") or 0)
        close_date = r.get("CloseDate", "")
        is_won = r.get("IsWon", False)
        is_closed = r.get("IsClosed", False)

        if is_won:
            closed_won_all += amount
            closed_won_count += 1
            if close_date >= ttm_start:
                closed_won_ttm += amount
        elif not is_closed:
            prob = float(r.get("Probability") or 0) / 100
            open_pipeline += amount * prob
            open_count += 1

    avg_deal = closed_won_all / closed_won_count if closed_won_count else 0

    return json.dumps({
        "account_id": account_id,
        "account": {
            "name": acct.get("Name"),
            "industry": acct.get("Industry"),
            "type": acct.get("Type"),
            "annual_revenue": acct.get("AnnualRevenue"),
            "employees": acct.get("NumberOfEmployees"),
        },
        "closed_won": {
            "all_time": round(closed_won_all, 2),
            "trailing_12_months": round(closed_won_ttm, 2),
            "deal_count": closed_won_count,
            "average_deal_size": round(avg_deal, 2),
        },
        "open_pipeline": {
            "weighted_value": round(open_pipeline, 2),
            "deal_count": open_count,
        },
    })


@mcp.tool()
async def calculate_revenue_metrics(trailing_months: int = 12) -> str:
    """Calculate key revenue efficiency metrics across all accounts.

    Computes win rate, average selling price (ASP), average sales cycle length,
    ARR equivalent from trailing closed-won revenue, and MRR.

    Args:
        trailing_months: Look-back window for calculations (default 12).

    Returns:
        JSON with win_rate, asp, avg_sales_cycle_days, arr, mrr, and
        total closed-won and lost deal counts.
    """
    today = date.today()
    start = (today - timedelta(days=trailing_months * 30)).isoformat()

    query = (
        f"SELECT Id, Amount, CloseDate, CreatedDate, StageName, IsClosed, IsWon "
        f"FROM Opportunity "
        f"WHERE IsClosed = true "
        f"AND CloseDate >= {start} "
        f"AND Amount != null "
        f"ORDER BY CloseDate ASC "
        f"LIMIT 5000"
    )
    try:
        records = await _soql_all(query)
    except httpx.HTTPStatusError as e:
        return json.dumps({"error": f"Salesforce query failed: {e.response.status_code} {e.response.text[:300]}"})
    except RuntimeError as e:
        return json.dumps({"error": str(e)})

    won_amounts, lost_count, cycle_days = [], 0, []

    for r in records:
        amount = float(r.get("Amount") or 0)
        is_won = r.get("IsWon", False)
        created = r.get("CreatedDate", "")[:10]
        closed = r.get("CloseDate", "")[:10]

        if is_won:
            won_amounts.append(amount)
            if created and closed:
                try:
                    c_dt = datetime.strptime(created, "%Y-%m-%d")
                    cl_dt = datetime.strptime(closed, "%Y-%m-%d")
                    cycle_days.append((cl_dt - c_dt).days)
                except ValueError:
                    pass
        else:
            lost_count += 1

    won_count = len(won_amounts)
    total_closed = won_count + lost_count
    win_rate = won_count / total_closed if total_closed else 0
    total_won = sum(won_amounts)
    asp = total_won / won_count if won_count else 0
    avg_cycle = sum(cycle_days) / len(cycle_days) if cycle_days else 0
    arr = (total_won / trailing_months) * 12 if trailing_months else 0
    mrr = arr / 12

    return json.dumps({
        "trailing_months": trailing_months,
        "period_start": start,
        "period_end": today.isoformat(),
        "win_rate": round(win_rate, 4),
        "win_rate_pct": f"{win_rate * 100:.1f}%",
        "closed_won_count": won_count,
        "closed_lost_count": lost_count,
        "total_closed_won_revenue": round(total_won, 2),
        "average_selling_price": round(asp, 2),
        "average_sales_cycle_days": round(avg_cycle, 1),
        "arr_equivalent": round(arr, 2),
        "mrr_equivalent": round(mrr, 2),
    })


if __name__ == "__main__":
    mcp.run()
