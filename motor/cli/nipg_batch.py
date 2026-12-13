"""Egy regresszios CSV vegigertekelese a NIPG-n, es a kimenet CSV-be irasa.

    python -m motor.cli.nipg_batch --csv benchmark_lnko.csv --out lnko_qwen3.csv

Ugyanazokat az oszlopneveket fogadja el, mint a web/devtools/csv_import.py,
hogy a meglevo CSV-k valtoztatas nelkul mukodjenek.
"""

import argparse
import csv
import io
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from motor.nipg_grading import fetch_batch_from_nipg, grade_batch_on_nipg

load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=True)

COLUMNS = {
    "label": ("label", "cimke", "címke"),
    "task_code": ("task_code", "feladat_kod", "feladat_kód", "kod", "kód"),
    "task_text": ("task_text", "feladat"),
    "correct_solution": ("correct_solution", "helyes_megoldas", "helyes_megoldás"),
    "solution_text": ("solution_text", "megoldas", "megoldás", "diak_megoldasa"),
    "expected_score": ("expected_score", "elvart_pont", "elvárt_pont", "pont"),
    "comment": ("comment", "megjegyzes", "megjegyzés"),
}

OUT_FIELDS = [
    "cimke",
    "elvart_pont",
    "kapott_pont",
    "egyezik",
    "elteres",
    "magabiztossag",
    "idotartam_s",
    "indoklas",
    "hiba",
]


class Fail(Exception):
    """Olyan hiba, amit a felhasznalonak egy mondatban el kell mondani."""


def _normalise(name):
    return (name or "").strip().lower().replace(" ", "_").lstrip("﻿")


def _load_task_bank(codes):
    """A feladat szovege es a helyes megoldas a bankbol, feladatkod szerint.

    A regresszios CSV-k csak task_code-dal hivatkoznak a feladatra - a szoveg az
    adatbazisban van. Onnan olvassuk, ahonnan a dev oldal is: igy biztos, hogy a
    modellek pontosan ugyanazt a bemenetet kapjak.
    """
    repo = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(repo / "web"))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

    try:
        import django

        django.setup()

        from bank.models import TaskBank

        rows = TaskBank.objects.filter(code__in=sorted(codes)).values("code", "task_text", "correct_solution")

        return {row["code"]: row for row in rows}
    except Exception as error:
        raise Fail(
            "A CSV feladatkoddal hivatkozik a feladatokra, a feladatbankot viszont "
            f"nem sikerult elerni.\n  {type(error).__name__}: {error}\n"
            "Fut a Postgres? (docker compose up -d db)"
        ) from error


