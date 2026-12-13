"""Egy adag ertekeles futtatasa a NIPG egyik GPU-jan, SLURM-on keresztul.

Hasznalat:

    from motor.nipg_grading import grade_batch_on_nipg

    answer = grade_batch_on_nipg(cases, model="qwen3:8b")
    answer["state"]    # DONE | FAILED | TIMEOUT
    answer["results"]  # amit sikerult kiertekelni (reszeredmeny is lehet)
"""

import json
import logging
import os
import re
import shlex
import subprocess
import time
from pathlib import PurePosixPath

logger = logging.getLogger(__name__)

POLL_INTERVAL = 15
WAIT_TIMEOUT = 3 * 60 * 60
MAX_POLL_FAILURES = 20
REMOTE_RUNNER = "$HOME/resolved/nipg/grade_batch.py"
REMOTE_PYTHON = "$HOME/elte_env/bin/python"

FAILED_STATES = {
    "BOOT_FAIL",
    "CANCELLED",
    "DEADLINE",
    "FAILED",
    "NODE_FAIL",
    "OUT_OF_MEMORY",
    "PREEMPTED",
    "REVOKED",
    "TIMEOUT",
}

DIR_NAME = re.compile(r"resolved-grade\.[A-Za-z0-9]{10}")
JOB_ID = re.compile(r"[0-9]+")
SAFE_PARTITION = re.compile(r"[A-Za-z0-9_-]+")
SAFE_GRES = re.compile(r"[A-Za-z0-9_:.-]+")

# Nagyobb modellhez erdemes megkotni, pl. NIPG_GRES=gpu:titanrtx:1 (24 GB).
DEFAULT_PARTITION = "small"
DEFAULT_GRES = "gpu:1"


def _target():
    """Az SSH celgep a kornyezetbol, ellenorizve."""
    target = os.getenv("NIPG_SSH_TARGET", "")

    if not target or target.startswith("-") or any(char.isspace() for char in target):
        raise RuntimeError(
            "Allitsd be az NIPG_SSH_TARGET valtozot a .env-ben, peldaul: nagytimea@nipg1.inf.elte.hu"
        )

    return target


