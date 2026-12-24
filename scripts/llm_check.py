"""How well does the configured LLM map category values? Asks the real model (`make llm` first).

Not a test: the answer depends on the model. Same prompt and checks as in a sync, no database.
Run it after a change of model or prompt: `make llm-check`.
"""

import logging
import os
import time

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from django.conf import settings  # noqa: E402

from adapter.contract import load_contract  # noqa: E402
from adapter.llm_mapper import LlmUnavailable, ask, build_prompt  # noqa: E402

# None = the model should say UNCLEAR.
EXPECTED = {
    ("payment", "installment_status"): {
        "PAID": "KPL ÖDENDİ ODENDI KAPANDI CLOSED ÖDNMŞ KAPATILDI ÖDENMİŞ SETTLED ÖDNDİ",
        "OPEN": "ÖDENMEDİ BEKLİYOR AÇK PENDING ÖDENMEMİŞ GECİKMİŞ OUTSTANDING ÖDNMDİ",
        None: "XYZ ANKARA B DİĞER İPTAL ZİRAAT MEHMET Q1",
    },
    ("credit", "loan_status_code"): {
        "CLOSED": "KPL KAPATILDI TERMINATED SONLANDI BİTTİ KPT FİNALİZED",
        "ACTIVE": "AÇK OPEN YÜRÜRLÜKTE GÜNCEL LIVE AKTF KULLANIMDA",
        None: "XYZ İSTANBUL BİLİNMİYOR 7A MEHMET TL BİREYSEL",
    },
}


def main() -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per question is noise here
    contract = load_contract(settings.FIELDS_CONTRACT)
    right, too_careful, wrong, slowest = 0, [], [], 0.0
    for (kind, name), groups in EXPECTED.items():
        [field] = [f for f in contract.fields_for("RETAIL", kind) if f.name == name]
        system, codes = build_prompt(contract, field)
        for expected, values in groups.items():
            for value in values.split():
                start = time.monotonic()
                try:
                    code = ask(system, value, codes)
                except LlmUnavailable as exc:
                    raise SystemExit(
                        f"{settings.LLM_BASE_URL}: {exc}. Is `make llm` running?"
                    ) from exc
                slowest = max(slowest, time.monotonic() - start)
                if code == expected:
                    right += 1
                elif code is None:
                    too_careful.append(f"{name} {value}")
                else:
                    wrong.append(f"{name} {value} -> {code}")
    print(f"{settings.LLM_MODEL}: {right} right, slowest answer {slowest:.1f} s")
    print(f"unclear although a code fits ({len(too_careful)}): {', '.join(too_careful) or '-'}")
    print(f"WRONG code ({len(wrong)}): {', '.join(wrong) or '-'}")


if __name__ == "__main__":
    main()
