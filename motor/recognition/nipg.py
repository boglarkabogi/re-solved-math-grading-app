"""Run one OCR upload on a NIPG GPU through SLURM."""

import logging
import os
from pathlib import PurePosixPath
import re
import shlex
import subprocess
import time

logger = logging.getLogger(__name__)

POLL_INTERVAL = 15
WAIT_TIMEOUT = 45 * 60
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff"}
FAILED_STATES = {
    "BOOT_FAIL", "CANCELLED", "DEADLINE", "FAILED", "NODE_FAIL",
    "OUT_OF_MEMORY", "PREEMPTED", "REVOKED", "TIMEOUT",
}


def transcribe_on_nipg(image_field):
    target = os.getenv("NIPG_SSH_TARGET", "")
    if not target or target.startswith("-") or any(char.isspace() for char in target):
        raise RuntimeError("Set NIPG_SSH_TARGET to your SSH destination.")
    suffix = PurePosixPath(image_field.name).suffix.lower()
    if suffix not in IMAGE_EXTENSIONS:
        raise ValueError(f"NIPG OCR does not support image extension {suffix!r}.")

    def ssh(command, data=None):
        try:
            result = subprocess.run(
                ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                 "--", target, command],
                input=data if data is not None else b"",
                capture_output=True,
                timeout=60,
                check=True,
            )
        except subprocess.CalledProcessError as error:
            logger.warning("NIPG SSH command exited with code %s", error.returncode)
            raise RuntimeError("A NIPG SSH command failed.") from error
        return result.stdout.decode("utf-8").strip()

    directory = ssh('umask 077; mktemp -d "$HOME/llm-research/resolved-ocr.XXXXXXXXXX"')
    if not directory.startswith("/") or not re.fullmatch(
        r"resolved-ocr\.[A-Za-z0-9]{10}", PurePosixPath(directory).name
    ):
        raise RuntimeError("NIPG did not return a valid OCR directory.")

    remote_dir = shlex.quote(directory)
    source = shlex.quote(f"{directory}/image{suffix}")
    output = shlex.quote(f"{directory}/transcription.md")
    log = shlex.quote(f"{directory}/slurm.out")
    job_id = None
    submission_started = False
    terminal = False
    try:
        image_field.open("rb")
        try:
            ssh(f"cat > {source}", image_field.read())
        finally:
            image_field.close()

        run = (
            '"$HOME/llm-research/.ocr-venv/bin/python" -u '
            '"$HOME/llm-research/models/model.py" '
            f"--image {source} --output {output}"
        )
        submission_started = True
        submitted = ssh(
            f"sbatch --parsable --partition=large --gres=gpu:1 "
            f"--cpus-per-task=4 --mem=16G --time=00:30:00 "
            f"--job-name=resolved-ocr --output={log} --error={log} "
            f"--wrap={shlex.quote(run)}"
        )
        job_id = submitted.split(";", 1)[0]
        if not re.fullmatch(r"[0-9]+", job_id):
            job_id = None
            raise RuntimeError("SLURM did not return a valid job ID.")

        logger.info("Submitted NIPG OCR job %s", job_id)
        deadline = time.monotonic() + WAIT_TIMEOUT
        while time.monotonic() < deadline:
            time.sleep(POLL_INTERVAL)
            status = ssh(f"sacct -n -X -P -j {job_id} -o JobIDRaw,State%32,ExitCode")
            for row in status.splitlines():
                identifier, _, result = row.partition("|")
                if identifier.strip() != job_id:
                    continue
                state, _, exit_code = result.partition("|")
                state = state.split()[0].rstrip("+") if state.strip() else ""
                if state == "COMPLETED":
                    terminal = True
                    if exit_code.strip() != "0:0":
                        raise RuntimeError(f"NIPG OCR job {job_id} exited unsuccessfully.")
                    text = ssh(f"cat -- {output}")
                    if not text:
                        raise RuntimeError(f"NIPG OCR job {job_id} returned an empty transcription.")
                    return text
                if state in FAILED_STATES:
                    terminal = True
                    raise RuntimeError(f"NIPG OCR job {job_id} ended in state {state}.")

        raise TimeoutError(f"NIPG OCR job {job_id} exceeded the wait timeout.")
    finally:
        try:
            if job_id and not terminal:
                ssh(f"scancel {job_id}")
            if job_id or not submission_started:
                ssh(f"rm -f -- {source} {output} {log} && rmdir -- {remote_dir}")
            else:
                logger.warning("NIPG submission outcome unknown for %s", directory)
        except (RuntimeError, OSError, subprocess.SubprocessError):
            logger.warning("Could not clean up NIPG OCR job %s in %s", job_id, directory)
