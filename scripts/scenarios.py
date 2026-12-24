"""`make scenarios`: the four task scenarios over HTTP against the running Docker stack.

NEDEN the test functions themselves are called: tests/scenarios/test_scenarios.py defines what the
four scenarios mean. A second copy of the assertions here could slowly come to mean something else.
Only the harness differs: real HTTP, the real worker, and test banks of their own, so the data of
the demo banks is not touched.
"""

from __future__ import annotations

import sys
import time
import traceback
from types import SimpleNamespace

from scripts.live_stack import Stack, StackError, SyncTimeout, manage

# NEDEN a stand-in for pytest: python3 on the host does not have it, and the scenario file uses it
# only to set a mark. NEDEN not a Mock: if the file needs more of pytest one day, this must break
# loudly instead of quietly checking nothing.
sys.modules.setdefault(
    "pytest", SimpleNamespace(mark=SimpleNamespace(django_db=lambda **options: None))
)
from tests.scenarios import test_scenarios  # noqa: E402

CHECKS = (
    test_scenarios.test_scenario_1_tenant_isolation,
    test_scenarios.test_scenario_2_retail_commercial_separate,
    test_scenarios.test_scenario_3_replace_not_append,
    test_scenarios.test_scenario_4_invalid_keeps_old,
)
# The bank named in the scenario -> the test bank that plays it. Keys: BANK_KEYS in .env.
TEST_BANKS = {name: f"SCN00{name[-1]}" for name in test_scenarios.TENANTS}


class LiveHarness:
    """The methods of tests/scenarios/harness.py, on the running stack."""

    def __init__(self, stack: Stack) -> None:
        self._stack = stack
        self._published: dict[tuple[str, str], int] = {}

    def upload_and_publish(self, tenant: str, loan_type: str, credit: bytes, payment: bytes) -> int:
        version = self._stack.upload(TEST_BANKS[tenant], loan_type, credit, payment)
        self._published[tenant, loan_type] = version
        return version

    def sync(self, tenant: str, loan_type: str) -> dict:
        version = self._published[tenant, loan_type]
        return self._stack.sync(TEST_BANKS[tenant], loan_type, version)

    def get(self, as_tenant: str, path: str, **params):
        if "tenant_id" in params:
            params["tenant_id"] = TEST_BANKS[params["tenant_id"]]
        return self._stack.get(TEST_BANKS[as_tenant], path, **params)

    def all_rows(self, as_tenant: str, loan_type: str, resource: str = "loans") -> list[dict]:
        rows, page = [], 1
        while True:
            answer = self.get(
                as_tenant,
                "/api/data",
                tenant_id=as_tenant,
                loan_type=loan_type,
                resource=resource,
                page=page,
                page_size=200,
            )
            assert answer.status_code == 200, answer.content
            body = answer.json()
            rows.extend(body["results"])
            if not body["next"]:
                return rows
            page += 1


def prepare(stack: Stack) -> None:
    missing = [bank for bank in TEST_BANKS.values() if bank not in stack.bank_keys]
    if missing:
        raise StackError(
            f"Test bankalarının anahtarı yok: {', '.join(missing)}. .env dosyasındaki BANK_KEYS "
            "satırına .env.example'daki gibi ekleyin, sonra 'make up' çalıştırın."
        )
    for bank in TEST_BANKS.values():
        manage("create_tenant", "--tenant", bank, "--name", f"Scenario test {bank}")
        key = ("--tenant", bank, "--name", "scenarios", "--replace")
        stack.api_keys[bank] = manage("create_api_key", *key)


def run(harness, checks=CHECKS) -> int:
    """Run every check, print one line each, return how many failed."""
    failed = 0
    for number, check in enumerate(checks, start=1):
        start, problem = time.monotonic(), None
        try:
            check(harness)
        except SyncTimeout:  # the worker is not running; the other checks would wait as long
            raise
        except Exception as exc:  # NEDEN all: a wrong answer can also end in a KeyError
            place = traceback.extract_tb(exc.__traceback__)[:2][-1]  # the line in the scenario
            problem = f"satır {place.lineno}: {place.line}"
            if str(exc):  # a plain assert has no text; its line already says what was expected
                problem += f"\n         {type(exc).__name__}: {exc}"
            failed += 1
        verdict = "FAIL" if problem else "PASS"
        print(f"{verdict}  {number}  {check.__doc__}  ({time.monotonic() - start:.1f} sn)")
        if problem:
            print(f"         {problem}")
    return failed


def main() -> int:
    if not __debug__:  # NEDEN: `python -O` removes every assert, and all four would "pass"
        raise StackError("Senaryolar python -O / PYTHONOPTIMIZE ile çalıştırılamaz.")
    stack = Stack()
    prepare(stack)
    print(f"Dört görev senaryosu, çalışan sistemde: {stack.web}")
    print(f"Test bankaları: {', '.join(TEST_BANKS.values())} (demo verisine dokunulmaz)\n")
    failed = run(LiveHarness(stack))
    print(f"\n{len(CHECKS) - failed} PASS, {failed} FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except StackError as error:
        sys.exit(f"HATA: {error}")