def _ssh(target, command, data=None, timeout=120):
    try:
        done = subprocess.run(
            ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", target, command],
            input=data if data is not None else b"",
            capture_output=True,
            timeout=timeout,
            check=True,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("A NIPG nem valaszolt idoben. Fut a VPN?") from error
    except subprocess.CalledProcessError as error:
        detail = error.stderr.decode("utf-8", "replace").strip()[:300]
        logger.warning("NIPG SSH command exited with code %s: %s", error.returncode, detail)
        raise RuntimeError(
            f"A NIPG SSH-parancs nem sikerult. Be vagy lepve, es fut a VPN? ({detail})"
        ) from error

    return done.stdout.decode("utf-8", "replace").strip()


def _sbatch_command(directory, model, partition, gres):
    """A feladat parancssora. A futtatast egyetlen szerveroldali szkript vegzi,
    hogy itt ne kelljen shell-logikat osszefuzni."""
    if not SAFE_PARTITION.fullmatch(partition):
        raise ValueError(f"Ervenytelen particio: {partition!r}")

    if not SAFE_GRES.fullmatch(gres):
        raise ValueError(f"Ervenytelen gres: {gres!r}")

    run = (
        f'RESOLVED_MODEL={shlex.quote(model)} "{REMOTE_PYTHON}" -u "{REMOTE_RUNNER}" {shlex.quote(directory)}'
    )

    return (
        "sbatch --parsable "
        f"--partition={partition} --gres={gres} --cpus-per-task=4 --mem=24G "
        "--time=02:00:00 --job-name=resolved-grade "
        f"--output={shlex.quote(directory + '/slurm.out')} "
        f"--error={shlex.quote(directory + '/slurm.out')} "
        f"--wrap={shlex.quote(run)}"
    )


def _parse_poll(raw, job_id):
    status_part, _, count_part = raw.partition("---")
    state, exit_code = "", ""

    for row in status_part.splitlines():
        identifier, _, rest = row.partition("|")

        if identifier.strip() != job_id:
            continue

        state, _, exit_code = rest.partition("|")
        state = state.split()[0].rstrip("+") if state.strip() else ""

    try:
        done = int(count_part.strip() or 0)
    except ValueError:
        done = 0

    return state, exit_code.strip(), done


def _read_results(target, output):
    raw = _ssh(target, f"cat -- {output} 2>/dev/null || true", timeout=180)
    results = []

    for line in raw.splitlines():
        line = line.strip()

        if not line:
            continue

        try:
            results.append(json.loads(line))
        except ValueError:
            logger.warning("Skipping a malformed result line")

    return results


def fetch_batch_from_nipg(directory, cleanup=False):
    """Egy korabban beadott adag eredmenyenek lehuzasa a munkakonyvtarabol."""
    if not directory.startswith("/") or not DIR_NAME.fullmatch(PurePosixPath(directory).name):
        raise ValueError(f"Nem ervenyes munkakonyvtar: {directory!r}")

    target = _target()
    remote_dir = shlex.quote(directory)
    results = _read_results(target, shlex.quote(f"{directory}/results.jsonl"))

    if results and cleanup:
        _ssh(target, f"rm -f -- {remote_dir}/*; rmdir -- {remote_dir}")

    return {"state": "DONE" if results else "FAILED", "results": results, "error": ""}


def grade_batch_on_nipg(
    cases, model=None, partition=None, gres=None, wait_timeout=WAIT_TIMEOUT, progress=None, on_start=None
):
    """Egy adag eset ertekelese a NIPG-n.

    cases: szotarak listaja, mezoi task_text, correct_solution, solution_text,
           valamint nem kotelezoen label, expected_score, comment.
    model: az ollama modell neve a szerveren (alapbol a NIPG_GRADING_MODEL).
    partition, gres: a kert particio es GPU (alapbol NIPG_PARTITION / NIPG_GRES).
    progress: nem kotelezo fuggveny(kesz, osszes, allapot) a haladas jelzesere.

    Visszaad egy szotarat: state (DONE/FAILED/TIMEOUT), results, error.
    Hiba eseten is visszaadja azt, ami addig elkeszult.
    """
    if not cases:
        raise ValueError("Az adag nem lehet ures.")

    target = _target()
    model = model or os.getenv("NIPG_GRADING_MODEL", "qwen3:8b")
    partition = partition or os.getenv("NIPG_PARTITION", DEFAULT_PARTITION)
    gres = gres or os.getenv("NIPG_GRES", DEFAULT_GRES)

    directory = _ssh(
        target,
        'umask 077; mkdir -p "$HOME/resolved/jobs"; '
        'mktemp -d "$HOME/resolved/jobs/resolved-grade.XXXXXXXXXX"',
    )

    if not directory.startswith("/") or not DIR_NAME.fullmatch(PurePosixPath(directory).name):
        raise RuntimeError("A NIPG nem ervenyes munkakonyvtarat adott vissza.")

    remote_dir = shlex.quote(directory)
    source = shlex.quote(f"{directory}/input.json")
    output = shlex.quote(f"{directory}/results.jsonl")
    log = shlex.quote(f"{directory}/slurm.out")

    job_id = None
    submission_started = False
    terminal = False
    preserve = False
    results = []

    try:
        payload = json.dumps({"model": model, "cases": cases}, ensure_ascii=False)
        _ssh(target, f"cat > {source}", payload.encode("utf-8"), timeout=300)

        submission_started = True
        submitted = _ssh(target, _sbatch_command(directory, model, partition, gres))
        job_id = submitted.split(";", 1)[0].strip()

        if not JOB_ID.fullmatch(job_id):
            job_id = None
            raise RuntimeError("A SLURM nem adott vissza ervenyes feladatazonositot.")

        logger.info(
            "Submitted NIPG grading job %s for %s cases (%s, %s)",
            job_id,
            len(cases),
            partition,
            gres,
        )

        if on_start:
            on_start(directory, job_id)

        poll = (
            f"sacct -n -X -P -j {job_id} -o JobIDRaw,State%32,ExitCode; "
            f"echo ---; wc -l < {output} 2>/dev/null || echo 0"
        )
        deadline = time.monotonic() + wait_timeout
        failures = 0

        while time.monotonic() < deadline:
            time.sleep(POLL_INTERVAL)
            try:
                raw = _ssh(target, poll)
                failures = 0
            except RuntimeError as error:
                failures += 1
                logger.warning("Poll %s failed (%s/%s): %s", job_id, failures, MAX_POLL_FAILURES, error)

                if failures < MAX_POLL_FAILURES:
                    continue

                preserve = True
                return {
                    "state": "DISCONNECTED",
                    "results": [],
                    "directory": directory,
                    "error": (
                        "Megszakadt a kapcsolat a NIPG-vel. A feladat valoszinuleg fut "
                        "tovabb, az eddigi eredmeny pedig megmaradt itt:\n"
                        f"  {directory}\n"
                        "Ha visszajott a VPN, innen folytathatod a --resume kapcsoloval."
                    ),
                }

            state, exit_code, done = _parse_poll(raw, job_id)

            if progress:
                progress(done, len(cases), state or "PENDING")

            if state == "COMPLETED":
                terminal = True
                results = _read_results(target, output)

                if exit_code != "0:0":
                    return {
                        "state": "FAILED",
                        "results": results,
                        "error": f"A feladat {exit_code} kilepesi koddal allt le.\n"
                        + _ssh(target, f"tail -40 -- {log} 2>/dev/null || true"),
                    }

                return {"state": "DONE", "results": results, "error": ""}

            if state in FAILED_STATES:
                terminal = True
                results = _read_results(target, output)
                return {
                    "state": "FAILED",
                    "results": results,
                    "error": f"A feladat {state} allapotban vegzodott.\n"
                    + _ssh(target, f"tail -40 -- {log} 2>/dev/null || true"),
                }

        results = _read_results(target, output)
        return {
            "state": "TIMEOUT",
            "results": results,
            "error": f"A feladat {wait_timeout // 60} perc alatt sem fejezodott be.",
        }
    except RuntimeError:
        preserve = True
        logger.warning("Keeping %s after a network error", directory)
        raise
    finally:
        if preserve:
            logger.warning("Leaving %s in place for a later --resume", directory)
        else:
            try:
                if job_id and not terminal:
                    _ssh(target, f"scancel {job_id}")

                if job_id or not submission_started:
                    _ssh(target, f"rm -f -- {remote_dir}/*; rmdir -- {remote_dir}")
                else:
                    logger.warning("NIPG submission outcome unknown for %s", directory)
            except (RuntimeError, OSError, subprocess.SubprocessError):
                logger.warning("Could not clean up NIPG grading job %s in %s", job_id, directory)
