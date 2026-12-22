from .http import Transport, segment


class Actual(Transport):
    def __init__(self, env, http):
        super().__init__(env, http)
        self.base = (
            env.get("ACTUAL_URL", "http://actualbudget-api:5007/v1").rstrip("/")
            + "/budgets/"
            + segment(env["BUDGET_ID"])
        )

    def actual(self, path, method="GET", **kw):
        if method != "GET" and not self.live:
            raise PermissionError("dry run")
        value = self.request(
            method,
            self.base + path,
            headers={
                self.env.get("ACTUAL_HEADER", "X-API-KEY"): self.env["ACTUAL_KEY"]
            },
            **kw,
        )
        if value.get("error"):
            raise ValueError("Actual rejected request")
        if method == "GET" and not isinstance(value.get("data"), list):
            raise ValueError("Actual response missing data")
        return value.get("data")

    def references(self):
        refs = {
            key: self.actual("/" + key) for key in ("accounts", "payees", "categories")
        }
        refs["categories"] = [x for x in refs["categories"] if not x.get("hidden")]
        refs["rules"] = self.actual("/rules")
        return refs

    def lookup(self, account, start, end):
        return self.actual(
            "/accounts/" + segment(account) + "/transactions",
            params={"since_date": start, "until_date": end},
        )
