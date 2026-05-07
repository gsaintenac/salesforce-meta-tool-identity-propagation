"""Salesforce Financial Services Cloud (FSC) plugin for the Salesforce MCP server.

Adds domain-specific tools for FSC objects: financial accounts, holdings, goals,
insurance policies, transactions, and referrals.
"""

import json
import logging
import time

import httpx

log = logging.getLogger("salesforce_mcp.fsc")


def _fsc_error_response(e: httpx.HTTPStatusError) -> str:
    status = e.response.status_code
    try:
        body = e.response.json()
        if isinstance(body, list) and body:
            sf_err = body[0]
            return json.dumps({
                "success": False,
                "errorCode": sf_err.get("errorCode", "UNKNOWN"),
                "message": sf_err.get("message", str(e)),
                "httpStatus": status,
            })
    except Exception:
        pass
    return json.dumps({"success": False, "errorCode": "HTTP_ERROR", "message": str(e), "httpStatus": status})


def _strip_attributes(obj):
    if isinstance(obj, dict):
        obj.pop("attributes", None)
        for v in obj.values():
            _strip_attributes(v)
    elif isinstance(obj, list):
        for item in obj:
            _strip_attributes(item)


def register(mcp, sf):
    """Register FSC tools on the given FastMCP instance."""

    @mcp.tool()
    async def list_financial_accounts(
        contact_id: str,
        account_type: str | None = None,
    ) -> str:
        """List Financial Services Cloud financial accounts owned by a client contact.

        Args:
            contact_id: Salesforce Contact record ID (18-char) for the client.
            account_type: Optional FSC account type filter, e.g. "Checking", "Savings",
                "Investment", "Retirement", "CreditCard", "Loan". Omit to return all types.

        Returns:
            JSON with totalSize and records (Id, Name, FinancialAccountType,
            Balance, Status, PrimaryOwner.Name).
        """
        log.info("tool=list_financial_accounts contact=%s type=%s", contact_id, account_type)
        t0 = time.monotonic()

        type_filter = f" AND FinancialAccountType = '{account_type}'" if account_type else ""
        soql = (
            "SELECT Id, Name, FinancialAccountType, Balance, Status, "
            "PrimaryOwner.Name, CurrencyIsoCode "
            f"FROM FinancialAccount "
            f"WHERE PrimaryOwner.Id = '{contact_id}'{type_filter} "
            "ORDER BY Balance DESC NULLS LAST LIMIT 200"
        )
        try:
            result = await sf.query(soql)
        except httpx.HTTPStatusError as e:
            return _fsc_error_response(e)

        records = result.get("records", [])
        _strip_attributes(records)
        log.info("tool=list_financial_accounts done count=%d elapsed=%.1fs", len(records), time.monotonic() - t0)
        return json.dumps({"totalSize": result.get("totalSize", len(records)), "records": records})

    @mcp.tool()
    async def get_portfolio_summary(contact_id: str) -> str:
        """Get a high-level portfolio summary for a client: accounts, total balance, and goals.

        Runs three parallel SOQL queries to aggregate financial account balances,
        count active financial goals, and list top holdings by market value.

        Args:
            contact_id: Salesforce Contact record ID (18-char) for the client.

        Returns:
            JSON with totalBalance, accountCount, accounts (summary), goalCount,
            topHoldings (up to 10 by market value).
        """
        log.info("tool=get_portfolio_summary contact=%s", contact_id)
        t0 = time.monotonic()
        try:
            accounts_result = await sf.query(
                "SELECT Id, Name, FinancialAccountType, Balance, Status, CurrencyIsoCode "
                "FROM FinancialAccount "
                f"WHERE PrimaryOwner.Id = '{contact_id}' AND Status = 'Active' "
                "ORDER BY Balance DESC NULLS LAST LIMIT 50"
            )
            goals_result = await sf.query(
                "SELECT COUNT(Id) goalCount "
                "FROM FinancialGoal "
                f"WHERE Client.Id = '{contact_id}' AND Status != 'Completed'"
            )
            holdings_result = await sf.query(
                "SELECT Id, Name, MarketValue, Quantity, AssetCategory, "
                "FinancialAccount.Name "
                "FROM FinancialHolding "
                f"WHERE FinancialAccount.PrimaryOwner.Id = '{contact_id}' "
                "ORDER BY MarketValue DESC NULLS LAST LIMIT 10"
            )
        except httpx.HTTPStatusError as e:
            return _fsc_error_response(e)

        accounts = accounts_result.get("records", [])
        _strip_attributes(accounts)

        holdings = holdings_result.get("records", [])
        _strip_attributes(holdings)

        total_balance = sum(a.get("Balance") or 0 for a in accounts)

        goal_records = goals_result.get("records", [])
        goal_count = goal_records[0].get("goalCount", 0) if goal_records else 0

        log.info(
            "tool=get_portfolio_summary done accounts=%d balance=%.2f elapsed=%.1fs",
            len(accounts), total_balance, time.monotonic() - t0,
        )
        return json.dumps({
            "totalBalance": total_balance,
            "accountCount": len(accounts),
            "accounts": accounts,
            "goalCount": goal_count,
            "topHoldings": holdings,
        })

    @mcp.tool()
    async def get_financial_goals(
        contact_id: str,
        status: str | None = None,
    ) -> str:
        """List financial goals for a client contact.

        Args:
            contact_id: Salesforce Contact record ID (18-char) for the client.
            status: Optional goal status filter: "NotStarted", "InProgress", "Completed",
                "Cancelled". Omit to return all active goals.

        Returns:
            JSON with totalSize and records (Id, Name, Type, TargetValue,
            ActualValue, TargetDate, Status).
        """
        log.info("tool=get_financial_goals contact=%s status=%s", contact_id, status)
        t0 = time.monotonic()

        status_filter = f" AND Status = '{status}'" if status else ""
        soql = (
            "SELECT Id, Name, Type, TargetValue, ActualValue, TargetDate, Status, "
            "Description, CurrencyIsoCode "
            f"FROM FinancialGoal "
            f"WHERE Client.Id = '{contact_id}'{status_filter} "
            "ORDER BY TargetDate ASC NULLS LAST LIMIT 100"
        )
        try:
            result = await sf.query(soql)
        except httpx.HTTPStatusError as e:
            return _fsc_error_response(e)

        records = result.get("records", [])
        _strip_attributes(records)
        log.info("tool=get_financial_goals done count=%d elapsed=%.1fs", len(records), time.monotonic() - t0)
        return json.dumps({"totalSize": result.get("totalSize", len(records)), "records": records})

    @mcp.tool()
    async def get_insurance_policies(
        contact_id: str,
        policy_type: str | None = None,
    ) -> str:
        """List insurance policies held by a client contact.

        Args:
            contact_id: Salesforce Contact record ID (18-char) for the client.
            policy_type: Optional policy type filter, e.g. "Life", "Auto", "Home",
                "Health", "Disability". Omit to return all policy types.

        Returns:
            JSON with totalSize and records (Id, Name, PolicyType, Status,
            PremiumAmount, CoverageAmount, ExpirationDate).
        """
        log.info("tool=get_insurance_policies contact=%s type=%s", contact_id, policy_type)
        t0 = time.monotonic()

        type_filter = f" AND PolicyType = '{policy_type}'" if policy_type else ""
        soql = (
            "SELECT Id, Name, PolicyType, Status, PremiumAmount, CoverageAmount, "
            "ExpirationDate, EffectiveDate, CurrencyIsoCode "
            "FROM InsurancePolicy "
            f"WHERE NameInsuredId = '{contact_id}'{type_filter} "
            "ORDER BY ExpirationDate ASC NULLS LAST LIMIT 100"
        )
        try:
            result = await sf.query(soql)
        except httpx.HTTPStatusError as e:
            return _fsc_error_response(e)

        records = result.get("records", [])
        _strip_attributes(records)
        log.info("tool=get_insurance_policies done count=%d elapsed=%.1fs", len(records), time.monotonic() - t0)
        return json.dumps({"totalSize": result.get("totalSize", len(records)), "records": records})

    @mcp.tool()
    async def get_account_transactions(
        financial_account_id: str,
        limit: int = 50,
    ) -> str:
        """List recent transactions on a financial account.

        Args:
            financial_account_id: Salesforce FinancialAccount record ID (18-char).
            limit: Max transactions to return (default 50, max 500).

        Returns:
            JSON with totalSize and records (Id, Name, TransactionDate, Amount,
            TransactionType, Description, RunningBalance).
        """
        log.info("tool=get_account_transactions account=%s limit=%d", financial_account_id, limit)
        t0 = time.monotonic()
        limit = min(limit, 500)

        soql = (
            "SELECT Id, Name, TransactionDate, Amount, TransactionType, "
            "Description, RunningBalance, CurrencyIsoCode "
            "FROM FinancialAccountTransaction "
            f"WHERE FinancialAccountId = '{financial_account_id}' "
            "ORDER BY TransactionDate DESC NULLS LAST "
            f"LIMIT {limit}"
        )
        try:
            result = await sf.query(soql)
        except httpx.HTTPStatusError as e:
            return _fsc_error_response(e)

        records = result.get("records", [])
        _strip_attributes(records)
        log.info("tool=get_account_transactions done count=%d elapsed=%.1fs", len(records), time.monotonic() - t0)
        return json.dumps({"totalSize": result.get("totalSize", len(records)), "records": records})

    @mcp.tool()
    async def create_financial_goal(
        contact_id: str,
        name: str,
        goal_type: str,
        target_value: float,
        target_date: str,
        description: str | None = None,
    ) -> str:
        """Create a new financial goal for a client contact.

        Args:
            contact_id: Salesforce Contact record ID (18-char) for the client.
            name: Goal name (e.g., "Retirement Fund", "College Savings").
            goal_type: FSC goal type, e.g. "Retirement", "Education", "EmergencyFund",
                "HomeOwnership", "Vacation", "Other".
            target_value: Target monetary amount for the goal.
            target_date: Target completion date in YYYY-MM-DD format.
            description: Optional description or notes about the goal.

        Returns:
            JSON with success flag and the new FinancialGoal record Id.
        """
        log.info("tool=create_financial_goal contact=%s type=%s target=%.2f", contact_id, goal_type, target_value)
        t0 = time.monotonic()

        field_values: dict = {
            "ClientId": contact_id,
            "Name": name,
            "Type": goal_type,
            "TargetValue": target_value,
            "TargetDate": target_date,
            "Status": "NotStarted",
        }
        if description:
            field_values["Description"] = description

        try:
            result = await sf.create_record("FinancialGoal", field_values)
        except httpx.HTTPStatusError as e:
            return _fsc_error_response(e)

        log.info("tool=create_financial_goal done id=%s elapsed=%.1fs", result.get("id"), time.monotonic() - t0)
        return json.dumps(result)

    @mcp.tool()
    async def get_referrals(
        advisor_id: str,
        direction: str = "outbound",
        status: str | None = None,
    ) -> str:
        """List referrals for a financial advisor.

        Args:
            advisor_id: Salesforce User or Contact record ID (18-char) for the advisor.
            direction: "outbound" (referrals the advisor sent) or "inbound"
                (referrals the advisor received). Defaults to "outbound".
            status: Optional status filter: "New", "InProgress", "Accepted",
                "Declined", "Converted". Omit to return all statuses.

        Returns:
            JSON with totalSize and records (Id, Name, Status, ReferralDate,
            ReferredBy.Name, ReferredTo.Name, Account.Name).
        """
        log.info("tool=get_referrals advisor=%s direction=%s status=%s", advisor_id, direction, status)
        t0 = time.monotonic()

        if direction == "inbound":
            who_filter = f"ReferredToId = '{advisor_id}'"
        else:
            who_filter = f"ReferredById = '{advisor_id}'"

        status_filter = f" AND Status = '{status}'" if status else ""
        soql = (
            "SELECT Id, Name, Status, ReferralDate, "
            "ReferredBy.Name, ReferredTo.Name, Account.Name, Description "
            f"FROM Referral "
            f"WHERE {who_filter}{status_filter} "
            "ORDER BY ReferralDate DESC NULLS LAST LIMIT 100"
        )
        try:
            result = await sf.query(soql)
        except httpx.HTTPStatusError as e:
            return _fsc_error_response(e)

        records = result.get("records", [])
        _strip_attributes(records)
        log.info("tool=get_referrals done count=%d elapsed=%.1fs", len(records), time.monotonic() - t0)
        return json.dumps({"totalSize": result.get("totalSize", len(records)), "records": records})