def read_cases(path):
    raw = Path(path).read_bytes()

    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1250", errors="replace")  # az Excel magyar Windowson igy ment

    try:
        dialect = csv.Sniffer().sniff(text[:2048], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel

    reader = csv.DictReader(io.StringIO(text), dialect=dialect)

    mapping = {}
    for raw_name in reader.fieldnames or []:
        name = _normalise(raw_name)
        for field, spellings in COLUMNS.items():
            if name in spellings:
                mapping[field] = raw_name

    if "solution_text" not in mapping:
        found = ", ".join(reader.fieldnames or []) or "(egy sem)"
        raise Fail(
            f"A CSV-bol hianyzik a diak megoldasa oszlop (solution_text / megoldas). Talalt oszlopok: {found}"
        )

    cases = []
    for number, row in enumerate(reader, start=2):
        case = {field: (row.get(column) or "").strip() for field, column in mapping.items()}

        if not any(case.values()):
            continue  # ures sor

        case["label"] = case.get("label") or case.get("task_code") or f"sor-{number}"

        if not case["solution_text"]:
            raise Fail(f"{number}. sor: a diak megoldasa ures.")

        expected = (case.get("expected_score") or "").replace(",", ".")

        try:
            case["expected_score"] = float(expected) if expected else None
        except ValueError:
            raise Fail(f"{number}. sor: az elvart pont nem szam: {expected!r}") from None

        case["_line"] = number
        cases.append(case)

    if not cases:
        raise Fail("A CSV nem tartalmaz egyetlen esetet sem.")

    _fill_from_bank(cases)

    return cases


def _fill_from_bank(cases):
    """A hianyzo feladatszovegeket potolja a bankbol, feladatkod alapjan."""
    missing = {
        case["task_code"]
        for case in cases
        if case.get("task_code") and not (case.get("task_text") and case.get("correct_solution"))
    }

    bank = _load_task_bank(missing) if missing else {}

    for case in cases:
        code = case.get("task_code", "")
        task = bank.get(code)

        if task:
            case["task_text"] = case.get("task_text") or task["task_text"]
            case["correct_solution"] = case.get("correct_solution") or task["correct_solution"]
        elif code and code in missing:
            raise Fail(f"{case['_line']}. sor: nincs ilyen feladat a bankban: {code!r}")

        if not case.get("task_text") or not case.get("correct_solution"):
            raise Fail(
                f"{case['_line']}. sor: hianyzik a feladat szovege vagy a helyes megoldas, "
                "es feladatkod sincs megadva."
            )

        case.pop("_line", None)


def write_csv(path, results):
    with open(path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=OUT_FIELDS, delimiter=";")
        writer.writeheader()

        for item in results:
            expected = item.get("expected_score")
            score = item.get("score")
            difference = None

            if expected is not None and score is not None:
                difference = round(abs(float(expected) - float(score)), 4)

            writer.writerow(
                {
                    "cimke": item.get("label", ""),
                    "elvart_pont": "" if expected is None else expected,
                    "kapott_pont": "" if score is None else score,
                    "egyezik": "" if difference is None else ("igen" if difference == 0 else "nem"),
                    "elteres": "" if difference is None else difference,
                    "magabiztossag": item.get("confidence", ""),
                    "idotartam_s": round(item.get("duration_ms", 0) / 1000, 1),
                    "indoklas": (item.get("reasoning") or "").replace("\n", " "),
                    "hiba": item.get("error", ""),
                }
            )


def summarise(results):
    scored = [
        item for item in results if item.get("expected_score") is not None and item.get("score") is not None
    ]

    if not scored:
        print("\nNincs osszehasonlithato eredmeny.")
        return

    def gap(item):
        return abs(float(item["expected_score"]) - float(item["score"]))

    exact = sum(1 for item in scored if gap(item) == 0)
    close = sum(1 for item in scored if gap(item) <= 0.25)
    seconds = sum(item.get("duration_ms", 0) for item in results) / 1000
    failed = sum(1 for item in results if item.get("error"))

    print(f"\n  Esetek szama:       {len(results)}")
    print(f"  Pontos egyezes:     {exact}/{len(scored)}  ({exact / len(scored):.0%})")
    print(f"  0,25-on belul:      {close}/{len(scored)}  ({close / len(scored):.0%})")
    print(f"  Atlagos elteres:    {sum(gap(i) for i in scored) / len(scored):.3f}")
    print(f"  Ertekelesi ido:     {seconds:.0f} s  ({seconds / len(results):.1f} s/eset)")

    if failed:
        print(f"  Hibara futott:      {failed}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Regresszios adag ertekelese a NIPG-n")
    parser.add_argument("--csv", help="a beadando CSV")
    parser.add_argument("--out", help="a kimeneti CSV neve")
    parser.add_argument("--model", help="az ollama modell neve (alapbol NIPG_GRADING_MODEL)")
    parser.add_argument("--partition", help="SLURM particio (alapbol small)")
    parser.add_argument("--gres", help="kert GPU, pl. gpu:1 vagy gpu:titanrtx:1")
    parser.add_argument(
        "--resume",
        metavar="MUNKAKONYVTAR",
        help="egy megszakadt futas eredmenyenek lehuzasa a szerveri mappabol",
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="--resume utan torli a szerveri mappat, ha sikerult lehuzni az eredmenyt",
    )
    args = parser.parse_args(argv)

    if not args.csv and not args.resume:
        parser.error("Add meg a --csv vagy a --resume kapcsolot.")

    last = [None]

    def progress(done, total, state):
        line = f"  {state}  {done}/{total}"
        if line != last[0]:
            print(line, flush=True)
            last[0] = line

    def on_start(directory, job_id):
        print(f"SLURM feladat: {job_id}")
        print("Ha megszakad a kapcsolat, igy folytathatod:")
        print(f"  python -m motor.cli.nipg_batch --resume {directory} --out <fajl>\n")

    try:
        if args.resume:
            print(f"Eredmeny lehuzasa innen: {args.resume}")
            answer = fetch_batch_from_nipg(args.resume, cleanup=args.cleanup)
        else:
            cases = read_cases(args.csv)
            print(f"{len(cases)} eset beadasa a NIPG-re...")

            answer = grade_batch_on_nipg(
                cases,
                model=args.model,
                partition=args.partition,
                gres=args.gres,
                progress=progress,
                on_start=on_start,
            )

        results = answer["results"]

        if answer["state"] != "DONE":
            print(f"\nA futas allapota: {answer['state']}", file=sys.stderr)
            print(answer["error"], file=sys.stderr)

            if results:
                print(f"\n{len(results)} reszeredmeny megmaradt, azokat kiirom.", file=sys.stderr)

        if not results:
            return 1

        if args.out:
            out = args.out
        elif args.csv:
            out = Path(args.csv).with_suffix("").name + "_nipg.csv"
        else:
            out = "nipg_eredmeny.csv"

        write_csv(out, results)
        print(f"\nAz eredmeny a(z) {out} fajlban van.")
        summarise(results)

    except (Fail, RuntimeError, ValueError) as error:
        print(f"\nHiba: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nMegszakitva. A szkript leallitja a feladatot a klaszteren.", file=sys.stderr)
        return 130

    return 0


if __name__ == "__main__":
    sys.exit(main())
